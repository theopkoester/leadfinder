"""Persistent call eligibility, cooldowns, and duplicate outcome handling."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import mongomock
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_call_eligibility_service, get_database, get_lead_service
from app.api.routes import call_queue, leads
from app.models.business import OUTREACH_ACTION_TYPES, Business
from app.models.call_eligibility import CALL_OUTCOMES, CallOutcomeError
from app.schemas.lead import LeadUpdateRequest
from app.repositories.calling_settings_repository import CallingSettingsRepository
from app.repositories.lead_repository import LeadRepository
from app.services.call_eligibility_service import CallEligibilityService
from app.services.lead_service import LeadService


T0 = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
TEST_DATABASE_NAME = "leadfinder_call_eligibility_test"


def _business(**overrides) -> Business:
    payload = {
        "name": "Lakeland Roofing",
        "phone": "(555) 010-1000",
        "address": "100 Main St",
        "city": "Lakeland",
        "state": "FL",
        "priority_score": "High",
        "outreach_status": "New",
    }
    payload.update(overrides)
    return Business(**payload)


class CallEligibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = mongomock.MongoClient()
        self.database = self.client[TEST_DATABASE_NAME]
        self.lead_repository = LeadRepository(self.database)
        self.settings_repository = CallingSettingsRepository(self.database)
        self.lead_service = LeadService(self.lead_repository)
        self.call_service = CallEligibilityService(
            lead_repository=self.lead_repository,
            settings_repository=self.settings_repository,
        )

    def _insert_lead(self, **overrides) -> Business:
        return self.lead_repository.upsert_business(_business(**overrides))

    def _queue_ids(self, category: str = "Ready to Call", as_of: datetime | None = None, **kwargs) -> list[str]:
        result = self.call_service.list_call_queue(
            category=category,
            page=1,
            page_size=50,
            as_of=as_of or T0,
            **kwargs,
        )
        return [item.lead.lead_id or "" for item in result.items]

    def test_existing_outreach_action_types_are_unchanged(self) -> None:
        self.assertEqual(
            OUTREACH_ACTION_TYPES,
            (
                "Called",
                "Emailed",
                "Voicemail",
                "Text",
                "Follow-Up Scheduled",
                "Meeting",
                "Other",
            ),
        )
        self.assertEqual(
            CALL_OUTCOMES,
            (
                "No Answer",
                "Left Voicemail",
                "Not Interested",
                "Interested",
                "Requested Callback",
                "Wrong Number",
            ),
        )
        lead = self._insert_lead()
        updated = self.lead_service.add_outreach_action(
            lead.lead_id or "",
            action_type="Voicemail",
            notes="legacy voicemail",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.outreach_history[-1].action_type, "Voicemail")
        self.assertEqual(updated.call_attempt_count, 0)
        self.assertIsNone(updated.last_call_outcome)

    def test_unanswered_lead_leaves_queue_immediately(self) -> None:
        lead = self._insert_lead()
        self.assertIn(lead.lead_id, self._queue_ids(as_of=T0))

        updated = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.outreach_status, "New")
        self.assertEqual(updated.priority_score, "High")
        self.assertEqual(updated.call_attempt_count, 1)
        self.assertEqual(updated.consecutive_unanswered_attempts, 1)
        self.assertEqual(updated.last_call_outcome, "No Answer")
        self.assertEqual(updated.next_eligible_call_at, T0 + timedelta(hours=24))
        self.assertFalse(updated.automatic_calling_eligible)
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=T0))
        self.assertIn(lead.lead_id, self._queue_ids(category="Cooling Down", as_of=T0))

    def test_unanswered_lead_stays_unavailable_before_24_hours(self) -> None:
        lead = self._insert_lead()
        self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        before_cooldown = T0 + timedelta(hours=23, minutes=59)
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=before_cooldown))
        cooling = self.call_service.list_call_queue(
            category="Cooling Down",
            as_of=before_cooldown,
        )
        self.assertEqual(len(cooling.items), 1)
        self.assertEqual(cooling.items[0].lead.next_eligible_call_at, T0 + timedelta(hours=24))

    def test_unanswered_lead_returns_after_cooldown(self) -> None:
        lead = self._insert_lead()
        self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        after_cooldown = T0 + timedelta(hours=24)
        self.assertIn(lead.lead_id, self._queue_ids(as_of=after_cooldown))
        self.assertIn(
            lead.lead_id,
            self._queue_ids(category="Eligible for Retry", as_of=after_cooldown),
        )
        self.assertNotIn(
            lead.lead_id,
            self._queue_ids(category="Cooling Down", as_of=after_cooldown),
        )

    def test_voicemail_cooldown_defaults_to_72_hours(self) -> None:
        lead = self._insert_lead()
        updated = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="Left Voicemail",
            occurred_at=T0,
            outcome_id="vm-1",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.next_eligible_call_at, T0 + timedelta(hours=72))
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=T0 + timedelta(hours=71)))
        self.assertIn(lead.lead_id, self._queue_ids(as_of=T0 + timedelta(hours=72)))

        self.call_service.update_settings({"voicemail_cooldown_hours": 48})
        other = self._insert_lead(name="Other Roofing", phone="(555) 010-2000")
        configured = self.call_service.record_call_outcome(
            other.lead_id or "",
            outcome="Left Voicemail",
            occurred_at=T0,
            outcome_id="vm-2",
        )
        self.assertIsNotNone(configured)
        assert configured is not None
        self.assertEqual(configured.next_eligible_call_at, T0 + timedelta(hours=48))

    def test_closed_leads_stay_out_of_queue(self) -> None:
        lead = self._insert_lead()
        updated = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="Not Interested",
            occurred_at=T0,
            outcome_id="close-1",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.outreach_status, "Closed Lost")
        later = T0 + timedelta(days=30)
        for category in (
            "Ready to Call",
            "Never Contacted",
            "Eligible for Retry",
            "Cooling Down",
            "Scheduled Callbacks",
            "Requires Review",
        ):
            self.assertNotIn(lead.lead_id, self._queue_ids(category=category, as_of=later))

        reactivated = self.call_service.reactivate_lead(lead.lead_id or "")
        self.assertIsNotNone(reactivated)
        assert reactivated is not None
        self.assertEqual(reactivated.outreach_status, "Contacted")
        self.assertEqual(reactivated.call_attempt_count, 1)
        self.assertIn(lead.lead_id, self._queue_ids(as_of=later))

    def test_rediscovery_does_not_reset_cooldown(self) -> None:
        lead = self._insert_lead()
        self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        rediscovered = _business(
            website_url="https://example.com",
            priority_score="Low",
            outreach_status="New",
        )
        saved = self.lead_repository.upsert_business(rediscovered)
        self.assertEqual(saved.lead_id, lead.lead_id)
        self.assertEqual(saved.call_attempt_count, 1)
        self.assertEqual(saved.last_call_outcome, "No Answer")
        self.assertEqual(saved.next_eligible_call_at, T0 + timedelta(hours=24))
        self.assertEqual(saved.outreach_status, "New")
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=T0 + timedelta(hours=2)))

    def test_restart_does_not_reset_eligibility(self) -> None:
        lead = self._insert_lead()
        self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )

        restarted_repository = LeadRepository(self.database)
        restarted_settings = CallingSettingsRepository(self.database)
        restarted_service = CallEligibilityService(
            lead_repository=restarted_repository,
            settings_repository=restarted_settings,
        )
        loaded = restarted_repository.find_by_id(lead.lead_id or "")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.next_eligible_call_at, T0 + timedelta(hours=24))
        self.assertEqual(loaded.call_attempt_count, 1)

        before = restarted_service.list_call_queue(
            category="Ready to Call",
            as_of=T0 + timedelta(hours=3),
        )
        after = restarted_service.list_call_queue(
            category="Ready to Call",
            as_of=T0 + timedelta(hours=24),
        )
        self.assertEqual(before.total, 0)
        self.assertEqual(after.total, 1)
        self.assertEqual(after.items[0].lead.lead_id, lead.lead_id)

    def test_duplicate_outcomes_do_not_duplicate_attempts(self) -> None:
        lead = self._insert_lead()
        first = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        second = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0 + timedelta(minutes=1),
            outcome_id="attempt-1",
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        assert first is not None and second is not None
        self.assertEqual(first.call_attempt_count, 1)
        self.assertEqual(second.call_attempt_count, 1)
        self.assertEqual(len(second.call_outcomes), 1)
        self.assertEqual(second.last_call_attempt_at, T0)
        self.assertEqual(second.next_eligible_call_at, T0 + timedelta(hours=24))

    def test_interested_requires_confirmed_email_and_leaves_cold_queue(self) -> None:
        lead = self._insert_lead()
        with self.assertRaises(CallOutcomeError):
            self.call_service.record_call_outcome(
                lead.lead_id or "",
                outcome="Interested",
                occurred_at=T0,
                outcome_id="int-1",
            )
        updated = self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="Interested",
            occurred_at=T0,
            outcome_id="int-1",
            email="owner@lakelandroofing.example",
            contact_name="Alex Owner",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.outreach_status, "Qualified")
        self.assertEqual(updated.email, "owner@lakelandroofing.example")
        self.assertEqual(updated.contact_name, "Alex Owner")
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=T0))

    def test_callback_wrong_number_and_review_categories(self) -> None:
        callback_lead = self._insert_lead(name="Callback Co", phone="(555) 010-3000")
        self.call_service.record_call_outcome(
            callback_lead.lead_id or "",
            outcome="Requested Callback",
            occurred_at=T0,
            outcome_id="cb-1",
            callback_at=T0 + timedelta(days=2),
        )
        self.assertNotIn(callback_lead.lead_id, self._queue_ids(as_of=T0))
        self.assertIn(
            callback_lead.lead_id,
            self._queue_ids(category="Scheduled Callbacks", as_of=T0),
        )

        wrong = self._insert_lead(name="Wrong Phone Co", phone="(555) 010-4000")
        flagged = self.call_service.record_call_outcome(
            wrong.lead_id or "",
            outcome="Wrong Number",
            occurred_at=T0,
            outcome_id="wn-1",
        )
        self.assertIsNotNone(flagged)
        assert flagged is not None
        self.assertFalse(flagged.phone_valid)
        self.assertNotIn(wrong.lead_id, self._queue_ids(as_of=T0 + timedelta(days=10)))
        corrected = self.lead_service.update_lead(
            wrong.lead_id or "",
            LeadUpdateRequest(phone="(555) 010-4999"),
        )
        self.assertIsNotNone(corrected)
        assert corrected is not None
        self.assertTrue(corrected.phone_valid)
        self.assertIn(wrong.lead_id, self._queue_ids(as_of=T0 + timedelta(days=10)))

        self.call_service.update_settings({"max_unanswered_attempts": 2})
        review = self._insert_lead(name="Review Co", phone="(555) 010-5000")
        self.call_service.record_call_outcome(
            review.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="rv-1",
        )
        second = self.call_service.record_call_outcome(
            review.lead_id or "",
            outcome="No Answer",
            occurred_at=T0 + timedelta(hours=24),
            outcome_id="rv-2",
        )
        self.assertIsNotNone(second)
        assert second is not None
        self.assertTrue(second.requires_review)
        self.assertFalse(second.archived)
        self.assertIn(
            review.lead_id,
            self._queue_ids(category="Requires Review", as_of=T0 + timedelta(hours=48)),
        )
        self.assertNotIn(
            review.lead_id,
            self._queue_ids(as_of=T0 + timedelta(hours=48)),
        )

    def test_manual_early_override_is_explicit(self) -> None:
        lead = self._insert_lead()
        self.call_service.record_call_outcome(
            lead.lead_id or "",
            outcome="No Answer",
            occurred_at=T0,
            outcome_id="attempt-1",
        )
        self.assertNotIn(lead.lead_id, self._queue_ids(as_of=T0 + timedelta(hours=1)))
        self.assertIn(
            lead.lead_id,
            self._queue_ids(as_of=T0 + timedelta(hours=1), override_early=True),
        )


class CallEligibilityApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mongo = mongomock.MongoClient()
        self.database = self.mongo[TEST_DATABASE_NAME]
        self.lead_repository = LeadRepository(self.database)
        self.settings_repository = CallingSettingsRepository(self.database)
        self.lead = self.lead_repository.upsert_business(_business())

        app = FastAPI()
        app.include_router(leads.router, prefix="/api/v1")
        app.include_router(call_queue.router, prefix="/api/v1")

        def override_database():
            return self.database

        def override_lead_service():
            return LeadService(LeadRepository(self.database))

        def override_call_service():
            return CallEligibilityService(
                lead_repository=LeadRepository(self.database),
                settings_repository=CallingSettingsRepository(self.database),
            )

        app.dependency_overrides[get_database] = override_database
        app.dependency_overrides[get_lead_service] = override_lead_service
        app.dependency_overrides[get_call_eligibility_service] = override_call_service
        self.api = TestClient(app)

    def test_api_records_outcome_and_hides_lead_from_default_queue(self) -> None:
        lead_id = self.lead.lead_id
        occurred_at = datetime.now(timezone.utc)
        response = self.api.post(
            f"/api/v1/leads/{lead_id}/call-outcomes",
            json={
                "outcome": "No Answer",
                "outcome_id": "api-1",
                "occurred_at": occurred_at.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["last_call_outcome"], "No Answer")
        self.assertEqual(payload["call_attempt_count"], 1)
        self.assertEqual(payload["outreach_status"], "New")
        self.assertFalse(payload["automatic_calling_eligible"])
        self.assertTrue(payload["next_eligible_call_at"].endswith("Z"))

        duplicate = self.api.post(
            f"/api/v1/leads/{lead_id}/call-outcomes",
            json={"outcome": "No Answer", "outcome_id": "api-1"},
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json()["call_attempt_count"], 1)

        queue = self.api.get("/api/v1/call-queue")
        self.assertEqual(queue.status_code, 200)
        self.assertEqual(queue.json()["category"], "Ready to Call")
        self.assertFalse(queue.json()["override_early"])
        self.assertEqual(queue.json()["total"], 0)

        cooling = self.api.get("/api/v1/call-queue", params={"category": "Cooling Down"})
        self.assertEqual(cooling.status_code, 200)
        self.assertEqual(cooling.json()["total"], 1)
        self.assertIsNotNone(cooling.json()["items"][0]["next_eligible_call_at"])

        settings = self.api.get("/api/v1/call-settings")
        self.assertEqual(settings.status_code, 200)
        self.assertEqual(settings.json()["no_answer_cooldown_hours"], 24)
        self.assertEqual(settings.json()["voicemail_cooldown_hours"], 72)

        lead = self.api.get(f"/api/v1/leads/{lead_id}")
        self.assertEqual(lead.status_code, 200)
        self.assertIn("automatic_calling_eligible", lead.json())
        self.assertEqual(lead.json()["call_outcomes"][0]["outcome_id"], "api-1")


if __name__ == "__main__":
    unittest.main()
