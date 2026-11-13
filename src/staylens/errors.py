"""Exception hierarchy. The CLI maps these to readable messages and exit codes."""

from __future__ import annotations


class StayLensError(Exception):
    """Base class for expected, user-facing failures."""


class ConfigError(StayLensError):
    pass


class ToolNotFoundError(StayLensError):
    """A required external program (ffmpeg, Chrome, git, gh, npx, an agent CLI) is missing."""


class FetchError(StayLensError):
    """A page or API could not be fetched (network error, HTTP error, timeout)."""

    def __init__(self, message: str, *, url: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status = status


class BlockedError(FetchError):
    """The site answered with a bot wall, captcha or consent wall instead of content."""


class CircuitOpenError(FetchError):
    """Too many recent failures for this host; requests are paused until it recovers."""


class SourceError(StayLensError):
    """A source adapter could not find or parse what it needs (the site changed)."""


class MediaError(StayLensError):
    """FFmpeg/FFprobe failed or an image/video is unusable."""


class ReasoningError(StayLensError):
    """The reasoning backend failed (process error, timeout, unparseable output)."""


class ReasoningValidationError(ReasoningError):
    """The backend answered but the answer never matched the schema after repairs."""


class QuotaExceededError(ReasoningError):
    """Subscription usage limit / rate limit reached. Work is resumable later."""

    def __init__(self, message: str, reset_hint: str | None = None) -> None:
        super().__init__(message)
        self.reset_hint = reset_hint


class BudgetExceededError(ReasoningError):
    """The per-run reasoning budget configured by the user is exhausted."""


class ComplianceError(StayLensError):
    """A send was refused by an outreach rule (suppression, consent market, missing sender)."""


class MailerError(StayLensError):
    """The mail provider rejected or failed a send."""

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class ProvisionError(StayLensError):
    """A tour provisioning step failed. ``retryable`` is False for configuration errors."""

    def __init__(self, step: str, message: str, *, retryable: bool = True) -> None:
        super().__init__(f"[{step}] {message}")
        self.step = step
        self.retryable = retryable
