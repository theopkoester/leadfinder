"""Website checker coverage for bot blocks, host twins, and real 404s."""

from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

import requests

from app.models.business import Business
from app.scraper.website_checker import BROWSER_USER_AGENT, WebsiteChecker
from app.services.lead_scoring import LeadScorer


HOMEPAGE_HTML = """<!doctype html>
<html>
  <head>
    <title>Acme Roofing</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
  </head>
  <body>
    <h1>Acme Roofing</h1>
    <form action="/contact"><input type="email" name="email"><textarea name="message"></textarea></form>
  </body>
</html>
"""

CHALLENGE_HTML = """<!doctype html>
<html>
  <head><title>Just a moment...</title></head>
  <body>
    <div id="challenge-platform">Checking your browser before accessing the site.</div>
    <script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>
  </body>
</html>
"""

NOT_FOUND_HTML = """<!doctype html>
<html>
  <head><title>404 Not Found</title></head>
  <body><h1>Not Found</h1></body>
</html>
"""


class FakeResponse:
    def __init__(
        self,
        url: str,
        status_code: int,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self.status_code = status_code
        self.text = text
        self.headers = headers or {"content-type": "text/html; charset=utf-8"}


class FakeSession:
    """Map requested URLs to responses or raised request errors."""

    def __init__(self, routes: dict[str, FakeResponse | Exception]) -> None:
        self.routes = routes
        self.requested: list[str] = []
        self.headers_seen: list[dict[str, str]] = []

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
        allow_redirects: bool = True,
    ) -> FakeResponse:
        self.requested.append(url)
        self.headers_seen.append(headers or {})
        if url not in self.routes:
            raise requests.exceptions.ConnectionError(
                f"Failed to resolve '{urlparse(url).hostname}' "
                "(nodename nor servname provided, or not known)"
            )
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        return result


def _dns_error(host: str) -> requests.exceptions.ConnectionError:
    return requests.exceptions.ConnectionError(
        f"HTTPSConnectionPool(host='{host}', port=443): Max retries exceeded "
        f"(Caused by NameResolutionError(\"Failed to resolve '{host}' "
        "([Errno 8] nodename nor servname provided, or not known)\"))"
    )


class NotFoundHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = NOT_FOUND_HTML.encode("utf-8")
        self.send_response(404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return


class WebsiteCheckerTests(unittest.TestCase):
    def test_default_user_agent_is_browser_like(self) -> None:
        checker = WebsiteChecker(session=FakeSession({}))
        user_agent = checker.headers["User-Agent"]
        self.assertEqual(user_agent, BROWSER_USER_AGENT)
        self.assertIn("Mozilla/5.0", user_agent)
        self.assertIn("Chrome/", user_agent)
        self.assertNotIn("LeadFinder/1.0", user_agent)

    def test_http_403_challenge_is_unverified_not_broken(self) -> None:
        session = FakeSession(
            {
                "https://blocked.example/": FakeResponse(
                    "https://blocked.example/",
                    403,
                    CHALLENGE_HTML,
                    {
                        "content-type": "text/html; charset=utf-8",
                        "server": "cloudflare",
                        "cf-mitigated": "challenge",
                    },
                ),
                "http://blocked.example/": FakeResponse(
                    "http://blocked.example/",
                    403,
                    CHALLENGE_HTML,
                    {"content-type": "text/html; charset=utf-8", "server": "cloudflare"},
                ),
            }
        )
        checker = WebsiteChecker(session=session)
        analysis = checker.check("https://blocked.example/")

        self.assertFalse(analysis.is_broken)
        self.assertEqual(analysis.website_type, "unverified")
        self.assertEqual(analysis.status_code, 403)
        self.assertTrue(analysis.has_website)
        self.assertIsNone(analysis.load_error)

        business = LeadScorer().score(
            Business(name="Blocked Co", website_url="https://blocked.example/", website_analysis=analysis)
        )
        self.assertNotEqual(business.website_quality_score, 35)
        self.assertFalse(any("appears broken" in note for note in business.notes))

    def test_siteground_captcha_202_is_unverified_not_broken(self) -> None:
        captcha_html = (
            '<html><head><link rel="icon" href="data:;">'
            '<meta http-equiv="refresh" content="0;/.well-known/sgcaptcha/?r=%2F">'
            "</meta></head></html>"
        )
        session = FakeSession(
            {
                "https://captcha.example/": FakeResponse(
                    "https://captcha.example/",
                    202,
                    captcha_html,
                    {"content-type": "text/html", "server": "nginx"},
                ),
                "http://captcha.example/": FakeResponse(
                    "http://captcha.example/",
                    202,
                    captcha_html,
                    {"content-type": "text/html", "server": "nginx"},
                ),
            }
        )
        analysis = WebsiteChecker(session=session).check("https://captcha.example/")
        self.assertFalse(analysis.is_broken)
        self.assertEqual(analysis.website_type, "unverified")
        self.assertEqual(analysis.status_code, 202)

    def test_cloudflare_challenge_page_with_200_is_unverified(self) -> None:
        session = FakeSession(
            {
                "https://challenge.example/": FakeResponse(
                    "https://challenge.example/",
                    200,
                    CHALLENGE_HTML,
                ),
                "http://challenge.example/": FakeResponse(
                    "http://challenge.example/",
                    200,
                    CHALLENGE_HTML,
                ),
            }
        )
        analysis = WebsiteChecker(session=session).check("https://challenge.example/")
        self.assertFalse(analysis.is_broken)
        self.assertEqual(analysis.website_type, "unverified")

    def test_www_dns_failure_retries_apex_host(self) -> None:
        session = FakeSession(
            {
                "https://www.a1example.com/": _dns_error("www.a1example.com"),
                "http://www.a1example.com/": _dns_error("www.a1example.com"),
                "https://a1example.com/": FakeResponse(
                    "https://a1example.com/",
                    200,
                    HOMEPAGE_HTML,
                ),
                "http://a1example.com/": FakeResponse(
                    "http://a1example.com/",
                    200,
                    HOMEPAGE_HTML,
                ),
            }
        )
        analysis = WebsiteChecker(session=session).check("http://www.a1example.com/")

        self.assertFalse(analysis.is_broken)
        self.assertEqual(analysis.website_type, "business-website")
        self.assertEqual(analysis.final_url, "https://a1example.com/")
        self.assertEqual(analysis.page_title, "Acme Roofing")
        self.assertTrue(any("www/apex twin" in note for note in analysis.notes))
        self.assertIn("https://a1example.com/", session.requested)

    def test_apex_dns_failure_retries_www_host(self) -> None:
        session = FakeSession(
            {
                "https://apexonly.example/": _dns_error("apexonly.example"),
                "http://apexonly.example/": _dns_error("apexonly.example"),
                "https://www.apexonly.example/": FakeResponse(
                    "https://www.apexonly.example/",
                    200,
                    HOMEPAGE_HTML,
                ),
            }
        )
        analysis = WebsiteChecker(session=session).check("https://apexonly.example/")
        self.assertFalse(analysis.is_broken)
        self.assertEqual(analysis.final_url, "https://www.apexonly.example/")

    def test_dns_failure_on_both_hosts_stays_broken(self) -> None:
        session = FakeSession(
            {
                "https://gone.example/": _dns_error("gone.example"),
                "http://gone.example/": _dns_error("gone.example"),
                "https://www.gone.example/": _dns_error("www.gone.example"),
                "http://www.gone.example/": _dns_error("www.gone.example"),
            }
        )
        analysis = WebsiteChecker(session=session).check("https://gone.example/")
        self.assertTrue(analysis.is_broken)
        self.assertEqual(analysis.website_type, "broken")

    def test_real_http_404_stays_broken(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), NotFoundHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            analysis = WebsiteChecker(timeout=3).check(f"http://127.0.0.1:{port}/missing")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(analysis.is_broken)
        self.assertEqual(analysis.website_type, "broken")
        self.assertEqual(analysis.status_code, 404)
        self.assertEqual(analysis.load_error, "HTTP 404")

    def test_http_500_stays_broken(self) -> None:
        session = FakeSession(
            {
                "https://down.example/": FakeResponse(
                    "https://down.example/",
                    500,
                    "<html><title>Error</title><body>critical error</body></html>",
                ),
                "http://down.example/": FakeResponse(
                    "http://down.example/",
                    500,
                    "<html><title>Error</title><body>critical error</body></html>",
                ),
            }
        )
        analysis = WebsiteChecker(session=session).check("https://down.example/")
        self.assertTrue(analysis.is_broken)
        self.assertEqual(analysis.status_code, 500)


if __name__ == "__main__":
    unittest.main()
