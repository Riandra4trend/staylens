from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from staylens.config import AppConfig
from staylens.errors import ConfigError, FetchError, ProvisionError
from staylens.provision.slugs import dns_has_records, hostname_for, validate_slug
from staylens.schemas.tour import TourConfig
from staylens.storage.db import Registry

ConfigFactory = Callable[..., AppConfig]
TourFactory = Callable[..., TourConfig]


def refusal(slug: str, db: Registry, cfg: AppConfig, **kwargs: Any) -> ProvisionError:
    with pytest.raises(ProvisionError) as caught:
        validate_slug(slug, db, cfg, **kwargs)
    assert caught.value.step == "validate"
    assert caught.value.retryable is False
    return caught.value


@pytest.mark.parametrize("slug", ["abc", "a" * 40, "villa-sol-2", "007", "demo"])
def test_well_formed_free_slugs_are_accepted(
    slug: str, db: Registry, make_cfg: ConfigFactory
) -> None:
    validate_slug(slug, db, make_cfg())


@pytest.mark.parametrize(
    "slug",
    ["", "ab", "a" * 41, "Villa", "villa_sol", "villa.sol", "-villa", "villa-", "vil--la",
     "villa sol", "_p", "café", "villa/sol"],
)  # fmt: skip
def test_malformed_slugs_are_refused(slug: str, db: Registry, make_cfg: ConfigFactory) -> None:
    assert "3-40 characters" in str(refusal(slug, db, make_cfg()))


@pytest.mark.parametrize(
    "slug",
    ["www", "api", "app", "admin", "mail", "smtp", "ftp", "cdn", "static", "assets", "sales",
     "send", "view", "preview", "previews", "tour", "tours", "docs", "status", "help",
     "support", "blog", "dev", "staging", "test"],
)  # fmt: skip
def test_reserved_words_are_refused(slug: str, db: Registry, make_cfg: ConfigFactory) -> None:
    assert "reserved" in str(refusal(slug, db, make_cfg()))


def test_the_configured_previews_label_is_reserved(db: Registry, make_cfg: ConfigFactory) -> None:
    validate_slug("look", db, make_cfg())
    assert "reserved" in str(refusal("look", db, make_cfg(hosting={"previews_label": "look"})))


def test_a_slug_of_another_tour_is_taken_but_a_tours_own_slug_is_not(
    db: Registry, make_cfg: ConfigFactory, make_tour: TourFactory
) -> None:
    db.create_tour("tour-1", make_tour("villa-sol"), "media")
    cfg = make_cfg()

    assert "already used by tour tour-1" in str(refusal("villa-sol", db, cfg))
    assert "already used" in str(refusal("villa-sol", db, cfg, own_tour_id="tour-2"))
    validate_slug("villa-sol", db, cfg, own_tour_id="tour-1")
    validate_slug("villa-luna", db, cfg)


def test_hostname_is_the_slug_on_the_base_domain(make_cfg: ConfigFactory) -> None:
    assert hostname_for("villa-sol", make_cfg()) == "villa-sol.example.com"
    cfg = make_cfg(hosting={"base_domain": " Tours.Example.COM. "})
    assert hostname_for("villa-sol", cfg) == "villa-sol.tours.example.com"


def test_hostname_needs_a_base_domain(make_cfg: ConfigFactory) -> None:
    with pytest.raises(ConfigError, match="base_domain"):
        hostname_for("villa-sol", make_cfg(hosting={"base_domain": ""}))


# ------------------------------------------------------------ DNS over HTTPS


def doh_client(answers: dict[str, dict[str, Any]], seen: list[httpx.Request]) -> httpx.Client:
    """A client whose DoH endpoint answers per record type from ``answers``."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=answers[request.url.params["type"]])

    return httpx.Client(transport=httpx.MockTransport(handler))


NO_DATA: dict[str, Any] = {"Status": 0, "Authority": [{"type": 6}]}
NXDOMAIN: dict[str, Any] = {"Status": 3}


def test_dns_asks_for_a_aaaa_and_cname_as_dns_json() -> None:
    seen: list[httpx.Request] = []
    client = doh_client({"A": NO_DATA, "AAAA": NO_DATA, "CNAME": NO_DATA}, seen)

    assert dns_has_records("free.example.com", client) is False
    assert [request.url.params["type"] for request in seen] == ["A", "AAAA", "CNAME"]
    assert {request.url.params["name"] for request in seen} == {"free.example.com"}
    assert {request.url.host for request in seen} == {"cloudflare-dns.com"}
    assert {request.headers["accept"] for request in seen} == {"application/dns-json"}


@pytest.mark.parametrize("record_type", ["A", "AAAA", "CNAME"])
def test_dns_any_answer_counts_as_a_record(record_type: str) -> None:
    answers = {"A": NO_DATA, "AAAA": NO_DATA, "CNAME": NO_DATA}
    answers[record_type] = {"Status": 0, "Answer": [{"name": "x", "type": 1, "data": "192.0.2.1"}]}

    assert dns_has_records("taken.example.com", doh_client(answers, [])) is True


def test_dns_nxdomain_means_no_records() -> None:
    seen: list[httpx.Request] = []
    client = doh_client({"A": NXDOMAIN}, seen)

    assert dns_has_records("nothing.example.com", client) is False
    assert len(seen) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"Status": 2}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="<html>captive portal</html>"),
        httpx.Response(200, json=["unexpected"]),
    ],
)
def test_dns_without_a_definite_answer_is_an_error(response: httpx.Response) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response))

    with pytest.raises(FetchError):
        dns_has_records("unknown.example.com", client)


def test_dns_network_failure_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(FetchError, match="ConnectError"):
        dns_has_records("unknown.example.com", httpx.Client(transport=httpx.MockTransport(handler)))
