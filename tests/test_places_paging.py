"""Paging coverage for Google Places Text Search using a local fake session."""

from __future__ import annotations

import unittest
from typing import Any

from app.scraper.business_scraper import BusinessScraper, PlacesMonthlyQuotaExceeded


def _place(index: int) -> dict[str, Any]:
    return {
        "id": f"place-{index}",
        "displayName": {"text": f"Business {index}"},
        "formattedAddress": f"{index} Main St, Lakeland, FL",
        "nationalPhoneNumber": f"(555) 010-{index:04d}",
        "websiteUri": None,
        "googleMapsUri": f"https://maps.google.com/?cid=place-{index}",
        "businessStatus": "OPERATIONAL",
    }


def _page(start: int, count: int, next_token: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "places": [_place(index) for index in range(start, start + count)],
    }
    if next_token is not None:
        payload["nextPageToken"] = next_token
    return payload


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return self._payload


class FakePlacesSession:
    """In-memory Places Text Search session that never calls Google."""

    def __init__(self, pages: list[dict[str, Any] | Exception]) -> None:
        self.pages = list(pages)
        self.requests: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> FakeResponse:
        body = dict(json or {})
        self.requests.append(
            {
                "url": url,
                "json": body,
                "headers": headers or {},
                "timeout": timeout,
            }
        )
        if not self.pages:
            raise AssertionError("Fake Places session received an extra request")

        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        if isinstance(page, FakeResponse):
            return page
        return FakeResponse(page)


class FakeUsageGate:
    monthly_limit = 900

    def __init__(self, remaining: int = 900, monthly_limit: int = 900) -> None:
        self.monthly_limit = monthly_limit
        self.request_count = monthly_limit - remaining
        self.release_count = 0

    def try_reserve_page(self) -> bool:
        if self.request_count >= self.monthly_limit:
            return False
        self.request_count += 1
        return True

    def release_page(self) -> None:
        if self.request_count > 0:
            self.request_count -= 1
        self.release_count += 1

    def current_month_key(self) -> str:
        return "2026-12"


def _scraper(
    session: FakePlacesSession,
    usage_gate: FakeUsageGate | None = None,
) -> BusinessScraper:
    return BusinessScraper(
        api_key="test-key",
        session=session,  # type: ignore[arg-type]
        usage_gate=usage_gate,
    )


