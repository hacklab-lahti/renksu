import datetime
import logging
import random
import re

from gsmmodem import pdu

log = logging.getLogger("sms")

STATUS_RECEIVED = (0, 1)
MAX_PART_AGE = datetime.timedelta(days=1)

class ReceivedMessage:
    def __init__(self, number, text, indexes):
        self.number = number
        self.text = text
        self.indexes = indexes

class _MultipartMessage:
    def __init__(self):
        self.texts = {}
        self.indexes = []
        self.oldest = None

def encode(number, text):
    """Returns a list of (length for AT+CMGS, PDU as hex) tuples, one for each part of the message."""

    if not re.fullmatch(r"\+?[0-9]+", number):
        raise ValueError("Invalid phone number: {}".format(number))

    pdus = pdu.encodeSmsSubmitPdu(
        number,
        _to_utf16_units(text),
        reference=random.randrange(256),
        requestStatusReport=False)

    return [(p.tpduLength, str(p)) for p in pdus]

def parse_stored_messages(lines):
    """Parses a PDU mode AT+CMGL response. Multipart messages that are still missing parts are left out,
    unless they are so old that the rest is unlikely to arrive. Text is None for unusable messages."""

    messages = []
    multipart = {}

    for index, status, data in _find_pdus(lines):
        if status not in STATUS_RECEIVED:
            continue

        try:
            decoded = pdu.decodeSmsPdu(data)
            number, text, sent_at = decoded["number"], decoded["text"], decoded["time"]
        except Exception as e:
            log.error("Unusable message: %s", data, exc_info=e)
            messages.append(ReceivedMessage(None, None, [index]))
            continue

        part = next((e for e in decoded.get("udh", []) if isinstance(e, pdu.Concatenation)), None)
        if part is None or part.parts == 0:
            messages.append(ReceivedMessage(number, _from_utf16_units(text), [index]))
            continue

        message = multipart.setdefault((number, part.reference, part.parts), _MultipartMessage())
        message.texts[part.number] = text
        message.indexes.append(index)
        message.oldest = min(message.oldest or sent_at, sent_at)

    now = datetime.datetime.now(datetime.timezone.utc)

    for (number, _, part_count), message in multipart.items():
        if len(message.texts) < part_count:
            if now - message.oldest < MAX_PART_AGE:
                continue

            log.warning("Only %d/%d parts of message received", len(message.texts), part_count)

        text = "".join(text for _, text in sorted(message.texts.items()))
        messages.append(ReceivedMessage(number, _from_utf16_units(text), message.indexes))

    return messages

def _find_pdus(lines):
    header = None

    for line in lines:
        header_match = re.match(r"\+CMGL: *(\d+),(\d+)", line)

        if header_match:
            header = header_match
        elif header and re.fullmatch(r"[0-9A-Fa-f]+", line):
            yield int(header.group(1)), int(header.group(2)), line

            header = None

# The PDU library handles one 16-bit unit per character, so characters outside the BMP (such as emoji)
# have to be passed to and from it as surrogate pairs.

def _to_utf16_units(text):
    data = text.encode("utf-16-be", "surrogatepass")
    return "".join(chr(high << 8 | low) for high, low in zip(data[::2], data[1::2]))

def _from_utf16_units(text):
    return text.encode("utf-16-be", "surrogatepass").decode("utf-16-be", "replace")
