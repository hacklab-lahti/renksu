import asyncio
import aiohttp
import logging
import time

log = logging.getLogger("telegram")

def format_sms(number, text):
    return "\U0001F4E9 {}\n{}".format(number or "Tuntematon numero", text)

class Telegram:
    def __init__(self, settings):
        self.settings = settings
        self.started = time.time()

    def message(self, text):
        if time.time() - self.started < 10:
            log.info("Ignoring Telegram message (just started): {}".format(text))
            return

        params = {
            "chat_id": self.settings.get("chat_id"),
            "text": text,
            "disable_notification": "true",
        }

        message_thread_id = self.settings.get("message_thread_id", None)
        if message_thread_id:
            params["message_thread_id"] = message_thread_id

        asyncio.ensure_future(self._send(params))

    def sms_received(self, number, text):
        chat_id = self.settings.get("sms_chat_id", None)
        if not chat_id:
            return

        asyncio.ensure_future(self._send({
            "chat_id": chat_id,
            "text": format_sms(number, text),
        }))

    async def _send(self, params):
        try:
            url = "https://api.telegram.org/bot{}/sendMessage".format(self.settings.get("bot_token"))

            async with aiohttp.ClientSession() as session:
                async with session.post(url, data=params, timeout=10) as resp:
                    body = await resp.text()

                    if resp.status == 200:
                        log.debug("Telegram message sent, response from server: {}".format(body))
                    else:
                        log.error("Telegram rejected message: HTTP {} {}".format(resp.status, body))
        except Exception as e:
            log.error("Failed to send Telegram message", exc_info=e)

class MockTelegram:
    def __init__(self, mock):
        self.mock = mock

    def message(self, text):
        self.mock.log("Sending to Telegram: {}".format(text))

    def sms_received(self, number, text):
        self.mock.log("Sending SMS to Telegram: {}".format(format_sms(number, text)))
