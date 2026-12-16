import asyncio
import datetime
import logging
import os
import os.path
import select
import serial
import time

import sms
import utils

log = logging.getLogger("modem")

COMMAND_TIMEOUT = 10
SEND_SMS_TIMEOUT = 60
ESCAPE_DELAY = 0.5

CALLER_ID_RETRY_INTERVAL = 2

NEVER = float("-inf")

SMS_RETRY_INTERVAL = 300
SMS_DAILY_CHECK_HOUR = 3

SMS_SETUP_COMMANDS = [
    "AT+CMGF=0",
    "AT+CPMS=\"SM\",\"SM\",\"SM\"",
    "AT+CNMI=2,1,0,0,0",
]

ERROR_RESPONSES = ("ERROR", "+CMS ERROR", "+CME ERROR", "COMMAND NOT SUPPORT", "TOO MANY PARAMETERS")

def normalize_number(number, default_country_prefix):
    if number and number.startswith("0"):
        return default_country_prefix + number[1:]

    return number or None

class ModemError(Exception):
    pass

class ModemTimeoutError(ModemError):
    pass

class PendingCommand:
    def __init__(self, body):
        self.body = body
        self.lines = []
        self.result = asyncio.get_event_loop().create_future()

    def finish(self):
        if not self.result.done():
            self.result.set_result(self.lines)

    def fail(self, message):
        if not self.result.done():
            self.result.set_exception(ModemError(message))

