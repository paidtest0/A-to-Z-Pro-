import os
import json
import asyncio
from config import Config

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None


DEFAULT_SETTINGS = {
    "img_host": "catbox",      # catbox | envs | litterbox | imgbb
    "ss_mode": "album",        # album | grid
    "ss_watermark": True,      # True | False
    "sample_mode": "fast",     # fast | accurate
    "upload_as": "video",      # video | document
}


class Database:
    def __init__(self):
        self.use_mongo = bool(Config.MONGO_URI and AsyncIOMotorClient)
        self.json_path = "bot_data.json"
        self._lock = asyncio.Lock()
        self.col = None
        if self.use_mongo:
            client = AsyncIOMotorClient(Config.MONGO_URI)
            db = client["AllInOneMediaBot"]
            self.col = db["users"]

    def _read_json(self) -> dict:
        if not os.path.exists(self.json_path):
            return {}
        try:
            with open(self.json_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _write_json(self, data: dict):
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    async def get_user(self, user_id: int) -> dict:
        uid = str(user_id)
        if self.use_mongo:
            doc = await self.col.find_one({"_id": uid})
            if not doc:
                doc = {"_id": uid, "thumb_file_id": None, "settings": DEFAULT_SETTINGS.copy()}
                await self.col.insert_one(doc)
            merged_settings = {**DEFAULT_SETTINGS, **doc.get("settings", {})}
            doc["settings"] = merged_settings
            return doc

        async with self._lock:
            data = self._read_json()
            if uid not in data:
                data[uid] = {"thumb_file_id": None, "settings": DEFAULT_SETTINGS.copy()}
                self._write_json(data)
            user = data[uid]
            user["settings"] = {**DEFAULT_SETTINGS, **user.get("settings", {})}
            return user

    async def set_thumb(self, user_id: int, file_id: str | None):
        uid = str(user_id)
        await self.get_user(user_id)
        if self.use_mongo:
            await self.col.update_one({"_id": uid}, {"$set": {"thumb_file_id": file_id}})
            return
        async with self._lock:
            data = self._read_json()
            data.setdefault(uid, {"thumb_file_id": None, "settings": DEFAULT_SETTINGS.copy()})
            data[uid]["thumb_file_id"] = file_id
            self._write_json(data)

    async def get_thumb(self, user_id: int) -> str | None:
        user = await self.get_user(user_id)
        return user.get("thumb_file_id")

    async def get_settings(self, user_id: int) -> dict:
        user = await self.get_user(user_id)
        return user["settings"]

    async def update_setting(self, user_id: int, key: str, value):
        uid = str(user_id)
        await self.get_user(user_id)
        if self.use_mongo:
            await self.col.update_one({"_id": uid}, {"$set": {f"settings.{key}": value}})
            return
        async with self._lock:
            data = self._read_json()
            data.setdefault(uid, {"thumb_file_id": None, "settings": DEFAULT_SETTINGS.copy()})
            data[uid].setdefault("settings", DEFAULT_SETTINGS.copy())[key] = value
            self._write_json(data)


db = Database()