class PlacesPagingTests(unittest.TestCase):
    def test_three_pages_return_47_businesses_with_three_requests(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20, "token-2"),
                _page(21, 20, "token-3"),
                _page(41, 7),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL", limit=47)

        self.assertEqual(len(businesses), 47)
        self.assertEqual(len(session.requests), 3)
        self.assertTrue(all(request["json"]["pageSize"] == 20 for request in session.requests))
        self.assertEqual(businesses[0].source_id, "place-1")
        self.assertEqual(businesses[0].name, "Business 1")
        self.assertEqual(businesses[0].source, "google_places")
        self.assertEqual(businesses[-1].source_id, "place-47")

    def test_full_page_with_token_requests_next_page(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20, "token-2"),
                _page(21, 3),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL", limit=60)

        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[1]["json"]["pageToken"], "token-2")
        self.assertEqual(len(businesses), 23)

    def test_short_page_with_token_requests_next_page(self) -> None:
        for first_page_count in (16, 12, 19):
            with self.subTest(first_page_count=first_page_count):
                session = FakePlacesSession(
                    [
                        _page(1, first_page_count, "token-2"),
                        _page(first_page_count + 1, 5),
                    ]
                )
                scraper = _scraper(session)

                businesses = scraper.search("roofing", "Lakeland", "FL", limit=60)

                self.assertEqual(len(session.requests), 2)
                self.assertEqual(session.requests[0]["json"]["pageSize"], 20)
                self.assertEqual(session.requests[1]["json"]["pageToken"], "token-2")
                self.assertEqual(len(businesses), first_page_count + 5)
                self.assertEqual(businesses[-1].source_id, f"place-{first_page_count + 5}")

    def test_search_continues_past_sixty(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20, "token-2"),
                _page(21, 20, "token-3"),
                _page(41, 20, "token-4"),
                _page(61, 20, "token-5"),
                _page(81, 5),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL", limit=60)

        self.assertEqual(len(businesses), 85)
        self.assertEqual(len(session.requests), 5)
        self.assertTrue(all(request["json"]["pageSize"] == 20 for request in session.requests))

    def test_empty_page_stops_further_requests(self) -> None:
        session = FakePlacesSession(
            [
                {"places": [], "nextPageToken": "token-2"},
                _page(1, 20),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL")

        self.assertEqual(businesses, [])
        self.assertEqual(len(session.requests), 1)

    def test_missing_token_stops_further_requests(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20),
                _page(21, 20),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL")

        self.assertEqual(len(businesses), 20)
        self.assertEqual(len(session.requests), 1)

    def test_page_with_no_new_unique_businesses_stops_further_requests(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 16, "token-2"),
                _page(1, 16, "token-3"),
                _page(17, 20, "token-4"),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL")

        self.assertEqual(len(businesses), 16)
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[1]["json"]["pageToken"], "token-2")

    def test_repeated_token_stops_further_requests(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20, "token-same"),
                _page(21, 20, "token-same"),
                _page(41, 20, "token-next"),
            ]
        )
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL")

        self.assertEqual(len(businesses), 40)
        self.assertEqual(len(session.requests), 2)

    def test_monthly_cap_stops_further_requests(self) -> None:
        session = FakePlacesSession(
            [
                _page(1, 20, "token-2"),
                _page(21, 20, "token-3"),
                _page(41, 20, "token-4"),
            ]
        )
        gate = FakeUsageGate(remaining=2, monthly_limit=2)
        scraper = _scraper(session, usage_gate=gate)

        businesses = scraper.search("roofing", "Lakeland", "FL", limit=60)

        self.assertEqual(len(businesses), 40)
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(gate.request_count, 2)
        self.assertIsNotNone(scraper.quota_notice)

        empty_gate = FakeUsageGate(remaining=0, monthly_limit=2)
        blocked = _scraper(FakePlacesSession([_page(1, 20)]), usage_gate=empty_gate)
        with self.assertRaises(PlacesMonthlyQuotaExceeded):
            blocked.search("roofing", "Lakeland", "FL")

    def test_ten_page_safety_stop(self) -> None:
        pages = [_page(1 + (index * 20), 20, f"token-{index + 2}") for index in range(12)]
        session = FakePlacesSession(pages)
        scraper = _scraper(session)

        businesses = scraper.search("roofing", "Lakeland", "FL", limit=60)

        self.assertEqual(len(session.requests), 10)
        self.assertEqual(len(businesses), 200)

    def test_failed_request_releases_usage_claim(self) -> None:
        session = FakePlacesSession(
            [
                FakeResponse(
                    {"error": {"status": "INTERNAL", "message": "boom"}},
                    status_code=500,
                )
            ]
        )
        gate = FakeUsageGate(remaining=5, monthly_limit=5)
        scraper = _scraper(session, usage_gate=gate)

        with self.assertRaises(RuntimeError):
            scraper.search("roofing", "Lakeland", "FL")

        self.assertEqual(gate.request_count, 0)
        self.assertEqual(gate.release_count, 1)
        self.assertEqual(len(session.requests), 1)

    def test_sample_data_is_unchanged(self) -> None:
        scraper = BusinessScraper(api_key=None)
        businesses = scraper.sample_businesses("roofing", "Lakeland", "FL")
        self.assertEqual(len(businesses), 3)
        self.assertEqual(
            [business.source_id for business in businesses],
            ["sample-no-website", "sample-facebook", "sample-website"],
        )


if __name__ == "__main__":
    unittest.main()
