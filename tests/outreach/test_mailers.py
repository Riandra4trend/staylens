from __future__ import annotations

import json
import smtplib
from collections.abc import Callable
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from staylens.config import AppConfig
from staylens.errors import ConfigError, MailerError
from staylens.outreach.mailers import (
    CloudflareMailer,
    LogMailer,
    ResendMailer,
    SmtpMailer,
    build_mailer,
    interpret_cloudflare_response,
)
from staylens.schemas.outreach import OutgoingEmail
from staylens.storage.workspace import Workspace

UNSUBSCRIBE = "<mailto:hello@lumenstay.example?subject=unsubscribe>"
EMAIL = OutgoingEmail(
    to="info@villa.example",
    subject="A film of Villa Amara",
    text="Hello,\n\nplain body with an é\n",
    html="<p>html body</p>",
    reply_to="hello@lumenstay.example",
    headers={"List-Unsubscribe": UNSUBSCRIBE},
)
PLAIN = OutgoingEmail(to="info@villa.example", subject="Hi", text="text only")


class Recorder:
    """httpx transport that records the request and answers with a fixed response."""

    def __init__(self, status: int = 200, body: Any = None, error: Exception | None = None) -> None:
        self.status = status
        self.body = body
        self.error = error
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if self.error is not None:
                raise self.error
            if isinstance(self.body, str):
                return httpx.Response(self.status, text=self.body)
            return httpx.Response(self.status, json=self.body)

        return httpx.MockTransport(handle)

    @property
    def json(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.requests[0].content)
        return loaded


# ---------------------------------------------------------------- log


