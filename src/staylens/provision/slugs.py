"""Slug rules, tour hostnames and the DNS lookup behind the deploy preflight.

A slug becomes a sub-domain label, a directory in the Worker's assets and part of a repository
name, so one validation guards all three. The shape (``SLUG_PATTERN``, 3-40 characters) is the
one ``TourConfig`` already enforces; it is checked again here because the provisioner also
validates slugs that never passed through a ``TourConfig`` (availability checks).

Reserved words are labels that mean something else on a domain (mail, api, www ...), labels this
system uses itself (the previews label) and labels a visitor would mistake for the studio's own
pages. ``demo`` is deliberately not reserved: the studio's showcase tour lives there.

DNS is queried over HTTPS (Cloudflare's JSON API) instead of the local resolver: the answer is
what the public internet sees, unaffected by the workstation's resolver cache or split DNS.
The checks that a tour or preview is online connect the same way (``PublicDnsTransport``).
"""

from __future__ import annotations

from typing import Any

import httpx

from staylens.config import AppConfig
from staylens.errors import ConfigError, FetchError, ProvisionError
from staylens.schemas.tour import SLUG_MAX, SLUG_MIN, SLUG_PATTERN
from staylens.storage.db import Registry

RESERVED_SLUGS = frozenset(
    {
        "account", "admin", "api", "app", "assets", "auth", "autoconfig", "autodiscover",
        "billing", "blog", "cdn", "dashboard", "dev", "docs", "edge", "email", "ftp", "help",
        "imap", "localhost", "login", "mail", "mx", "ns", "ns1", "ns2", "order", "orders",
        "pay", "pop", "portal", "preview", "previews", "sales", "send", "shop", "smtp",
        "staging", "static", "status", "staylens", "store", "support", "test", "tour", "tours",
        "view", "webmail", "www",
    }
)  # fmt: skip

DOH_URL = "https://cloudflare-dns.com/dns-query"
DOH_RECORD_TYPES = ("A", "AAAA", "CNAME")
_DNS_NOERROR, _DNS_NXDOMAIN = 0, 3
_DNS_TYPE_A = 1


def validate_slug(
    slug: str, db: Registry, cfg: AppConfig, *, own_tour_id: str | None = None
) -> None:
    """Raise a non-retryable ProvisionError when ``slug`` cannot be used for a tour.

    ``own_tour_id`` is the tour being (re)validated: its own registry row does not count as
    the slug being taken."""
    if not SLUG_MIN <= len(slug) <= SLUG_MAX or not SLUG_PATTERN.fullmatch(slug):
        raise ProvisionError(
            "validate",
            f"slug {slug!r} must be {SLUG_MIN}-{SLUG_MAX} characters of a-z, 0-9 and single "
            "hyphens",
            retryable=False,
        )
    if slug in RESERVED_SLUGS or slug == cfg.hosting.previews_label.strip().lower():
        raise ProvisionError("validate", f"slug {slug!r} is reserved", retryable=False)
    existing = db.get_tour(slug)
    if existing is not None and existing.slug == slug and existing.tour_id != own_tour_id:
        raise ProvisionError(
            "validate",
            f"slug {slug!r} is already used by tour {existing.tour_id}",
            retryable=False,
        )


def base_domain(cfg: AppConfig) -> str:
    """The configured base domain in canonical form; ConfigError when it is not set."""
    domain = cfg.hosting.base_domain.strip().strip(".").lower()
    if not domain:
        raise ConfigError("hosting.base_domain is not set: tours need a domain to live on")
    return domain


def hostname_for(slug: str, cfg: AppConfig) -> str:
    return f"{slug}.{base_domain(cfg)}"


def previews_hostname(cfg: AppConfig) -> str:
    return f"{cfg.hosting.previews_label.strip().lower()}.{base_domain(cfg)}"


def _doh_answers(host: str, record_type: str, client: httpx.Client) -> list[dict[str, Any]] | None:
    """The answer records of one DNS-over-HTTPS query; None when ``host`` does not exist.

    Raises FetchError when the resolver cannot be reached or does not give a definite answer:
    "unknown" must never be read as "free"."""
    try:
        response = client.get(
            DOH_URL,
            params={"name": host, "type": record_type},
            headers={"accept": "application/dns-json"},
        )
    except httpx.HTTPError as exc:
        raise FetchError(
            f"DNS lookup of {host} failed: {type(exc).__name__}: {exc}", url=DOH_URL
        ) from exc
    if response.status_code != 200:
        raise FetchError(
            f"DNS lookup of {host} answered HTTP {response.status_code}",
            url=DOH_URL,
            status=response.status_code,
        )
    try:
        payload = response.json()
        status = payload["Status"]
    except (ValueError, KeyError, TypeError) as exc:
        raise FetchError(f"DNS lookup of {host} gave an unreadable answer", url=DOH_URL) from exc
    if status == _DNS_NXDOMAIN:
        return None
    if status != _DNS_NOERROR:
        raise FetchError(f"DNS lookup of {host} failed with DNS status {status}", url=DOH_URL)
    return [record for record in payload.get("Answer") or [] if isinstance(record, dict)]


def dns_has_records(host: str, client: httpx.Client) -> bool:
    """True when ``host`` publicly resolves to an A, AAAA or CNAME record. Raises FetchError
    when that cannot be told (``_doh_answers``)."""
    for record_type in DOH_RECORD_TYPES:
        answers = _doh_answers(host, record_type, client)
        if answers is None:
            return False
        if answers:
            return True
    return False


def public_ipv4(host: str, client: httpx.Client) -> list[str]:
    """The IPv4 addresses public DNS gives for ``host``, CNAMEs followed; [] while there is
    none. Raises FetchError when that cannot be told."""
    return [
        record["data"]
        for record in _doh_answers(host, "A", client) or []
        if record.get("type") == _DNS_TYPE_A and isinstance(record.get("data"), str)
    ]


class PublicDnsTransport(httpx.BaseTransport):
    """Sends each request to an address public DNS gives for its host, never asking the local
    resolver. The certificate is still checked against the host name (SNI) and the Host
    header keeps it, so a wrong address fails instead of answering for another site.

    A Custom Domain attached by a deploy is looked up before it exists (the first poll comes
    seconds after the deploy), and resolvers on the way cache that "does not exist" for the
    zone's SOA minimum: 30 minutes on Cloudflare. Through the local resolver a new tour stays
    unreachable from the operator's network for that long while the rest of the world can
    already open it."""

    def __init__(self, dns: httpx.Client, inner: httpx.BaseTransport | None = None) -> None:
        self._dns = dns
        # No kept-alive connections: two hosts behind one address need their own TLS names.
        self._inner = inner or httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        try:
            addresses = public_ipv4(host, self._dns)
        except FetchError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        if not addresses:
            raise httpx.ConnectError(f"{host} has no public address yet", request=request)
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=addresses[0]),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return self._inner.handle_request(pinned)

    def close(self) -> None:
        self._inner.close()