class Modem:
    def __init__(self, settings):
        self.serial_port = settings.get("serial_port")
        self.default_country_prefix = settings.get("default_country_prefix")
        self.mode_switch_usb_id = settings.get("mode_switch_usb_id")
        self.mode_switch_command = settings.get("mode_switch_command")

        self.on_rssi = None
        self.ringing = False
        self.incoming_number = None
        self.on_ring_start = None
        self.on_ring_end = None
        self.on_sms_received = None

        self.poll_interval = 10
        self.prev_line_time = NEVER
        self.rx_buf = b""
        self.port = None
        self.closing = None
        self.mode_switching = None

        self.ring_timeout = 8
        self.prev_ring_time = NEVER
        self.hangup_requested = False

        self.command_lock = asyncio.Lock()
        self.pending = None
        self.not_ringing = asyncio.Event()
        self.not_ringing.set()

        self.sms_ready = False
        self.sms_check_lock = asyncio.Lock()
        self.sms_retry_timer = None
        self.sms_paused_until = NEVER
        self.prev_daily_sms_check = None

    def start(self):
        utils.Timer(self._poll, 1, True)

    def hangup(self):
        if self.ringing:
            self.hangup_requested = True

            utils.run_background(self._hangup())

    async def send_sms(self, number, text):
        """Raises an exception if the message could not be sent. After a timeout it may still have been."""

        number = normalize_number(number, self.default_country_prefix)
        parts = sms.encode(number, text)

        # Cancelling a command midway would leave its response to be mistaken for that of the next one
        await asyncio.shield(self._send_sms_parts(parts))

    async def _send_sms_parts(self, parts):
        for length, pdu in parts:
            if not self.sms_ready:
                paused_for = self.sms_paused_until - time.monotonic()
                if paused_for > 0:
                    raise ModemError("SMS paused after a modem timeout, retrying in {:.0f} s".format(paused_for))

                raise ModemError("Modem not ready for SMS")

            await self._sms_command("AT+CMGS={}".format(length), body=pdu, timeout=SEND_SMS_TIMEOUT)

    async def _hangup(self):
        async with self.command_lock:
            if self.port and self.hangup_requested:
                await self._run_command("ATH")

    def _poll(self):
        if self.ringing and self.prev_ring_time < time.monotonic() - self.ring_timeout:
            self._ring_end()

        if self.prev_line_time < time.monotonic() - self.poll_interval:
            if not self.port:
                self._open_port()
            elif not self.command_lock.locked():
                utils.run_background(self._command("AT"))

        now = datetime.datetime.now()
        if (self.port
                and now.hour == SMS_DAILY_CHECK_HOUR
                and self.prev_daily_sms_check != now.date()):
            self.prev_daily_sms_check = now.date()
            utils.run_background(self._check_sms())

    async def _command(self, command):
        port = self.port

        async with self.command_lock:
            self._require_port(port)

            return await self._run_command(command)

    async def _sms_command(self, command, body=None, timeout=COMMAND_TIMEOUT):
        port = self.port

        while True:
            await self.not_ringing.wait()

            async with self.command_lock:
                self._require_port(port)

                if self.ringing:
                    continue

                try:
                    return await self._run_command(command, body, timeout)
                except ModemTimeoutError:
                    self._pause_sms()
                    raise

    def _require_port(self, port):
        if not port or port is not self.port:
            raise ModemError("Modem not connected")

    async def _run_command(self, command, body=None, timeout=COMMAND_TIMEOUT):
        port = self.port
        pending = self.pending = PendingCommand(body)

        try:
            self._write(command + "\r")

            return await asyncio.wait_for(pending.result, timeout)
        except asyncio.TimeoutError:
            if pending.body:
                pending.body = None

                self._write("\x1b")
                await asyncio.sleep(ESCAPE_DELAY)

            if self.port is port:
                self._close_port()

            raise ModemTimeoutError("No response to {}".format(command))
        finally:
            self.pending = None

    def _write(self, data):
        data = data.encode("ascii")

        try:
            # pyserial would retry in a busy loop if the output buffer was full
            if not select.select([], [self.port], [], 0)[1]:
                raise ModemError("Output buffer full")

            if self.port.write(data) != len(data):
                raise ModemError("Incomplete write")
        except Exception as e:
            log.debug("Write error", exc_info=e)

            self._close_port()

    async def _initialize(self):
        port = self.port
        prev_error = None

        while self.port is port:
            try:
                await self._command("AT")
                await self._command("AT+CLIP=1")
                break
            except ModemError as e:
                if str(e) != prev_error:
                    prev_error = str(e)
                    log.error("Failed to enable caller ID, retrying: %s", e)

                await asyncio.sleep(CALLER_ID_RETRY_INTERVAL)

        if self.port is port:
            await self._check_sms()

    def _pause_sms(self):
        self.sms_paused_until = time.monotonic() + SMS_RETRY_INTERVAL
        self._schedule_sms_retry()

    def _schedule_sms_retry(self):
        if self.sms_retry_timer:
            self.sms_retry_timer.cancel()

        self.sms_retry_timer = utils.Timer(self._check_sms, SMS_RETRY_INTERVAL)

    async def _check_sms(self):
        try:
            async with self.sms_check_lock:
                if time.monotonic() < self.sms_paused_until:
                    return

                if not self.sms_ready:
                    for command in SMS_SETUP_COMMANDS:
                        await self._sms_command(command)

                    self.sms_ready = True

                for message in sms.parse_stored_messages(await self._read_stored_sms()):
                    for index in message.indexes:
                        await self._sms_command("AT+CMGD={}".format(index))

                    if message.text is not None:
                        number = normalize_number(message.number, self.default_country_prefix)

                        utils.raise_event(self.on_sms_received, number, message.text)
        except ModemError as e:
            log.error("Failed to check for SMS messages: %s", e)

            self._schedule_sms_retry()

    async def _read_stored_sms(self):
        # Listing with AT+CMGL hangs in PDU mode when there are many messages, so read them one at a time
        used, total = sms.parse_storage_status(await self._sms_command("AT+CPMS?"))
        stored = []

        for index in range(total):
            if len(stored) == used:
                break

            try:
                lines = await self._sms_command("AT+CMGR={}".format(index))
            except ModemError as e:
                # Empty slots may be reported as an error
                if str(e).startswith("+CMS ERROR"):
                    continue

                raise

            message = sms.parse_read_response(lines)
            if message:
                stored.append((index, *message))

        return stored

    def _close_port(self):
        if self.port:
            loop = asyncio.get_event_loop()
            loop.remove_reader(self.port)

            # Closing can block for a long time if the modem has stopped accepting data
            self.closing = loop.run_in_executor(None, self.port.close)

            self.port = None

        self.prev_line_time = NEVER
        self.rx_buf = b""
        self.sms_ready = False

        if self.pending:
            self.pending.fail("Modem disconnected")

    def _open_port(self):
        if self.closing and not self.closing.done():
            return

        if not self._device_present():
            raise Exception("Device not found")

        log.debug("Opening " + self.serial_port)

        try:
            self.port = serial.Serial(
                port=self.serial_port,
                baudrate=9600,
                dsrdtr=True,
                rtscts=True,
                timeout=0,
                write_timeout=0)
        except Exception as e:
            log.debug("Failed to open port", exc_info=e)
            return

        asyncio.get_event_loop().add_reader(self.port, self._reader)

        utils.run_background(self._initialize())

    def _reader(self):
        try:
            self.rx_buf += self.port.read(1024)

            while True:
                p = self.rx_buf.find(ord(b"\n"))

                if p == -1:
                    break

                line = self.rx_buf[0:p].strip()
                self.rx_buf = self.rx_buf[p+1:]

                self.prev_line_time = time.monotonic()

                if line:
                    try:
                        self._process_line(line.decode("ascii", "ignore"))
                    except:
                        log.error("Error processing modem line: " + str(line))

            if self._waiting_for_prompt() and self.rx_buf.lstrip().startswith(b">"):
                self.rx_buf = self.rx_buf.lstrip()[1:]

                self._send_body()
        except Exception as e:
            log.debug("Uncaught error in _reader", exc_info=e)

            self._close_port()

    def _waiting_for_prompt(self):
        return self.pending and self.pending.body

    def _send_body(self):
        body = self.pending.body
        self.pending.body = None

        self._write(body + "\x1a")

    def _process_line(self, line):
        if self._waiting_for_prompt() and line.startswith(">"):
            self._send_body()

            line = line[1:].strip()

        if line.startswith("^RSSI:"):
            rssi = int(line.split(":")[1].strip())

            if self.on_rssi:
                self.on_rssi(rssi)
        elif line.startswith("+CLIP:"):
            number = line.split(":")[1].strip().split(",")[0].strip(" \"")
            number = normalize_number(number, self.default_country_prefix)

            if not self.ringing or number != self.ringing_number:
                self.ringing = True
                self.ringing_number = number
                self.hangup_requested = False
                self.not_ringing.clear()

                utils.raise_event(self.on_ring_start, number)
            elif self.hangup_requested and not self.command_lock.locked():
                utils.run_background(self._hangup())

            self.prev_ring_time = time.monotonic()
        elif line.startswith("^CEND:"):
            if self.ringing:
                self._ring_end()
        elif line.startswith("+CMTI:"):
            utils.run_background(self._check_sms())
        elif line == "RING" or line.startswith("+CRING:"):
            pass
        elif self.pending:
            if line == "OK":
                self.pending.finish()
            elif line.startswith(ERROR_RESPONSES):
                self.pending.fail(line)
            else:
                self.pending.lines.append(line)

    def _ring_end(self):
        if not self.ringing:
            return

        self.ringing = False
        self.ringing_number = None
        self.hangup_requested = False
        self.not_ringing.set()

        utils.raise_event(self.on_ring_end)

    def _device_present(self):
        if os.path.exists(self.serial_port):
            return True

        USB_ROOT = "/sys/bus/usb/devices"

        for usbdev in os.listdir(USB_ROOT):
            usbdev_path = os.path.join(USB_ROOT, usbdev)

            usb_id = (
                "{0}:{1}".format(
                    utils.read_file_ignore_errors(os.path.join(usbdev_path, "idVendor")),
                    utils.read_file_ignore_errors(os.path.join(usbdev_path, "idProduct")))
                .lower())

            if (usb_id == self.mode_switch_usb_id
                    and (not self.mode_switching or self.mode_switching.done())):
                log.info("Attempting USB mode switch")

                self.mode_switching = asyncio.get_event_loop().run_in_executor(
                    None, os.system, self.mode_switch_command)

        return False

