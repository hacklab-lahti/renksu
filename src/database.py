import aiohttp
import asyncio
import csv
import datetime
import json
import logging
import os
import time

import utils

log = logging.getLogger("database")

csv.register_dialect(
    "Renksu",
    skipinitialspace=True,
    lineterminator="\n")

ONE_DAY = 60 * 60 * 24

class MemberInfo:
    def __init__(self, id, name, phone_number, active_until, public_name, tag_ids):
        if tag_ids is None:
            tag_ids = []

        if not isinstance(tag_ids, list) or not all(isinstance(t, str) for t in tag_ids):
            raise ValueError("tag_ids must be an array of strings, got {!r}".format(tag_ids))

        tag_ids = [t.replace(" ", "").lower() for t in tag_ids]
        tag_ids = [t for t in tag_ids if t]

        self.id = id
        self.name = name
        self.phone_number = phone_number
        self.active_until = active_until
        self.public_name = public_name
        self.tag_ids = tag_ids

    def get_days_until_expiration(self):
        return int(((self.active_until - time.time()) // ONE_DAY) + 1)

    @property
    def display_name(self):
        return "{} (#{})".format(self.name, self.id)

    def get_public_name(self):
        return (self.public_name if self.public_name else "Joku jäsen")

    def __eq__(self, other):
        return (self.id == other.id and self.name == other.name
            and self.phone_number == other.phone_number
            and self.active_until == other.active_until
            and self.public_name == other.public_name
            and self.tag_ids == other.tag_ids)

class Database:
    def __init__(self, settings):
        self.address = settings.get("address")
        self.update_interval_seconds = settings.getint("update_interval_seconds")
        # Sent verbatim as the Authorization header, e.g. "Bearer <token>"
        self.authorization = settings.get("authorization", fallback=None) or None
        # If set, IDs of unknown tags are POSTed here so they can be registered in the backend
        self.unknown_tag_address = settings.get("unknown_tag_address", fallback=None) or None

        self.file_name = "members.json"
        self.members = []

    def start(self):
        self.http_session = aiohttp.ClientSession()

        self._load_from_file()

        utils.Timer(self._update, self.update_interval_seconds, True)

    def _headers(self):
        headers = {}
        if self.authorization:
            headers["Authorization"] = self.authorization

        return headers

    async def _update(self, timeout=10):
        if "://" in self.address:
            async with self.http_session.get(self.address, headers=self._headers(), timeout=timeout) as resp:
                self._update_database(json.loads(await resp.text()))
        else:
            with open(self.address, "r", encoding="utf-8") as f:
                self._update_database(self._read_csv(f))

    @staticmethod
    def _read_csv(f):
        # CSV (only used for testing) can't hold arrays, so tag_ids is a semicolon separated string
        # there. Split it into the array form used in JSON.
        rows = []

        for row in csv.DictReader(f, dialect="Renksu"):
            row["tag_ids"] = (row.get("tag_ids") or "").split(";")
            rows.append(row)

        return rows

    def _update_database(self, data):
        if not data:
            return

        try:
            new_members = []

            for mdata in data:
                new_members.append(
                    MemberInfo(
                        int(mdata["id"]),
                        str(mdata["name"]),
                        str(mdata["phone_number"]),
                        int(time.mktime(time.strptime(mdata["active_until"], "%Y-%m-%d"))),
                        mdata.get("public_name", None) or None,
                        mdata.get("tag_ids", None) or None))

            if new_members != self.members:
                self.members = new_members

                log.debug("Database updated. Saving to file.")
                self._save_to_file()
        except Exception as e:
            log.error("Failed to deserialize database data. Database was not updated.", exc_info=e)

    def _load_from_file(self):
        if not os.path.exists(self.file_name):
            return

        try:
            with open(self.file_name, "r", encoding="utf-8") as f:
                json_str = f.read()

            self._update_database(json.loads(json_str))
        except Exception as e:
            log.error("Failed to load database", exc_info=e)

    def _save_to_file(self):
        try:
            temp_file_name = self.file_name + ".tmp"

            with open(temp_file_name, "w", encoding="utf-8") as f:
                f.write(json.dumps(list(map(lambda m: {
                    "id": m.id,
                    "name": m.name,
                    "phone_number": m.phone_number,
                    "active_until": time.strftime("%Y-%m-%d", time.gmtime(m.active_until)),
                    "public_name": m.public_name,
                    "tag_ids": m.tag_ids,
                }, self.members)), indent=True))

            os.rename(temp_file_name, self.file_name)
        except Exception as e:
            log.error("Failed to save database", exc_info=e)

    @property
    def reports_unknown_tags(self):
        return bool(self.unknown_tag_address)

    def refresh(self):
        """Fetches the database now instead of waiting for the next regular update."""

        utils.run_background(self._update())

    async def report_unknown_tag(self, tag_id, timeout=3):
        """Sends an unknown tag ID to the backend, if enabled, and returns the backend's result
        ("ignored", "first_read", "registered", "mismatch" or "taken"), or None if reporting is
        disabled or failed.

        Every read is sent, including repeated reads of the same tag: the backend compares them to
        detect tags that report a random ID on each read."""

        if not self.reports_unknown_tags or not tag_id:
            return None

        data = {
            "tag_id": tag_id,
            "read_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        try:
            async with self.http_session.post(
                    self.unknown_tag_address, json=data, headers=self._headers(),
                    timeout=timeout) as resp:
                body = await resp.text()

                if resp.status != 200:
                    log.error("Backend rejected unknown tag report: HTTP %d %s",
                        resp.status, body[:200])
                    return None

                result = json.loads(body)["result"]
                log.debug("Unknown tag report result: %s", result)
                return result
        except Exception as e:
            log.error("Failed to report unknown tag", exc_info=e)
            return None

    async def get_member_by_number(self, number):
        if not number:
            return None

        return await self._find_member(lambda m: m.phone_number == number)

    async def get_member_by_tag_id(self, tag_id):
        if not tag_id:
            return None

        return await self._find_member(lambda m: tag_id in m.tag_ids)

    async def _find_member(self, predicate):
        return next((m for m in self.members if predicate(m)), None)

if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)-15s %(name)s %(message)s", level=logging.DEBUG)

    print("Testing Database")

    db = Database(
        address="/home/hacklab/members.csv",
        update_interval=10)
    db.start()

    asyncio.get_event_loop().run_forever()
