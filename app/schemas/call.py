"""Pydantic schemas for call outcomes, queue eligibility, and calling settings."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from ..models.call_eligibility import CallingSettings
from ..services.call_eligibility_service import CallQueueItem
from .lead import CallOutcomeResponse, LeadResponse, business_to_response


class CallOutcomeCreateRequest(BaseModel):
    outcome: str
    notes: str = ""
    occurred_at: datetime | None = None
    outcome_id: str | None = None
    email: str | None = None
    contact_name: str | None = None
    callback_at: datetime | None = None
    cooldown_hours: int | None = Field(default=None, ge=0)


class CallingSettingsResponse(BaseModel):
    no_answer_cooldown_hours: int
    voicemail_cooldown_hours: int
    max_unanswered_attempts: int | None = None


class CallingSettingsUpdateRequest(BaseModel):
    no_answer_cooldown_hours: int | None = Field(default=None, ge=1)
    voicemail_cooldown_hours: int | None = Field(default=None, ge=1)
    max_unanswered_attempts: int | None = Field(default=None, ge=1)


class CallQueueLeadResponse(LeadResponse):
    call_queue_category: str
    call_queue_categories: list[str] = Field(default_factory=list)


class CallQueueResponse(BaseModel):
    items: list[CallQueueLeadResponse]
    total: int
    page: int
    page_size: int
    has_next_page: bool
    category: str
    override_early: bool = False


def calling_settings_to_response(settings: CallingSettings) -> CallingSettingsResponse:
    return CallingSettingsResponse(
        no_answer_cooldown_hours=settings.no_answer_cooldown_hours,
        voicemail_cooldown_hours=settings.voicemail_cooldown_hours,
        max_unanswered_attempts=settings.max_unanswered_attempts,
    )


def call_queue_item_to_response(item: CallQueueItem) -> CallQueueLeadResponse:
    lead_response = business_to_response(item.lead)
    payload = lead_response.model_dump()
    payload["call_queue_category"] = item.category
    payload["call_queue_categories"] = item.categories
    return CallQueueLeadResponse(**payload)


# Re-export for callers that previously imported the outcome response from this module.
__all__ = [
    "CallOutcomeCreateRequest",
    "CallOutcomeResponse",
    "CallQueueLeadResponse",
    "CallQueueResponse",
    "CallingSettingsResponse",
    "CallingSettingsUpdateRequest",
    "call_queue_item_to_response",
    "calling_settings_to_response",
]
