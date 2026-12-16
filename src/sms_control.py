import asyncio
import json
import logging
import os
import socket
import sys

import utils

log = logging.getLogger("sms_control")

SOCKET_PATH = os.path.realpath(utils.basedir() + "../sms.sock")
REQUEST_TIMEOUT = 10

class SmsControl:
    """Lets the sms.sh command send messages through the running process."""

    def __init__(self, send_sms):
        self.send_sms = send_sms

    def start(self):
        utils.run_background(self._start())

    async def _start(self):
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)

        sock = socket.socket(socket.AF_UNIX)
        sock.bind(SOCKET_PATH)
        os.chmod(SOCKET_PATH, 0o600)

        self.server = await asyncio.start_unix_server(self._handle_client, sock=sock)

    async def _handle_client(self, reader, writer):
        try:
            try:
                request = json.loads(await asyncio.wait_for(reader.readline(), REQUEST_TIMEOUT))

                await self.send_sms(request["number"], request["text"])

                error = None
            except Exception as e:
                log.error("Failed to send SMS", exc_info=e)

                error = str(e) or repr(e)

            writer.write(json.dumps({"error": error}).encode("ascii") + b"\n")
            await writer.drain()
        except ConnectionError:
            log.info("Client disconnected before getting the result")
        finally:
            writer.close()

def send(number, text):
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.connect(SOCKET_PATH)
        except OSError as e:
            return "Could not connect to renksu, is it running? ({})".format(e)

        with sock.makefile("rw", encoding="ascii") as f:
            f.write(json.dumps({"number": number, "text": text}) + "\n")
            f.flush()

            response = f.readline()

    if not response:
        return "renksu stopped before reporting a result, the message may have been sent"

    return json.loads(response)["error"]

if __name__ == "__main__":
    error = send(sys.argv[1], " ".join(sys.argv[2:]))

    if error:
        sys.exit("Failed: " + error)

    print("Sent")
