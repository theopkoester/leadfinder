"""Persistent call outcomes and queue eligibility rules."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .business import Business, utc_now


CALL_OUTCOMES = (
    "No Answer",
    "Left Voicemail",
    "Not Interested",
    "Interested",
    "Requested Callback",
    "Wrong Number",
)

UNANSWERED_CALL_OUTCOMES = frozenset({"No Answer", "Left Voicemail"})
LEGACY_CALL_ACTION_TYPES = frozenset({"Called", "Voicemail"})

CLOSED_OUTREACH_STATUSES = frozenset({"Closed Won", "Closed Lost"})
PROSPECTING_OUTREACH_STATUSES = frozenset({"New", "Contacted"})

QUEUE_READY_TO_CALL = "Ready to Call"
QUEUE_NEVER_CONTACTED = "Never Contacted"
QUEUE_ELIGIBLE_FOR_RETRY = "Eligible for Retry"
QUEUE_COOLING_DOWN = "Cooling Down"
QUEUE_SCHEDULED_CALLBACKS = "Scheduled Callbacks"
QUEUE_REQUIRES_REVIEW = "Requires Review"

CALL_QUEUE_CATEGORIES = (
    QUEUE_READY_TO_CALL,
    QUEUE_NEVER_CONTACTED,
    QUEUE_ELIGIBLE_FOR_RETRY,
    QUEUE_COOLING_DOWN,
    QUEUE_SCHEDULED_CALLBACKS,
    QUEUE_REQUIRES_REVIEW,
)

CALL_QUEUE_CATEGORY_ALIASES = {
    "ready to call": QUEUE_READY_TO_CALL,
    "ready_to_call": QUEUE_READY_TO_CALL,
    "never contacted": QUEUE_NEVER_CONTACTED,
    "never_contacted": QUEUE_NEVER_CONTACTED,
    "eligible for retry": QUEUE_ELIGIBLE_FOR_RETRY,
    "eligible_for_retry": QUEUE_ELIGIBLE_FOR_RETRY,
    "cooling down": QUEUE_COOLING_DOWN,
    "cooling_down": QUEUE_COOLING_DOWN,
    "scheduled callbacks": QUEUE_SCHEDULED_CALLBACKS,
    "scheduled_callbacks": QUEUE_SCHEDULED_CALLBACKS,
    "requires review": QUEUE_REQUIRES_REVIEW,
    "requires_review": QUEUE_REQUIRES_REVIEW,
}

DEFAULT_NO_ANSWER_COOLDOWN_HOURS = 24
DEFAULT_VOICEMAIL_COOLDOWN_HOURS = 72
MIN_VALID_PHONE_DIGITS = 10

CALL_STATE_FIELDS = (
    "email",
    "contact_name",
    "last_call_attempt_at",
    "last_call_outcome",
    "last_call_outcome_at",
    "call_attempt_count",
    "consecutive_unanswered_attempts",
    "next_eligible_call_at",
    "phone_valid",
    "phone_invalid_reason",
    "automatic_calling_eligible",
    "requires_review",
    "callback_pending",
    "call_outcomes",
    "call_outcome_ids",
)


class CallOutcomeError(ValueError):
    """Raised when a call outcome request cannot be applied."""


@dataclass(slots=True)
class CallingSettings:
    """Server-side calling cooldowns and review thresholds."""

    no_answer_cooldown_hours: int = DEFAULT_NO_ANSWER_COOLDOWN_HOURS
    voicemail_cooldown_hours: int = DEFAULT_VOICEMAIL_COOLDOWN_HOURS
    max_unanswered_attempts: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "no_answer_cooldown_hours": self.no_answer_cooldown_hours,
            "voicemail_cooldown_hours": self.voicemail_cooldown_hours,
            "max_unanswered_attempts": self.max_unanswered_attempts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CallingSettings":
        payload = data or {}
        max_unanswered = payload.get("max_unanswered_attempts")
        parsed_max: int | None
        if max_unanswered in (None, ""):
            parsed_max = None
        else:
            parsed_max = int(max_unanswered)
            if parsed_max < 1:
                parsed_max = None
        return cls(
            no_answer_cooldown_hours=_positive_int(
                payload.get("no_answer_cooldown_hours"),
                DEFAULT_NO_ANSWER_COOLDOWN_HOURS,
            ),
            voicemail_cooldown_hours=_positive_int(
                payload.get("voicemail_cooldown_hours"),
                DEFAULT_VOICEMAIL_COOLDOWN_HOURS,
            ),
            max_unanswered_attempts=parsed_max,
        )


@dataclass(slots=True)
class CallOutcomeRecord:
    """One persisted call outcome."""

    outcome_id: str
    outcome: str
    occurred_at: datetime
    notes: str = ""
    email: str | None = None
    contact_name: str | None = None
    callback_at: datetime | None = None
    cooldown_hours: int | None = None
    next_eligible_call_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome_id": self.outcome_id,
            "outcome": self.outcome,
            "occurred_at": self.occurred_at,
            "notes": self.notes,
            "email": self.email,
            "contact_name": self.contact_name,
            "callback_at": self.callback_at,
            "cooldown_hours": self.cooldown_hours,
            "next_eligible_call_at": self.next_eligible_call_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CallOutcomeRecord":
        occurred_at = ensure_utc(data.get("occurred_at")) or utc_now()
        cooldown_hours = data.get("cooldown_hours")
        return cls(
            outcome_id=str(data.get("outcome_id") or ""),
            outcome=str(data.get("outcome") or ""),
            occurred_at=occurred_at,
            notes=str(data.get("notes") or ""),
            email=data.get("email"),
            contact_name=data.get("contact_name"),
            callback_at=ensure_utc(data.get("callback_at")),
            cooldown_hours=int(cooldown_hours) if cooldown_hours is not None else None,
            next_eligible_call_at=ensure_utc(data.get("next_eligible_call_at")),
        )


@dataclass(slots=True)
class CallEligibilitySnapshot:
    """Computed calling state for a lead at a point in time."""

    phone_valid: bool
    automatic_calling_eligible: bool
    queue_categories: list[str] = field(default_factory=list)
    next_eligible_call_at: datetime | None = None
    cooling_down: bool = False
    requires_review: bool = False
    callback_pending: bool = False
    closed: bool = False
    prospecting: bool = False
    never_contacted: bool = False
    eligible_for_retry: bool = False


def ensure_utc(value: datetime | None) -> datetime | None:
    """Normalize naive or offset timestamps to timezone-aware UTC."""

    if value is None:
        return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def phone_digits(value: str | None) -> str:
    return re.sub(r"\D+", "", value or "")


def phone_looks_valid(phone: str | None) -> bool:
    return len(phone_digits(phone)) >= MIN_VALID_PHONE_DIGITS


def normalize_email(value: str | None) -> str | None:
    email = (value or "").strip()
    if not email:
        return None
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise CallOutcomeError("A confirmed email address is required")
    return email


def resolve_queue_category(value: str | None) -> str:
    if not value:
        return QUEUE_READY_TO_CALL
    resolved = CALL_QUEUE_CATEGORY_ALIASES.get(value.strip().lower())
    if resolved is None:
        raise CallOutcomeError(f"Unknown call queue category: {value}")
    return resolved


def lead_phone_is_valid(lead: Business) -> bool:
    if lead.phone_valid is False:
        return False
    return phone_looks_valid(lead.phone)


def lead_is_closed(lead: Business) -> bool:
    return lead.outreach_status in CLOSED_OUTREACH_STATUSES


def lead_is_prospecting(lead: Business) -> bool:
    return lead.outreach_status in PROSPECTING_OUTREACH_STATUSES


def lead_has_prior_call_attempt(lead: Business) -> bool:
    if lead.call_attempt_count > 0 or lead.last_call_attempt_at is not None:
        return True
    return any(action.action_type in LEGACY_CALL_ACTION_TYPES for action in lead.outreach_history)


def lead_callback_pending(lead: Business) -> bool:
    if lead.callback_pending or lead.last_call_outcome == "Requested Callback":
        return True
    return lead.outreach_status == "Follow-Up Scheduled"


def next_eligible_has_passed(lead: Business, now: datetime) -> bool:
    next_eligible = ensure_utc(lead.next_eligible_call_at)
    if next_eligible is None:
        return True
    return next_eligible <= now


def evaluate_call_eligibility(
    lead: Business,
    settings: CallingSettings | None = None,
    now: datetime | None = None,
    *,
    override_early: bool = False,
) -> CallEligibilitySnapshot:
    """Compute queue membership from stored timestamps and status fields."""

    current_time = ensure_utc(now) or utc_now()
    calling_settings = settings or CallingSettings()
    phone_valid = lead_phone_is_valid(lead)
    closed = lead_is_closed(lead)
    prospecting = lead_is_prospecting(lead)
    callback_pending = lead_callback_pending(lead)
    requires_review = bool(lead.requires_review)
    if (
        calling_settings.max_unanswered_attempts is not None
        and lead.consecutive_unanswered_attempts >= calling_settings.max_unanswered_attempts
        and lead_has_prior_call_attempt(lead)
    ):
        requires_review = True

    cooling_down = (
        phone_valid
        and not lead.archived
        and not closed
        and prospecting
        and not callback_pending
        and not requires_review
        and not next_eligible_has_passed(lead, current_time)
    )
    ready_without_override = (
        phone_valid
        and not lead.archived
        and not closed
        and prospecting
        and not callback_pending
        and not requires_review
        and next_eligible_has_passed(lead, current_time)
    )
    ready = ready_without_override or (override_early and cooling_down)
    never_contacted = ready_without_override and not lead_has_prior_call_attempt(lead)
    eligible_for_retry = ready_without_override and lead_has_prior_call_attempt(lead)

    categories: list[str] = []
    if ready:
        categories.append(QUEUE_READY_TO_CALL)
    if never_contacted:
        categories.append(QUEUE_NEVER_CONTACTED)
    if eligible_for_retry:
        categories.append(QUEUE_ELIGIBLE_FOR_RETRY)
    if cooling_down:
        categories.append(QUEUE_COOLING_DOWN)
    if callback_pending and not lead.archived and not closed and phone_valid:
        categories.append(QUEUE_SCHEDULED_CALLBACKS)
    if requires_review and not lead.archived and not closed:
        categories.append(QUEUE_REQUIRES_REVIEW)

    return CallEligibilitySnapshot(
        phone_valid=phone_valid,
        automatic_calling_eligible=ready_without_override,
        queue_categories=categories,
        next_eligible_call_at=ensure_utc(lead.next_eligible_call_at),
        cooling_down=cooling_down,
        requires_review=requires_review,
        callback_pending=callback_pending,
        closed=closed,
        prospecting=prospecting,
        never_contacted=never_contacted,
        eligible_for_retry=eligible_for_retry,
    )


def apply_call_outcome_to_lead(
    lead: Business,
    *,
    outcome: str,
    outcome_id: str,
    occurred_at: datetime,
    notes: str = "",
    email: str | None = None,
    contact_name: str | None = None,
    callback_at: datetime | None = None,
    cooldown_hours: int | None = None,
    settings: CallingSettings | None = None,
) -> tuple[Business, CallOutcomeRecord]:
    """Mutate lead call state for one explicit outcome and return the stored record."""

    if outcome not in CALL_OUTCOMES:
        raise CallOutcomeError(f"Unsupported call outcome: {outcome}")
    if outcome_id in lead.call_outcome_ids:
        existing = next(
            (item for item in lead.call_outcomes if item.outcome_id == outcome_id),
            None,
        )
        if existing is not None:
            return lead, existing

    calling_settings = settings or CallingSettings()
    occurred_at_utc = ensure_utc(occurred_at) or utc_now()
    callback_at_utc = ensure_utc(callback_at)
    confirmed_email = None
    stored_contact_name = (contact_name or "").strip() or None

    if outcome == "Interested":
        confirmed_email = normalize_email(email)
        if confirmed_email is None:
            raise CallOutcomeError("Interested outcomes require a confirmed email address")

    if cooldown_hours is not None and cooldown_hours < 0:
        raise CallOutcomeError("cooldown_hours must be zero or greater")

    applied_cooldown_hours: int | None = None
    next_eligible: datetime | None = None

    lead.call_attempt_count += 1
    lead.last_call_attempt_at = occurred_at_utc
    lead.last_call_outcome = outcome
    lead.last_call_outcome_at = occurred_at_utc
    lead.contacted = True
    lead.callback_pending = False

    if outcome in UNANSWERED_CALL_OUTCOMES:
        lead.consecutive_unanswered_attempts += 1
    else:
        lead.consecutive_unanswered_attempts = 0

    if outcome == "No Answer":
        applied_cooldown_hours = (
            cooldown_hours
            if cooldown_hours is not None
            else calling_settings.no_answer_cooldown_hours
        )
        next_eligible = occurred_at_utc + timedelta(hours=applied_cooldown_hours)
        lead.next_eligible_call_at = next_eligible
    elif outcome == "Left Voicemail":
        applied_cooldown_hours = (
            cooldown_hours
            if cooldown_hours is not None
            else calling_settings.voicemail_cooldown_hours
        )
        next_eligible = occurred_at_utc + timedelta(hours=applied_cooldown_hours)
        lead.next_eligible_call_at = next_eligible
        if lead.outreach_status == "New":
            lead.outreach_status = "Contacted"
    elif outcome == "Not Interested":
        lead.outreach_status = "Closed Lost"
        lead.next_eligible_call_at = None
        lead.requires_review = False
    elif outcome == "Interested":
        lead.outreach_status = "Qualified"
        lead.email = confirmed_email
        if stored_contact_name:
            lead.contact_name = stored_contact_name
        lead.next_eligible_call_at = None
        lead.requires_review = False
    elif outcome == "Requested Callback":
        lead.outreach_status = "Follow-Up Scheduled"
        lead.callback_pending = True
        lead.next_eligible_call_at = None
        if callback_at_utc is not None:
            lead.follow_up_date = callback_at_utc
        lead.next_action = lead.next_action or "Follow up"
    elif outcome == "Wrong Number":
        lead.phone_valid = False
        lead.phone_invalid_reason = "Wrong Number"
        lead.next_eligible_call_at = None

    if (
        calling_settings.max_unanswered_attempts is not None
        and lead.consecutive_unanswered_attempts >= calling_settings.max_unanswered_attempts
        and outcome in UNANSWERED_CALL_OUTCOMES
    ):
        lead.requires_review = True

    snapshot = evaluate_call_eligibility(lead, calling_settings, now=occurred_at_utc)
    lead.automatic_calling_eligible = snapshot.automatic_calling_eligible
    if outcome != "Wrong Number":
        lead.phone_valid = snapshot.phone_valid

    record = CallOutcomeRecord(
        outcome_id=outcome_id,
        outcome=outcome,
        occurred_at=occurred_at_utc,
        notes=notes,
        email=confirmed_email,
        contact_name=stored_contact_name,
        callback_at=callback_at_utc,
        cooldown_hours=applied_cooldown_hours,
        next_eligible_call_at=next_eligible,
    )
    lead.call_outcomes.append(record)
    lead.call_outcome_ids.append(outcome_id)
    return lead, record


def reactivate_lead_for_calling(lead: Business, now: datetime | None = None) -> Business:
    """Manually return a closed or review lead to prospecting without clearing history."""

    current_time = ensure_utc(now) or utc_now()
    lead.outreach_status = "Contacted" if lead_has_prior_call_attempt(lead) else "New"
    lead.requires_review = False
    lead.callback_pending = False
    lead.next_eligible_call_at = None
    if lead.archived:
        lead.archived = False
        lead.archived_at = None
    snapshot = evaluate_call_eligibility(lead, now=current_time)
    lead.automatic_calling_eligible = snapshot.automatic_calling_eligible
    return lead


def refresh_phone_validity(lead: Business, previous_phone: str | None = None) -> None:
    """Recompute phone validity after contact info changes."""

    phone_changed = phone_digits(previous_phone) != phone_digits(lead.phone)
    if lead.phone_invalid_reason == "Wrong Number" and not phone_changed:
        lead.phone_valid = False
        return
    lead.phone_valid = phone_looks_valid(lead.phone)
    if lead.phone_valid:
        lead.phone_invalid_reason = None
    elif not lead.phone_invalid_reason:
        lead.phone_invalid_reason = "Missing or invalid phone"


def default_call_state_for_insert(lead: Business) -> dict[str, Any]:
    """Default call fields written only when a lead document is first inserted."""

    phone_valid = phone_looks_valid(lead.phone)
    return {
        "email": lead.email,
        "contact_name": lead.contact_name,
        "last_call_attempt_at": None,
        "last_call_outcome": None,
        "last_call_outcome_at": None,
        "call_attempt_count": 0,
        "consecutive_unanswered_attempts": 0,
        "next_eligible_call_at": None,
        "phone_valid": phone_valid,
        "phone_invalid_reason": None if phone_valid else "Missing or invalid phone",
        "automatic_calling_eligible": phone_valid and not lead.archived,
        "requires_review": False,
        "callback_pending": False,
        "call_outcomes": [],
        "call_outcome_ids": [],
    }


def call_state_updates_from_lead(lead: Business) -> dict[str, Any]:
    """Serialize mutable call state for MongoDB writes."""

    return {
        "email": lead.email,
        "contact_name": lead.contact_name,
        "contacted": lead.contacted,
        "outreach_status": lead.outreach_status,
        "next_action": lead.next_action,
        "follow_up_date": lead.follow_up_date,
        "archived": lead.archived,
        "archived_at": lead.archived_at,
        "last_call_attempt_at": lead.last_call_attempt_at,
        "last_call_outcome": lead.last_call_outcome,
        "last_call_outcome_at": lead.last_call_outcome_at,
        "call_attempt_count": lead.call_attempt_count,
        "consecutive_unanswered_attempts": lead.consecutive_unanswered_attempts,
        "next_eligible_call_at": lead.next_eligible_call_at,
        "phone_valid": lead.phone_valid,
        "phone_invalid_reason": lead.phone_invalid_reason,
        "automatic_calling_eligible": lead.automatic_calling_eligible,
        "requires_review": lead.requires_review,
        "callback_pending": lead.callback_pending,
        "call_outcomes": [item.to_dict() for item in lead.call_outcomes],
        "call_outcome_ids": list(lead.call_outcome_ids),
        "phone": lead.phone,
        "updated_at": utc_now(),
    }


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default