class MockModem:
    def __init__(self, mock, settings):
        self.mock = mock
        self.default_country_prefix = settings.get("default_country_prefix")

        self.on_rssi = None
        self.ringing = False
        self.incoming_number = None
        self.on_ring_start = None
        self.on_ring_end = None
        self.on_sms_received = None

        self.mock.add_listener("r", self._ring)
        self.mock.add_listener("h", self._ring_end)
        self.mock.add_listener("s", self._receive_sms)

    def start(self):
        self.mock.log("Modem started")

    def hangup(self):
        if self.ringing:
            self.mock.log("Modem hanged up")

    async def send_sms(self, number, text):
        number = normalize_number(number, self.default_country_prefix)

        self.mock.log("Sending SMS to {}: {}".format(number, text))

    def _receive_sms(self, number, *words):
        number = normalize_number(number, self.default_country_prefix)

        utils.raise_event(self.on_sms_received, number, " ".join(words))

    def _ring(self, number=None):
        number = normalize_number(number, self.default_country_prefix)

        if not self.ringing or number != self.ringing_number:
            self.ringing = True
            self.ringing_number = number

            utils.raise_event(self.on_ring_start, number)

    def _ring_end(self):
        if not self.ringing:
            return

        self.ringing = False
        self.ringing_number = None

        utils.raise_event(self.on_ring_end)
