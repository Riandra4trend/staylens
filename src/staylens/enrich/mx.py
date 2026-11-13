"""Can a domain receive mail? One MX lookup per domain, cached for the life of the process.

Three answers, because "we could not find out" must not delete a lead:

* ``True``: at least one usable MX record.
* ``False``: the domain does not exist, has no MX record, or publishes a null MX (RFC 7505,
  a single record pointing at "."). A domain with only an A record also counts as False:
  RFC 5321 allows delivery to it, but in practice such a host is a web server without a
  mailbox, and a bounce costs sender reputation.
* ``None``: the resolver failed or timed out. Not cached, so a later call can succeed.

The resolver call is injected into ``MxChecker`` so the verdict logic is testable offline.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable

import dns.exception
import dns.name
import dns.resolver

TIMEOUT_S = 2.0  # per name server
LIFETIME_S = 4.0  # per lookup, all servers together

MxResolve = Callable[[str], Iterable[str]]


def _system_resolve(domain: str) -> list[str]:
    """MX exchange names of ``domain`` from the system resolver; raises dns exceptions."""
    resolver = dns.resolver.Resolver()
    resolver.timeout = TIMEOUT_S
    resolver.lifetime = LIFETIME_S
    answer = resolver.resolve(domain, "MX", search=False)
    return [str(record.exchange) for record in answer]


class MxChecker:
    def __init__(self, resolve: MxResolve = _system_resolve) -> None:
        self._resolve = resolve
        self._cache: dict[str, bool] = {}
        self._lock = threading.Lock()

    def has_mx(self, domain: str) -> bool | None:
        domain = domain.strip().lower().rstrip(".")
        with self._lock:
            cached = self._cache.get(domain)
        if cached is not None:
            return cached
        verdict = self._lookup(domain)
        if verdict is not None:
            with self._lock:
                self._cache[domain] = verdict
        return verdict

    def _lookup(self, domain: str) -> bool | None:
        try:
            dns.name.from_text(domain)
        except (dns.exception.DNSException, UnicodeError):
            return False  # not a domain name at all
        if "." not in domain:
            return False
        try:
            exchanges = [exchange.strip().lower() for exchange in self._resolve(domain)]
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False
        except dns.exception.DNSException:
            # Timeout, NoNameservers (SERVFAIL / refused), NoResolverConfiguration ...
            return None
        return any(exchange not in ("", ".") for exchange in exchanges)


_default = MxChecker()


def has_mx(domain: str) -> bool | None:
    """True / False as described in the module docstring, None when the lookup itself failed."""
    return _default.has_mx(domain)
