"""Repository layer for business lead persistence."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database

from ..models.business import (
    CONTACT_OUTREACH_ACTIONS,
    OUTREACH_ACTION_TYPES,
    OUTREACH_STATUSES,
    compute_outreach_action_id,
    Business,
    OutreachAction,
    utc_now,
)
from ..models.call_eligibility import (
    CALL_STATE_FIELDS,
    CallingSettings,
    apply_call_outcome_to_lead,
    call_state_updates_from_lead,
    default_call_state_for_insert,
    evaluate_call_eligibility,
    phone_digits,
    reactivate_lead_for_calling,
    refresh_phone_validity,
)


COLLECTION_NAME = "business_leads"
PRIORITY_VALUES = {"High", "Medium", "Low", "Unscored"}

SORTABLE_FIELDS = {
    "created_at": "created_at",
    "updated_at": "updated_at",
    "priority_score": "priority_score",
    "website_quality_score": "website_quality_score",
    "business_name": "business_name",
}


@dataclass(slots=True)
class LeadFilters:
    """Database filters for lead list queries."""

    search_text: str = ""
    search_keyword: str = ""
    city: str = ""
    state: str = ""
    priority_score: str = ""
    has_website: bool | None = None
    website_type: str = ""
    contacted: bool | None = None
    archived: bool | None = False
    search_id: str = ""


class LeadRepository:
    """MongoDB repository for business lead records."""

    def __init__(self, database: Database) -> None:
        self.collection: Collection = database[COLLECTION_NAME]
        self._indexes_ready = False

    def ensure_indexes(self) -> None:
        if self._indexes_ready:
            return

        self.collection.create_index("dedupe_key", unique=True)
        self.collection.create_index([("created_at", DESCENDING)])
        self.collection.create_index([("updated_at", DESCENDING)])
        self.collection.create_index([("priority_score", ASCENDING)])
        self.collection.create_index(
            [("search_keyword", ASCENDING), ("city", ASCENDING), ("state", ASCENDING)]
        )
        self.collection.create_index([("has_website", ASCENDING), ("website_type", ASCENDING)])
        self.collection.create_index([("archived", ASCENDING)])
        self.collection.create_index([("search_id", ASCENDING)])
        self.collection.create_index([("next_eligible_call_at", ASCENDING)])
        self.collection.create_index([("last_call_outcome", ASCENDING)])
        self.collection.create_index([("outreach_status", ASCENDING)])
        self._indexes_ready = True

    def upsert_business(self, business: Business, search_id: str | None = None) -> Business:
        self.ensure_indexes()
        if search_id:
            business.search_id = search_id

        document = business.to_mongo_document()
        created_at = document.pop("created_at")
        contacted = document.pop("contacted", False)
        archived = document.pop("archived", False)
        archived_at = document.pop("archived_at", None)
        outreach_status = document.pop("outreach_status", "New")
        next_action = document.pop("next_action", None)
        follow_up_date = document.pop("follow_up_date", None)
        outreach_history = document.pop("outreach_history", [])
        for field_name in CALL_STATE_FIELDS:
            document.pop(field_name, None)
        document["updated_at"] = utc_now()

        existing = self.collection.find_one({"dedupe_key": document["dedupe_key"]})
        insert_defaults = {
            "created_at": created_at,
            "contacted": contacted,
            "archived": archived,
            "archived_at": archived_at,
            "outreach_status": outreach_status,
            "next_action": next_action,
            "follow_up_date": follow_up_date,
            "outreach_history": outreach_history,
            **default_call_state_for_insert(business),
        }

        if existing:
            if existing.get("manual_priority"):
                document["priority_score"] = existing.get("priority_score", document["priority_score"])
                document["manual_priority"] = True
            if existing.get("notes"):
                document["notes"] = existing["notes"]

            previous_phone = existing.get("phone")
            incoming_phone = document.get("phone")
            phone_changed = phone_digits(previous_phone) != phone_digits(incoming_phone)
            if phone_changed and incoming_phone:
                refreshed = Business.from_mongo_document(existing)
                refreshed.phone = incoming_phone
                refresh_phone_validity(refreshed, previous_phone=previous_phone)
                document["phone_valid"] = refreshed.phone_valid
                document["phone_invalid_reason"] = refreshed.phone_invalid_reason
            elif previous_phone:
                document["phone"] = previous_phone

        saved = self.collection.find_one_and_update(
            {"dedupe_key": document["dedupe_key"]},
            {
                "$set": document,
                "$setOnInsert": insert_defaults,
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(saved)

    def upsert_many(self, businesses: list[Business], search_id: str | None = None) -> list[Business]:
        return [self.upsert_business(business, search_id=search_id) for business in businesses]

    def find_by_id(self, lead_id: str) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id):
            return None

        document = self.collection.find_one({"_id": ObjectId(lead_id)})
        return Business.from_mongo_document(document) if document else None

    def find_leads_paginated(
        self,
        filters: LeadFilters | None = None,
        skip: int = 0,
        limit: int = 25,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> tuple[list[Business], int]:
        self.ensure_indexes()
        query = self._build_query(filters or LeadFilters())
        sort_field = SORTABLE_FIELDS.get(sort_by, "created_at")
        direction = DESCENDING if sort_order.lower() == "desc" else ASCENDING

        total = self.collection.count_documents(query)
        cursor = (
            self.collection.find(query)
            .sort(sort_field, direction)
            .skip(max(skip, 0))
            .limit(max(limit, 1))
        )
        return [Business.from_mongo_document(document) for document in cursor], total

    def patch_lead(self, lead_id: str, updates: dict[str, Any]) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id) or not updates:
            return None

        if "outreach_status" in updates and updates["outreach_status"] not in OUTREACH_STATUSES:
            return None

        if "priority_score" in updates and updates["priority_score"] not in PRIORITY_VALUES:
            return None

        if "notes" in updates and isinstance(updates["notes"], list):
            updates["notes"] = "; ".join(note for note in updates["notes"] if note)

        if updates.get("archived") is True:
            updates.setdefault("archived_at", utc_now())
        elif updates.get("archived") is False:
            updates["archived_at"] = None

        if "phone" in updates or "email" in updates or "contact_name" in updates:
            document = self.collection.find_one({"_id": ObjectId(lead_id)})
            if document is None:
                return None
            lead = Business.from_mongo_document(document)
            previous_phone = lead.phone
            if "phone" in updates:
                lead.phone = updates.get("phone")
                refresh_phone_validity(lead, previous_phone=previous_phone)
                updates["phone_valid"] = lead.phone_valid
                updates["phone_invalid_reason"] = lead.phone_invalid_reason
            if "email" in updates:
                email = updates.get("email")
                updates["email"] = str(email).strip() if email else None
            if "contact_name" in updates:
                contact_name = updates.get("contact_name")
                updates["contact_name"] = str(contact_name).strip() if contact_name else None

        if "outreach_status" in updates and "contacted" not in updates:
            document = self.collection.find_one({"_id": ObjectId(lead_id)})
            if document:
                history = list(document.get("outreach_history", []))
                has_contact = any(
                    item.get("action_type") in CONTACT_OUTREACH_ACTIONS for item in history
                )
                updates["contacted"] = has_contact
                if updates["outreach_status"] == "Contacted" and not has_contact:
                    updates["outreach_status"] = "New"

        updates["updated_at"] = utc_now()

        updated = self.collection.find_one_and_update(
            {"_id": ObjectId(lead_id)},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(updated) if updated else None

    def add_outreach_action(self, lead_id: str, action: OutreachAction) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id):
            return None
        if action.action_type not in OUTREACH_ACTION_TYPES:
            return None

        if not action.action_id:
            action.action_id = str(uuid.uuid4())

        action_document = action.to_dict()
        updates: dict[str, Any] = {"updated_at": utc_now()}
        if action.action_type in CONTACT_OUTREACH_ACTIONS:
            updates["contacted"] = True
            updates["outreach_status"] = "Contacted"
        elif action.action_type == "Follow-Up Scheduled":
            updates["outreach_status"] = "Follow-Up Scheduled"

        updated = self.collection.find_one_and_update(
            {"_id": ObjectId(lead_id)},
            {
                "$push": {"outreach_history": action_document},
                "$set": updates,
            },
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(updated) if updated else None

    def update_outreach_action(
        self,
        lead_id: str,
        action_id: str,
        action: OutreachAction,
    ) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id) or action.action_type not in OUTREACH_ACTION_TYPES:
            return None

        document = self.collection.find_one({"_id": ObjectId(lead_id)})
        if not document:
            return None

        history = list(document.get("outreach_history", []))
        index = self._find_outreach_action_index(lead_id, history, action_id)
        if index is None:
            return None

        action.action_id = action_id
        history[index] = action.to_dict()

        updates: dict[str, Any] = {
            "outreach_history": history,
            "updated_at": utc_now(),
        }
        updates.update(
            self._contact_flags_from_history(
                history,
                document.get("outreach_status"),
            )
        )

        updated = self.collection.find_one_and_update(
            {"_id": ObjectId(lead_id)},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(updated) if updated else None

    def delete_outreach_action(self, lead_id: str, action_id: str) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id):
            return None

        document = self.collection.find_one({"_id": ObjectId(lead_id)})
        if not document:
            return None

        history = list(document.get("outreach_history", []))
        index = self._find_outreach_action_index(lead_id, history, action_id)
        if index is None:
            return None

        history.pop(index)
        updates: dict[str, Any] = {
            "outreach_history": history,
            "updated_at": utc_now(),
        }
        updates.update(
            self._contact_flags_from_history(
                history,
                document.get("outreach_status"),
            )
        )

        updated = self.collection.find_one_and_update(
            {"_id": ObjectId(lead_id)},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(updated) if updated else None

    def _contact_flags_from_history(
        self,
        history: list[dict[str, Any]],
        current_status: str | None,
    ) -> dict[str, Any]:
        has_contact = any(
            item.get("action_type") in CONTACT_OUTREACH_ACTIONS for item in history
        )
        updates: dict[str, Any] = {"contacted": has_contact}
        if not has_contact and current_status == "Contacted":
            updates["outreach_status"] = "New"
        return updates

    def _find_outreach_action_index(
        self,
        lead_id: str,
        history: list[dict[str, Any]],
        action_id: str,
    ) -> int | None:
        for index, item in enumerate(history):
            stored_id = item.get("action_id") or compute_outreach_action_id(
                lead_id=lead_id,
                index=index,
                item=item,
            )
            if stored_id == action_id:
                return index
        return None

    def _build_query(self, filters: LeadFilters) -> dict[str, Any]:
        query: dict[str, Any] = {}

        if filters.search_text:
            pattern = re.escape(filters.search_text.strip())
            query["$or"] = [
                {"business_name": {"$regex": pattern, "$options": "i"}},
                {"phone": {"$regex": pattern, "$options": "i"}},
                {"address": {"$regex": pattern, "$options": "i"}},
                {"website": {"$regex": pattern, "$options": "i"}},
                {"notes": {"$regex": pattern, "$options": "i"}},
            ]

        if filters.search_keyword:
            query["search_keyword"] = filters.search_keyword

        if filters.city:
            query["city"] = filters.city

        if filters.state:
            query["state"] = filters.state

        if filters.priority_score:
            query["priority_score"] = filters.priority_score

        if filters.has_website is not None:
            query["has_website"] = filters.has_website

        if filters.website_type:
            query["website_type"] = filters.website_type

        if filters.contacted is not None:
            query["contacted"] = filters.contacted

        if filters.search_id and ObjectId.is_valid(filters.search_id):
            query["search_id"] = ObjectId(filters.search_id)

        if filters.archived is True:
            query["archived"] = True
        elif filters.archived is False:
            query["archived"] = {"$ne": True}

        return query

    def find_call_queue_candidates(self) -> list[Business]:
        """Load non-archived leads for in-memory eligibility evaluation."""

        self.ensure_indexes()
        cursor = self.collection.find({"archived": {"$ne": True}})
        return [Business.from_mongo_document(document) for document in cursor]

    def apply_call_outcome(
        self,
        lead_id: str,
        *,
        outcome: str,
        outcome_id: str,
        occurred_at,
        notes: str = "",
        email: str | None = None,
        contact_name: str | None = None,
        callback_at=None,
        cooldown_hours: int | None = None,
        settings: CallingSettings | None = None,
    ) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id):
            return None

        document = self.collection.find_one({"_id": ObjectId(lead_id)})
        if not document:
            return None

        lead = Business.from_mongo_document(document)
        if outcome_id in lead.call_outcome_ids:
            return lead

        apply_call_outcome_to_lead(
            lead,
            outcome=outcome,
            outcome_id=outcome_id,
            occurred_at=occurred_at,
            notes=notes,
            email=email,
            contact_name=contact_name,
            callback_at=callback_at,
            cooldown_hours=cooldown_hours,
            settings=settings,
        )
        updates = call_state_updates_from_lead(lead)
        updated = self.collection.find_one_and_update(
            {
                "_id": ObjectId(lead_id),
                "call_outcome_ids": {"$ne": outcome_id},
            },
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            current = self.collection.find_one({"_id": ObjectId(lead_id)})
            return Business.from_mongo_document(current) if current else None
        return Business.from_mongo_document(updated)

    def reactivate_lead(self, lead_id: str) -> Business | None:
        self.ensure_indexes()
        if not ObjectId.is_valid(lead_id):
            return None

        document = self.collection.find_one({"_id": ObjectId(lead_id)})
        if not document:
            return None

        lead = reactivate_lead_for_calling(Business.from_mongo_document(document))
        updates = call_state_updates_from_lead(lead)
        updated = self.collection.find_one_and_update(
            {"_id": ObjectId(lead_id)},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return Business.from_mongo_document(updated) if updated else None

    def persist_computed_eligibility(
        self,
        lead: Business,
        settings: CallingSettings | None = None,
    ) -> None:
        """Refresh stored automatic eligibility from current timestamps."""

        if not lead.lead_id or not ObjectId.is_valid(lead.lead_id):
            return
        snapshot = evaluate_call_eligibility(lead, settings)
        stored_eligible = bool(lead.automatic_calling_eligible)
        stored_review = bool(lead.requires_review)
        lead.automatic_calling_eligible = snapshot.automatic_calling_eligible
        lead.requires_review = snapshot.requires_review
        if (
            stored_eligible == snapshot.automatic_calling_eligible
            and stored_review == snapshot.requires_review
        ):
            return
        self.collection.update_one(
            {"_id": ObjectId(lead.lead_id)},
            {
                "$set": {
                    "automatic_calling_eligible": snapshot.automatic_calling_eligible,
                    "requires_review": snapshot.requires_review,
                }
            },
        )
