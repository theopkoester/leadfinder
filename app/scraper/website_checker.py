"""Website quality checks used to qualify cold-call leads."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from ..models.business import WebsiteAnalysis


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "attention required",
    "cf-browser-verification",
    "challenge-platform",
    "cdn-cgi/challenge",
    "cf-challenge",
    "cf-mitigated",
    "enable javascript and cookies to continue",
    "sorry, you have been blocked",
    "please complete the security check",
    "bot detection",
    "sgcaptcha",
    "/.well-known/sgcaptcha",
    "/.well-known/captcha",
)

DNS_ERROR_MARKERS = (
    "failed to resolve",
    "name or service not known",
    "nodename nor servname",
    "getaddrinfo failed",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "name resolution",
    "nodename nor servname provided",
)


class WebsiteChecker:
    """Run lightweight website checks that are safe for an MVP crawler."""

    SOCIAL_DOMAINS = (
        "facebook.com",
        "fb.com",
        "instagram.com",
        "linktr.ee",
        "yelp.com",
    )
    FACEBOOK_DOMAINS = ("facebook.com", "fb.com")
    CONTACT_KEYWORDS = ("contact", "quote", "estimate", "message", "email", "request")

    def __init__(
        self,
        session: requests.Session | None = None,
        timeout: int = 12,
        user_agent: str | None = None,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self.headers = {
            **BROWSER_HEADERS,
            "User-Agent": user_agent or BROWSER_USER_AGENT,
        }

    def check(self, website_url: str | None) -> WebsiteAnalysis:
        """Inspect a website URL and return structured quality signals."""

        if not website_url or not website_url.strip():
            return WebsiteAnalysis(
                url=website_url,
                has_website=False,
                website_type="missing",
                notes=["No website listed on Google profile"],
            )

        normalized_url = self._normalize_url(website_url)
        parsed = urlparse(normalized_url)

        if self._is_facebook_url(parsed.netloc):
            return WebsiteAnalysis(
                url=website_url,
                has_website=True,
                website_type="facebook-only",
                is_facebook_only=True,
                has_ssl=parsed.scheme == "https",
                final_url=normalized_url,
                notes=["Google profile points to Facebook instead of a standalone website"],
            )

        if self._is_social_url(parsed.netloc):
            return WebsiteAnalysis(
                url=website_url,
                has_website=True,
                website_type="social-only",
                has_ssl=parsed.scheme == "https",
                final_url=normalized_url,
                notes=["Google profile points to a social/profile page instead of a website"],
            )

        analysis = WebsiteAnalysis(url=website_url, has_website=True)
        response, errors, outcome = self._fetch_first_working_url(normalized_url)
        analysis.notes.extend(errors)

        if outcome == "unverified" and response is not None:
            analysis.status_code = response.status_code
            analysis.final_url = response.url
            analysis.has_ssl = urlparse(response.url).scheme == "https"
            analysis.website_type = "unverified"
            analysis.is_broken = False
            analysis.notes.append(
                "Website check unverified: bot protection or challenge page blocked an automated fetch"
            )
            return analysis

        if response is None or outcome == "broken":
            analysis.website_type = "broken"
            analysis.is_broken = True
            if response is not None:
                analysis.status_code = response.status_code
                analysis.final_url = response.url
                analysis.has_ssl = urlparse(response.url).scheme == "https"
                analysis.load_error = f"HTTP {response.status_code}"
                analysis.notes.append(f"Website returned HTTP {response.status_code}")
            else:
                analysis.load_error = errors[-1] if errors else "Website did not respond"
            analysis.notes.append("Website appears broken or unreachable")
            return analysis

        analysis.status_code = response.status_code
        analysis.final_url = response.url
        analysis.has_ssl = urlparse(response.url).scheme == "https"

        if not analysis.has_ssl:
            analysis.website_type = "missing-ssl"
            analysis.notes.append("Website does not appear to support HTTPS")
        else:
            analysis.website_type = "business-website"

        self._analyze_html(response=response, analysis=analysis)
        return analysis

    def _fetch_first_working_url(
        self, normalized_url: str
    ) -> tuple[requests.Response | None, list[str], str]:
        """Try listed host candidates, then the www/apex twin after DNS failure."""

        errors: list[str] = []
        listed_result = self._fetch_candidates(
            self._candidate_urls(normalized_url),
            errors,
            track_dns=True,
        )
        if listed_result[2] == "ok":
            return listed_result[0], errors, "ok"

        response, _, outcome, listed_dns_failed, ssl_failed = listed_result

        if listed_dns_failed:
            twin_url = self._www_apex_twin_url(normalized_url)
            if twin_url:
                errors.append(
                    f"Listed host failed DNS; retrying www/apex twin {twin_url}"
                )
                twin_result = self._fetch_candidates(
                    self._candidate_urls(twin_url),
                    errors,
                    track_dns=True,
                )
                if twin_result[2] == "ok":
                    return twin_result[0], errors, "ok"
                twin_response, _, twin_outcome, _, twin_ssl_failed = twin_result
                if twin_outcome == "unverified":
                    return twin_response, errors, "unverified"
                if twin_response is not None:
                    return twin_response, errors, "broken"
                if twin_ssl_failed:
                    return None, errors, "broken"
                response = twin_response or response
                ssl_failed = ssl_failed or twin_ssl_failed

        if outcome == "unverified" and not ssl_failed:
            return response, errors, "unverified"
        if response is not None and outcome != "unverified":
            return response, errors, "broken"
        if ssl_failed and response is not None:
            return response, errors, "broken"
        return None, errors, "broken"

    def _fetch_candidates(
        self,
        candidate_urls: list[str],
        errors: list[str],
        *,
        track_dns: bool,
    ) -> tuple[requests.Response | None, list[str], str, bool, bool]:
        """Fetch candidates and classify the best observed result."""

        fallback_response: requests.Response | None = None
        unverified_response: requests.Response | None = None
        dns_failed = False
        ssl_failed = False

        for candidate_url in candidate_urls:
            try:
                response = self.session.get(
                    candidate_url,
                    headers=self.headers,
                    timeout=self.timeout,
                    allow_redirects=True,
                )
            except requests.exceptions.SSLError as exc:
                ssl_failed = True
                errors.append(f"SSL error for {candidate_url}: {exc.__class__.__name__}")
                continue
            except requests.RequestException as exc:
                errors.append(f"Request failed for {candidate_url}: {exc.__class__.__name__}")
                if track_dns and self._is_dns_error(exc):
                    dns_failed = True
                continue

            if self._is_unverified_response(response):
                unverified_response = response
                errors.append(
                    f"Unverified bot protection or challenge for {candidate_url}: "
                    f"HTTP {response.status_code}"
                )
                continue

            if response.status_code < 400:
                return response, errors, "ok", dns_failed, ssl_failed

            fallback_response = response

        if fallback_response is not None:
            return fallback_response, errors, "broken", dns_failed, ssl_failed
        if unverified_response is not None:
            return unverified_response, errors, "unverified", dns_failed, ssl_failed
        return None, errors, "broken", dns_failed, ssl_failed

    def _analyze_html(self, response: requests.Response, analysis: WebsiteAnalysis) -> None:
        content_type = response.headers.get("content-type", "")
        if "html" not in content_type.lower():
            analysis.notes.append(f"Website returned non-HTML content: {content_type or 'unknown'}")
            return

        soup = BeautifulSoup(response.text, "html.parser")

        title = soup.find("title")
        if title and title.get_text(strip=True):
            analysis.page_title = title.get_text(strip=True)

        analysis.is_mobile_friendly = self._has_viewport_meta(soup)
        if analysis.is_mobile_friendly:
            analysis.notes.append("Mobile friendliness placeholder passed: viewport meta tag found")
        else:
            analysis.notes.append("Mobile friendliness placeholder failed: no viewport meta tag found")

        analysis.has_contact_form = self._has_contact_form(soup)
        if analysis.has_contact_form:
            analysis.notes.append("Contact form heuristic passed")
        elif self._has_contact_link(soup):
            analysis.notes.append("Contact page link found, but no contact form detected on homepage")
        else:
            analysis.notes.append("No contact form detected on homepage")

    def _candidate_urls(self, normalized_url: str) -> list[str]:
        parsed = urlparse(normalized_url)

        if parsed.scheme == "https":
            return [normalized_url, self._replace_scheme(normalized_url, "http")]

        if parsed.scheme == "http":
            return [self._replace_scheme(normalized_url, "https"), normalized_url]

        return [f"https://{normalized_url}", f"http://{normalized_url}"]

    @staticmethod
    def _normalize_url(url: str) -> str:
        clean_url = url.strip()
        if not urlparse(clean_url).scheme:
            clean_url = f"https://{clean_url}"
        return clean_url

    @staticmethod
    def _replace_scheme(url: str, scheme: str) -> str:
        parsed = urlparse(url)
        return urlunparse(parsed._replace(scheme=scheme))

    @staticmethod
    def _www_apex_twin_url(url: str) -> str | None:
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            return None
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            pass

        if host.startswith("www."):
            twin_host = host[4:]
        else:
            twin_host = f"www.{host}"
        if not twin_host or twin_host == host:
            return None

        netloc = twin_host
        if parsed.port:
            netloc = f"{twin_host}:{parsed.port}"
        if parsed.username:
            auth = parsed.username
            if parsed.password:
                auth = f"{auth}:{parsed.password}"
            netloc = f"{auth}@{netloc}"
        return urlunparse(parsed._replace(netloc=netloc))

    @classmethod
    def _is_unverified_response(cls, response: requests.Response) -> bool:
        if response.status_code == 403:
            return True
        if response.headers.get("cf-mitigated", "").lower() == "challenge":
            return True

        body = (response.text or "")[:12000].lower()
        title = ""
        content_type = response.headers.get("content-type", "")
        if "html" in content_type.lower() or "<html" in body or "<title" in body:
            soup = BeautifulSoup(response.text or "", "html.parser")
            title_tag = soup.find("title")
            if title_tag:
                title = title_tag.get_text(" ", strip=True).lower()

        haystack = f"{title} {body}"
        if any(marker in haystack for marker in CHALLENGE_MARKERS):
            return True

        server = response.headers.get("server", "").lower()
        if response.status_code in {403, 503} and "cloudflare" in server:
            return True
        return False

    @staticmethod
    def _is_dns_error(exc: BaseException) -> bool:
        seen: set[int] = set()
        current: BaseException | None = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if current.__class__.__name__ in {"NameResolutionError", "gaierror"}:
                return True
            message = str(current).lower()
            if any(marker in message for marker in DNS_ERROR_MARKERS):
                return True
            current = current.__cause__ or current.__context__
        return False

    @classmethod
    def _is_facebook_url(cls, netloc: str) -> bool:
        host = netloc.lower().removeprefix("www.")
        return any(host == domain or host.endswith(f".{domain}") for domain in cls.FACEBOOK_DOMAINS)

    @classmethod
    def _is_social_url(cls, netloc: str) -> bool:
        host = netloc.lower().removeprefix("www.")
        return any(host == domain or host.endswith(f".{domain}") for domain in cls.SOCIAL_DOMAINS)

    @staticmethod
    def _has_viewport_meta(soup: BeautifulSoup) -> bool:
        return (
            soup.find(
                "meta",
                attrs={"name": lambda value: value and value.lower() == "viewport"},
            )
            is not None
        )

    @classmethod
    def _has_contact_form(cls, soup: BeautifulSoup) -> bool:
        for form in soup.find_all("form"):
            class_names = form.get("class", [])
            class_text = " ".join(class_names) if isinstance(class_names, list) else str(class_names)
            form_text = " ".join(
                [
                    form.get("id", ""),
                    class_text,
                    form.get("action", ""),
                    form.get_text(" ", strip=True),
                ]
            ).lower()

            input_names = " ".join(
                input_tag.get("name", "") for input_tag in form.find_all(["input", "textarea"])
            ).lower()

            has_contact_keyword = any(
                keyword in form_text or keyword in input_names for keyword in cls.CONTACT_KEYWORDS
            )
            has_contact_fields = (
                form.find("textarea") is not None
                or form.find("input", attrs={"type": "email"}) is not None
                or form.find("input", attrs={"type": "tel"}) is not None
            )

            if has_contact_keyword or has_contact_fields:
                return True

        return False

    @classmethod
    def _has_contact_link(cls, soup: BeautifulSoup) -> bool:
        for anchor in soup.find_all("a", href=True):
            combined = f"{anchor.get('href', '')} {anchor.get_text(' ', strip=True)}".lower()
            if any(keyword in combined for keyword in cls.CONTACT_KEYWORDS):
                return True
        return False
