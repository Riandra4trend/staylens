"""Fetch layer: block detection, pacing, circuit breaking, robots.txt and the SkyScraper path."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from staylens.config import AppConfig, SkyScraperConfig
from staylens.errors import BlockedError, CircuitOpenError, FetchError
from staylens.fetch.blocks import INTERSTITIAL_MAX_LEN, detect_block
from staylens.fetch.http import HttpFetcher
from staylens.fetch.skyscraper import SkyScraperClient
from staylens.fetch.throttle import CircuitBreaker, HostThrottle, host_of

REAL_PAGE = "<html><head><title>Villa Thalia, Mykonos</title></head><body>{}</body></html>"


def big_page(extra: str) -> str:
    return REAL_PAGE.format(extra + "x" * INTERSTITIAL_MAX_LEN)


def test_vendor_script_on_a_full_page_is_not_a_block() -> None:
    page = big_page('<script src="https://abc.edge.sdk.awswaf.com/challenge.js"></script>')
    assert detect_block(page) is None


def test_same_vendor_script_on_a_small_shell_is_a_block() -> None:
    shell = '<html><script src="https://abc.edge.sdk.awswaf.com/challenge.js"></script></html>'
    assert detect_block(shell) == "aws waf challenge"


def test_challenge_title_is_a_block_at_any_size() -> None:
    page = big_page("").replace("Villa Thalia, Mykonos", "Just a moment...")
    assert detect_block(page) == "cloudflare challenge page"


def test_hosting_provider_captcha_redirect_shell_is_a_block() -> None:
    shell = (
        '<html><head><meta http-equiv="refresh" '
        'content="0;/.well-known/sgcaptcha/?r=%2F&y=ipc:1"></head></html>'
    )
    assert detect_block(shell, 202) == "siteground captcha"


def test_captcha_badge_without_challenge_wording_passes() -> None:
    assert detect_block("<html><body>protected by recaptcha</body></html>") is None


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_refusal_statuses_are_blocks(status: int) -> None:
    assert detect_block(REAL_PAGE.format("content"), status) == f"HTTP {status}"


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_throttle_spaces_requests_per_host_only() -> None:
    clock = FakeClock()
    throttle = HostThrottle(2.0, 0.0, clock=clock.time, sleep=clock.sleep)
    assert throttle.wait("https://www.example.com/a") == 0.0
    assert throttle.wait("https://example.com/b") == pytest.approx(2.0)
    assert throttle.wait("https://other.test/") == 0.0
    assert clock.slept == [pytest.approx(2.0)]


def test_host_of_ignores_www_and_case() -> None:
    assert host_of("https://WWW.Example.com:8443/x") == "example.com"


def test_breaker_opens_then_allows_a_trial_after_cooldown() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(2, 60.0, clock=clock.time)
    url = "https://example.com/"
    breaker.record_failure(url)
    breaker.check(url)
    breaker.record_failure(url)
    with pytest.raises(CircuitOpenError):
        breaker.check(url)
    clock.now += 61
    breaker.check(url)
    breaker.record_success(url)
    breaker.record_failure(url)
    breaker.check(url)


def fetcher(handler: httpx.MockTransport, **kwargs: object) -> HttpFetcher:
    return HttpFetcher(AppConfig(), transport=handler, throttle=HostThrottle(0, 0), **kwargs)  # type: ignore[arg-type]


def test_robots_disallow_refuses_the_page_but_not_others() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text=REAL_PAGE.format("hello"))

    with fetcher(httpx.MockTransport(handler)) as http:
        assert http.get("https://example.com/contact").status == 200
        with pytest.raises(BlockedError, match=r"robots\.txt"):
            http.get("https://example.com/private/owner")
        assert http.get("https://example.com/private/owner", check_robots=False).status == 200


def test_get_retries_a_server_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("staylens.fetch.http.time.sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, text=REAL_PAGE.format("ok"))

    with fetcher(httpx.MockTransport(handler)) as http:
        assert "ok" in http.get("https://example.com/").html
    assert calls["n"] == 2


def test_blocked_page_is_retried_through_skyscraper() -> None:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(403, text="denied")

    def api(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Api-Key"] == "sk_test"
        result = {
            "final_url": "https://example.com/",
            "http_status": 200,
            "html": REAL_PAGE.format("rendered"),
            "blocked": False,
        }
        return httpx.Response(200, json={"job_id": "1", "status": "completed", "result": result})

    client = SkyScraperClient(SkyScraperConfig(enabled=True), transport=httpx.MockTransport(api))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SKYSCRAPER_API_KEY", "sk_test")
        with fetcher(httpx.MockTransport(site), skyscraper=client) as http:
            page = http.get("https://example.com/")
    assert page.via == "skyscraper" and "rendered" in page.html


def test_skyscraper_failed_job_and_blocked_result_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SKYSCRAPER_API_KEY", "sk_test")

    def failed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"job_id": "1", "status": "failed", "error": "timeout"})

    def blocked(_request: httpx.Request) -> httpx.Response:
        result = {"final_url": "https://x/", "http_status": 200, "html": "<html/>", "blocked": True}
        return httpx.Response(200, json={"status": "completed", "result": result})

    cfg = SkyScraperConfig(enabled=True)
    with pytest.raises(FetchError, match="timeout"):
        SkyScraperClient(cfg, transport=httpx.MockTransport(failed)).scrape("https://x/")
    with pytest.raises(BlockedError):
        SkyScraperClient(cfg, transport=httpx.MockTransport(blocked)).scrape("https://x/")


def test_download_is_atomic_and_enforces_the_size_cap(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/big.jpg":
            return httpx.Response(200, content=b"x" * 5000)
        if request.url.path == "/gone.jpg":
            return httpx.Response(404)
        return httpx.Response(200, content=b"jpeg-bytes")

    with fetcher(httpx.MockTransport(handler)) as http:
        target = tmp_path / "photos" / "01.jpg"
        assert http.download("https://cdn.test/a.jpg", target) == 10
        assert target.read_bytes() == b"jpeg-bytes"
        with pytest.raises(FetchError, match="larger than"):
            http.download("https://cdn.test/big.jpg", tmp_path / "big.jpg", max_bytes=1000)
        with pytest.raises(FetchError, match="404"):
            http.download("https://cdn.test/gone.jpg", tmp_path / "gone.jpg")
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["01.jpg"]