def test_log_mailer_writes_a_readable_eml_and_sends_nothing(tmp_path: Path) -> None:
    stamp = datetime(2026, 3, 9, 8, 30, 5, 120000, tzinfo=UTC)
    mailer = LogMailer(
        tmp_path / "outbox", "Rian Dewanto", "rian@lumenstay.example", now=lambda: stamp
    )
    result = mailer.send(EMAIL)

    path = tmp_path / "outbox" / "20260309T083005120000Z-info@villa.example.eml"
    assert path.is_file()
    assert (result.provider, result.provider_id) == ("log", path.name)
    parsed = message_from_bytes(path.read_bytes(), policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    assert parsed["From"] == "Rian Dewanto <rian@lumenstay.example>"
    assert parsed["To"] == "info@villa.example"
    assert parsed["Subject"] == "A film of Villa Amara"
    assert parsed["Reply-To"] == "hello@lumenstay.example"
    assert parsed["List-Unsubscribe"] == UNSUBSCRIBE
    plain, html = parsed.get_body(("plain",)), parsed.get_body(("html",))
    assert plain is not None and html is not None
    assert plain.get_content() == EMAIL.text
    assert html.get_content().strip() == "<p>html body</p>"


def test_log_mailer_never_overwrites_and_keeps_file_names_safe(tmp_path: Path) -> None:
    stamp = datetime(2026, 3, 9, 8, 30, 5, tzinfo=UTC)
    mailer = LogMailer(tmp_path, "Rian", "rian@lumenstay.example", now=lambda: stamp)
    odd = PLAIN.model_copy(update={"to": "a/b:c*d@villa.example"})
    names = [mailer.send(odd).provider_id for _ in range(3)]
    assert len(set(names)) == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(n for n in names if n)
    assert all(name and "a_b_c_d@villa.example" in name for name in names)


def test_text_only_message_has_no_html_part(tmp_path: Path) -> None:
    LogMailer(tmp_path, "Rian", "rian@lumenstay.example").send(PLAIN)
    parsed = message_from_bytes(next(tmp_path.iterdir()).read_bytes(), policy=policy.default)
    assert not parsed.is_multipart()
    assert parsed.get_content_type() == "text/plain"


# ---------------------------------------------------------------- Resend


def resend(recorder: Recorder) -> ResendMailer:
    return ResendMailer(
        "re_test_key", "Rian Dewanto", "rian@lumenstay.example", transport=recorder.transport()
    )


def test_resend_request_and_result() -> None:
    recorder = Recorder(200, {"id": "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"})
    result = resend(recorder).send(EMAIL)

    request = recorder.requests[0]
    assert (request.method, str(request.url)) == ("POST", "https://api.resend.com/emails")
    assert request.headers["Authorization"] == "Bearer re_test_key"
    assert recorder.json == {
        "from": "Rian Dewanto <rian@lumenstay.example>",
        "to": ["info@villa.example"],
        "subject": "A film of Villa Amara",
        "text": EMAIL.text,
        "html": "<p>html body</p>",
        "reply_to": "hello@lumenstay.example",
        "headers": {"List-Unsubscribe": UNSUBSCRIBE},
    }
    assert (result.provider, result.provider_id) == (
        "resend",
        "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794",
    )


def test_resend_omits_absent_optional_fields() -> None:
    recorder = Recorder(200, {"id": "x"})
    resend(recorder).send(PLAIN)
    assert set(recorder.json) == {"from", "to", "subject", "text"}


@pytest.mark.parametrize(
    ("status", "body", "permanent"),
    [
        (422, {"name": "missing_required_field", "message": "Missing `to` field."}, True),
        (400, {"name": "validation_error", "message": "Invalid `to` field."}, True),
        (400, {"name": "validation_error", "message": "API key is invalid"}, False),
        (401, {"name": "missing_api_key", "message": "Missing API Key"}, False),
        (403, {"name": "validation_error", "message": "The domain is not verified."}, False),
        (409, {"name": "resource_locked", "message": "busy"}, False),
        (429, {"name": "rate_limit_exceeded", "message": "Too many requests"}, False),
        (500, {"name": "application_error", "message": "boom"}, False),
        (503, "upstream unavailable", False),
    ],
)
def test_resend_error_mapping(status: int, body: Any, permanent: bool) -> None:
    with pytest.raises(MailerError) as caught:
        resend(Recorder(status, body)).send(EMAIL)
    assert caught.value.permanent is permanent
    assert f"HTTP {status}" in str(caught.value)


def test_network_failure_is_transient() -> None:
    for mailer in (
        resend(Recorder(error=httpx.ConnectError("connection refused"))),
        cloudflare(Recorder(error=httpx.ReadTimeout("timed out"))),
    ):
        with pytest.raises(MailerError) as caught:
            mailer.send(EMAIL)
        assert caught.value.permanent is False


def test_accepted_answer_without_an_id_still_counts_as_sent() -> None:
    result = resend(Recorder(200, "ok")).send(EMAIL)
    assert result.provider_id is None and "accepted" in result.detail


# ---------------------------------------------------------------- Cloudflare


def cloudflare(recorder: Recorder) -> CloudflareMailer:
    return CloudflareMailer(
        "acc123",
        "cf_test_token",
        "Rian Dewanto",
        "rian@lumenstay.example",
        transport=recorder.transport(),
    )


def envelope(**result: Any) -> dict[str, Any]:
    return {"success": True, "errors": [], "messages": [], "result": result}


def test_cloudflare_request_and_result() -> None:
    recorder = Recorder(200, envelope(delivered=["info@villa.example"], message_id="<m1@cf>"))
    result = cloudflare(recorder).send(EMAIL)

    request = recorder.requests[0]
    assert str(request.url) == (
        "https://api.cloudflare.com/client/v4/accounts/acc123/email/sending/send"
    )
    assert request.method == "POST"
    assert request.headers["Authorization"] == "Bearer cf_test_token"
    assert recorder.json == {
        "to": "info@villa.example",
        "from": {"address": "rian@lumenstay.example", "name": "Rian Dewanto"},
        "subject": "A film of Villa Amara",
        "text": EMAIL.text,
        "html": "<p>html body</p>",
        "reply_to": "hello@lumenstay.example",
        "headers": {"List-Unsubscribe": UNSUBSCRIBE},
    }
    assert (result.provider, result.provider_id, result.detail) == (
        "cloudflare",
        "<m1@cf>",
        "delivered",
    )


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        ({"queued": ["INFO@villa.example"]}, "queued"),
        ({"delivered": ["someone@else.example"]}, "accepted"),
        ({}, "accepted"),
    ],
)
def test_cloudflare_delivery_states(result: dict[str, Any], detail: str) -> None:
    raw = json.dumps(envelope(**result))
    assert interpret_cloudflare_response("info@villa.example", 200, raw).detail == detail


