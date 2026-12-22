"""Repository for server-side calling settings."""

from __future__ import annotations

from pymongo.collection import Collection
from pymongo.database import Database

from ..models.call_eligibility import CallingSettings


COLLECTION_NAME = "calling_settings"
SETTINGS_ID = "calling"


class CallingSettingsRepository:
    """MongoDB repository for calling cooldown and review settings."""

    def __init__(self, database: Database) -> None:
        self.collection: Collection = database[COLLECTION_NAME]

    def get_settings(self) -> CallingSettings:
        document = self.collection.find_one({"_id": SETTINGS_ID})
        return CallingSettings.from_dict(document)

    def save_settings(self, updates: dict) -> CallingSettings:
        current = self.get_settings().to_dict()
        for key, value in updates.items():
            if key in current:
                current[key] = value
        settings = CallingSettings.from_dict(current)
        payload = settings.to_dict()
        payload["_id"] = SETTINGS_ID
        self.collection.replace_one({"_id": SETTINGS_ID}, payload, upsert=True)
        return settings
