"""Service for call outcomes, queue eligibility, and calling settings."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from ..models.business import Business, utc_now
from ..models.call_eligibility import (
    CallOutcomeError,
    CallingSettings,
    ensure_utc,
    evaluate_call_eligibility,
    resolve_queue_category,
)
from ..repositories.calling_settings_repository import CallingSettingsRepository
from ..repositories.lead_repository import LeadRepository


@dataclass(slots=True)
class CallQueueItem:
    lead: Business
    category: str
    categories: list[str]


@dataclass(slots=True)
class PaginatedCallQueue:
    items: list[CallQueueItem]
    total: int
    page: int
    page_size: int
    category: str
    override_early: bool


class CallEligibilityService:
    """Apply call outcomes and compute persistent queue eligibility."""

    def __init__(
        self,
        lead_repository: LeadRepository,
        settings_repository: CallingSettingsRepository,
    ) -> None:
        self.lead_repository = lead_repository
        self.settings_repository = settings_repository

    def get_settings(self) -> CallingSettings:
        return self.settings_repository.get_settings()

    def update_settings(self, updates: dict) -> CallingSettings:
        if "no_answer_cooldown_hours" in updates and updates["no_answer_cooldown_hours"] is not None:
            if int(updates["no_answer_cooldown_hours"]) < 1:
                raise CallOutcomeError("no_answer_cooldown_hours must be at least 1")
        if "voicemail_cooldown_hours" in updates and updates["voicemail_cooldown_hours"] is not None:
            if int(updates["voicemail_cooldown_hours"]) < 1:
                raise CallOutcomeError("voicemail_cooldown_hours must be at least 1")
        if "max_unanswered_attempts" in updates and updates["max_unanswered_attempts"] is not None:
            if int(updates["max_unanswered_attempts"]) < 1:
                raise CallOutcomeError("max_unanswered_attempts must be at least 1")
        return self.settings_repository.save_settings(updates)

    def record_call_outcome(
        self,
        lead_id: str,
        *,
        outcome: str,
        notes: str = "",
        occurred_at: datetime | None = None,
        outcome_id: str | None = None,
        email: str | None = None,
        contact_name: str | None = None,
        callback_at: datetime | None = None,
        cooldown_hours: int | None = None,
    ) -> Business | None:
        lead = self.lead_repository.find_by_id(lead_id)
        if lead is None:
            return None

        resolved_id = (outcome_id or "").strip() or str(uuid.uuid4())
        if resolved_id in lead.call_outcome_ids:
            return lead

        return self.lead_repository.apply_call_outcome(
            lead_id,
            outcome=outcome,
            outcome_id=resolved_id,
            occurred_at=ensure_utc(occurred_at) or utc_now(),
            notes=notes,
            email=email,
            contact_name=contact_name,
            callback_at=callback_at,
            cooldown_hours=cooldown_hours,
            settings=self.get_settings(),
        )

    def reactivate_lead(self, lead_id: str) -> Business | None:
        return self.lead_repository.reactivate_lead(lead_id)

    def list_call_queue(
        self,
        *,
        category: str | None = None,
        page: int = 1,
        page_size: int = 25,
        override_early: bool = False,
        as_of: datetime | None = None,
    ) -> PaginatedCallQueue:
        resolved_category = resolve_queue_category(category)
        if override_early and resolved_category != "Ready to Call":
            # Early override only expands the immediately available calling queue.
            override_early = False

        settings = self.get_settings()
        current_time = ensure_utc(as_of) or utc_now()
        matched: list[CallQueueItem] = []
        for lead in self.lead_repository.find_call_queue_candidates():
            snapshot = evaluate_call_eligibility(
                lead,
                settings,
                now=current_time,
                override_early=override_early,
            )
            self.lead_repository.persist_computed_eligibility(lead, settings)
            lead.automatic_calling_eligible = snapshot.automatic_calling_eligible
            lead.requires_review = snapshot.requires_review
            lead.phone_valid = snapshot.phone_valid if lead.phone_valid is not False else False
            if resolved_category in snapshot.queue_categories:
                matched.append(
                    CallQueueItem(
                        lead=lead,
                        category=resolved_category,
                        categories=snapshot.queue_categories,
                    )
                )

        matched.sort(
            key=lambda item: (
                item.lead.priority_score != "High",
                item.lead.priority_score != "Medium",
                item.lead.name.lower(),
            )
        )
        total = len(matched)
        start = (max(page, 1) - 1) * page_size
        end = start + page_size
        return PaginatedCallQueue(
            items=matched[start:end],
            total=total,
            page=page,
            page_size=page_size,
            category=resolved_category,
            override_early=override_early,
        )