@pytest.mark.parametrize(
    ("result", "words"),
    [
        ({"permanent_bounces": ["Info@Villa.example"]}, "permanently bounced"),
        ({"suppressed_recipients": ["info@villa.example"]}, "suppression list"),
    ],
)
def test_cloudflare_bounces_and_suppressed_recipients_are_permanent(
    result: dict[str, Any], words: str
) -> None:
    with pytest.raises(MailerError, match=words) as caught:
        cloudflare(Recorder(200, envelope(**result))).send(EMAIL)
    assert caught.value.permanent is True


@pytest.mark.parametrize(
    ("status", "permanent"),
    [(400, True), (422, True), (401, False), (403, False), (429, False), (500, False)],
)
def test_cloudflare_error_mapping(status: int, permanent: bool) -> None:
    body = {"success": False, "errors": [{"code": 10001, "message": "email.sending.error"}]}
    with pytest.raises(MailerError, match=r"10001 email\.sending\.error") as caught:
        cloudflare(Recorder(status, body)).send(EMAIL)
    assert caught.value.permanent is permanent


def test_cloudflare_unreadable_answers() -> None:
    with pytest.raises(MailerError) as caught:
        interpret_cloudflare_response("info@villa.example", 502, "<html>bad gateway</html>")
    assert caught.value.permanent is False
    accepted = interpret_cloudflare_response("info@villa.example", 200, "not json")
    assert accepted.provider_id is None and "accepted" in accepted.detail


# ---------------------------------------------------------------- SMTP


class FakeSmtp:
    """Stands in for smtplib.SMTP: records the conversation, raises what the test queued."""

    def __init__(self, fail: dict[str, Exception] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[str] = []
        self.message: EmailMessage | None = None
        self.envelope: tuple[str, list[str]] | None = None
        self.credentials: tuple[str, str] | None = None

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self) -> None:
        self._step("starttls")

    def login(self, user: str, password: str) -> None:
        self.credentials = (user, password)
        self._step("login")

    def send_message(self, message: EmailMessage, from_addr: str, to_addrs: list[str]) -> None:
        self.message, self.envelope = message, (from_addr, to_addrs)
        self._step("send")


def smtp(
    fake: FakeSmtp, *, starttls: bool = True, username: str = "rian"
) -> tuple[SmtpMailer, list[Any]]:
    opened: list[Any] = []

    def factory(host: str, port: int, timeout: float) -> smtplib.SMTP:
        opened.append((host, port))
        return fake  # type: ignore[return-value]

    mailer = SmtpMailer(
        "smtp.lumenstay.example",
        587,
        username,
        "s3cret",
        "Rian Dewanto",
        "rian@lumenstay.example",
        starttls=starttls,
        smtp_factory=factory,
    )
    return mailer, opened


def test_smtp_upgrades_to_tls_before_login_and_sends_both_parts() -> None:
    fake = FakeSmtp()
    mailer, opened = smtp(fake)
    result = mailer.send(EMAIL)

    assert opened == [("smtp.lumenstay.example", 587)]
    assert fake.calls == ["starttls", "login", "send", "quit"]
    assert fake.credentials == ("rian", "s3cret")
    assert fake.envelope == ("rian@lumenstay.example", ["info@villa.example"])
    assert fake.message is not None
    assert fake.message["List-Unsubscribe"] == UNSUBSCRIBE
    assert fake.message["From"] == "Rian Dewanto <rian@lumenstay.example>"
    assert {part.get_content_type() for part in fake.message.iter_parts()} == {
        "text/plain",
        "text/html",
    }
    assert result.provider == "smtp" and result.provider_id == fake.message["Message-ID"]


