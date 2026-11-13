"""MX verdicts for every resolver outcome, with the resolver replaced by a fake."""

from __future__ import annotations

from collections.abc import Callable

import dns.exception
import dns.resolver
import pytest

from staylens.enrich.mx import MxChecker


def answering(*exchanges: str) -> Callable[[str], list[str]]:
    return lambda domain: list(exchanges)


def raising(exc: Exception) -> Callable[[str], list[str]]:
    def resolve(domain: str) -> list[str]:
        raise exc

    return resolve


def test_mx_record_means_true() -> None:
    assert MxChecker(answering("aspmx.l.google.com.")).has_mx("villa-sunset.com") is True


def test_null_mx_means_false() -> None:
    assert MxChecker(answering(".")).has_mx("villa-sunset.com") is False


@pytest.mark.parametrize("exc", [dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer()])
def test_missing_domain_or_a_record_only_means_false(exc: Exception) -> None:
    assert MxChecker(raising(exc)).has_mx("villa-sunset.com") is False


@pytest.mark.parametrize(
    "exc",
    [dns.exception.Timeout(), dns.resolver.NoNameservers(), dns.resolver.NoResolverConfiguration()],
)
def test_resolver_failure_means_unknown(exc: Exception) -> None:
    assert MxChecker(raising(exc)).has_mx("villa-sunset.com") is None


def test_malformed_domain_is_false_without_a_lookup() -> None:
    def resolve(domain: str) -> list[str]:
        raise AssertionError("must not be resolved")

    checker = MxChecker(resolve)
    assert checker.has_mx("localhost") is False
    assert checker.has_mx("a..b.com") is False
    assert checker.has_mx("x" * 70 + ".com") is False


def test_verdicts_are_cached_but_failures_are_retried() -> None:
    calls: list[str] = []
    outcomes: list[Exception | list[str]] = [dns.exception.Timeout(), ["mx.villa-sunset.com."]]

    def resolve(domain: str) -> list[str]:
        calls.append(domain)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    checker = MxChecker(resolve)
    assert checker.has_mx("Villa-Sunset.com") is None
    assert checker.has_mx("villa-sunset.com") is True
    assert checker.has_mx("VILLA-SUNSET.COM.") is True
    assert calls == ["villa-sunset.com", "villa-sunset.com"]