def test_smtp_without_a_username_does_not_log_in() -> None:
    fake = FakeSmtp()
    smtp(fake, username="")[0].send(PLAIN)
    assert fake.calls == ["starttls", "send", "quit"]


@pytest.mark.parametrize(
    ("step", "error", "permanent"),
    [
        ("send", smtplib.SMTPRecipientsRefused({"a@villa.example": (550, b"No such user")}), True),
        ("send", smtplib.SMTPRecipientsRefused({"a@villa.example": (451, b"Try later")}), False),
        ("send", smtplib.SMTPDataError(554, b"Message rejected"), True),
        ("send", smtplib.SMTPDataError(452, b"Insufficient storage"), False),
        ("send", smtplib.SMTPSenderRefused(550, b"Sender denied", "rian@lumenstay.example"), False),
        ("login", smtplib.SMTPAuthenticationError(535, b"Bad credentials"), False),
        ("starttls", smtplib.SMTPNotSupportedError("STARTTLS not supported"), False),
        ("send", smtplib.SMTPServerDisconnected("Connection closed"), False),
        ("send", TimeoutError("timed out"), False),
    ],
)  # fmt: skip
def test_smtp_error_mapping(step: str, error: Exception, permanent: bool) -> None:
    with pytest.raises(MailerError) as caught:
        smtp(FakeSmtp({step: error}))[0].send(EMAIL)
    assert caught.value.permanent is permanent


def test_smtp_never_sends_when_tls_cannot_be_started() -> None:
    fake = FakeSmtp({"starttls": smtplib.SMTPNotSupportedError("no STARTTLS")})
    with pytest.raises(MailerError):
        smtp(fake)[0].send(EMAIL)
    assert "login" not in fake.calls and "send" not in fake.calls


# ---------------------------------------------------------------- build_mailer


def test_default_provider_is_the_log_mailer(cfg: AppConfig, tmp_path: Path) -> None:
    mailer = build_mailer(cfg, Workspace(tmp_path))
    assert isinstance(mailer, LogMailer)
    assert mailer.outbox_dir == tmp_path / "outbox"


def test_provider_secrets_come_from_the_named_environment_variables(
    make_cfg: Callable[..., AppConfig], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(tmp_path)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("MY_CF_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="RESEND_API_KEY"):
        build_mailer(make_cfg(mail={"provider": "resend"}), workspace)

    cf = {"provider": "cloudflare", "cloudflare_api_token_env": "MY_CF_TOKEN"}
    with pytest.raises(ConfigError, match="cloudflare_account_id"):
        build_mailer(make_cfg(mail=cf), workspace)
    with pytest.raises(ConfigError, match="MY_CF_TOKEN"):
        build_mailer(make_cfg(mail={**cf, "cloudflare_account_id": "acc123"}), workspace)

    monkeypatch.setenv("RESEND_API_KEY", "re_live")
    monkeypatch.setenv("MY_CF_TOKEN", "cf_live")
    assert isinstance(build_mailer(make_cfg(mail={"provider": "resend"}), workspace), ResendMailer)
    built = build_mailer(make_cfg(mail={**cf, "cloudflare_account_id": "acc123"}), workspace)
    assert isinstance(built, CloudflareMailer)
    assert built.endpoint.endswith("/accounts/acc123/email/sending/send")


def test_real_providers_need_a_from_address_and_smtp_needs_a_host(
    make_cfg: Callable[..., AppConfig], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(tmp_path)
    monkeypatch.setenv("RESEND_API_KEY", "re_live")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    with pytest.raises(ConfigError, match="email_from"):
        build_mailer(make_cfg(mail={"provider": "resend"}, sender={"email_from": ""}), workspace)
    with pytest.raises(ConfigError, match=r"smtp\.host"):
        build_mailer(make_cfg(mail={"provider": "smtp"}), workspace)
    smtp_cfg = make_cfg(
        mail={"provider": "smtp", "smtp": {"host": "smtp.lumenstay.example", "username": "rian"}}
    )
    assert isinstance(build_mailer(smtp_cfg, workspace), SmtpMailer)
