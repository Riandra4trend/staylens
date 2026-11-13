"""Mail provider clients behind the ``Mailer`` port.

``log`` is the default and sends nothing: it writes each message as an .eml file to
``<workspace>/outbox`` so a run can be inspected in any mail client before a real provider is
configured. The real providers read their secrets from the environment at build time
(``staylens.config.secret``); nothing secret is stored on disk or in the config file.

Failure mapping decides what the sender does next, so it is conservative about blame:

* ``MailerError(permanent=True)``: the provider refused THIS message or recipient (a 400 or
  422 validation error, a bounce, provider-side suppression). The sender marks it failed and
  suppresses the address.
* ``MailerError(permanent=False)``: nothing can be concluded about the recipient: network
  errors, 5xx, 429, and every other 4xx, which is about the account or the request route
  (401/403 rejected key or unverified sender domain, 404, 409), plus SMTP authentication and
  a refused From address. Resend also answers 400 for an invalid API key, so a validation
  error that talks about the API key is not blamed on the recipient either. The message
  stays approved and the run stops; calling these "permanent" would suppress an innocent
  address.
* A 2xx answer always counts as accepted, even when its body is unreadable, because retrying
  an accepted message would send the same email twice.

Request shapes follow the operator's existing Resend and Cloudflare clients, extended with
the HTML part and the headers (List-Unsubscribe) this project sends.
"""

from __future__ import annotations

import json
import re
import smtplib
from collections.abc import Callable
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from pathlib import Path
from typing import Any

import httpx

from staylens.config import AppConfig, secret
from staylens.errors import ConfigError, MailerError
from staylens.schemas.common import utcnow
from staylens.schemas.outreach import Mailer, OutgoingEmail, SendResult
from staylens.storage.workspace import Workspace

RESEND_EMAILS_ENDPOINT = "https://api.resend.com/emails"
CLOUDFLARE_API_BASE_URL = "https://api.cloudflare.com/client/v4"
HTTP_TIMEOUT_S = 30.0
SMTP_TIMEOUT_S = 30.0


def build_message(
    email: OutgoingEmail, from_name: str, from_address: str, *, date: datetime
) -> EmailMessage:
    """RFC 5322 message with a text part and, when present, an HTML alternative."""
    message = EmailMessage()
    if from_address:
        message["From"] = formataddr((from_name, from_address))
    message["To"] = email.to
    message["Subject"] = email.subject
    message["Date"] = format_datetime(date)
    domain = from_address.rsplit("@", 1)[-1] if "@" in from_address else None
    message["Message-ID"] = make_msgid(domain=domain)
    if email.reply_to:
        message["Reply-To"] = email.reply_to
    for name, value in email.headers.items():
        message[name] = value
    message.set_content(email.text)
    if email.html:
        message.add_alternative(email.html, subtype="html")
    return message


def _http_failure(provider: str, status: int, detail: str) -> MailerError:
    detail = " ".join(detail.split())[:500]
    permanent = status in (400, 422) and "api key" not in detail.lower()
    return MailerError(f"{provider} responded HTTP {status}: {detail}", permanent=permanent)


def _post(
    provider: str,
    url: str,
    token: str,
    body: dict[str, Any],
    transport: httpx.BaseTransport | None,
) -> httpx.Response:
    try:
        with httpx.Client(transport=transport, timeout=HTTP_TIMEOUT_S) as client:
            return client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise MailerError(
            f"{provider} could not be reached: {exc or type(exc).__name__}", permanent=False
        ) from exc


class LogMailer:
    """Writes ``<outbox>/<UTC timestamp>-<recipient>.eml`` and sends nothing."""

    name = "log"

    def __init__(
        self,
        outbox_dir: Path,
        from_name: str,
        from_address: str,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.outbox_dir = outbox_dir
        self.from_name = from_name
        self.from_address = from_address
        self._now = now

    def send(self, email: OutgoingEmail) -> SendResult:
        stamp = self._now()
        message = build_message(email, self.from_name, self.from_address, date=stamp)
        recipient = re.sub(r"[^A-Za-z0-9@._+-]", "_", email.to)
        base = f"{stamp.strftime('%Y%m%dT%H%M%S%fZ')}-{recipient}"
        try:
            self.outbox_dir.mkdir(parents=True, exist_ok=True)
            path = self.outbox_dir / f"{base}.eml"
            serial = 1
            while path.exists():
                serial += 1
                path = self.outbox_dir / f"{base}-{serial}.eml"
            path.write_bytes(message.as_bytes())
        except OSError as exc:
            raise MailerError(f"cannot write to the outbox: {exc}", permanent=False) from exc
        return SendResult(
            provider=self.name, provider_id=path.name, detail=f"written to {path}, not sent"
        )


class ResendMailer:
    name = "resend"

    def __init__(
        self,
        api_key: str,
        from_name: str,
        from_address: str,
        *,
        transport: httpx.BaseTransport | None = None,
        endpoint: str = RESEND_EMAILS_ENDPOINT,
    ) -> None:
        self._api_key = api_key
        self.sender = formataddr((from_name, from_address))
        self._transport = transport
        self.endpoint = endpoint

    def request_body(self, email: OutgoingEmail) -> dict[str, Any]:
        body: dict[str, Any] = {
            "from": self.sender,
            "to": [email.to],
            "subject": email.subject,
            "text": email.text,
        }
        if email.html:
            body["html"] = email.html
        if email.reply_to:
            body["reply_to"] = email.reply_to
        if email.headers:
            body["headers"] = dict(email.headers)
        return body

    def send(self, email: OutgoingEmail) -> SendResult:
        response = _post(
            "Resend", self.endpoint, self._api_key, self.request_body(email), self._transport
        )
        if not response.is_success:
            raise _http_failure("Resend", response.status_code, response.text)
        try:
            provider_id = response.json()["id"]
        except (ValueError, KeyError, TypeError):
            return SendResult(
                provider=self.name, detail="accepted; the answer carried no message id"
            )
        return SendResult(provider=self.name, provider_id=str(provider_id), detail="accepted")


def interpret_cloudflare_response(recipient: str, status: int, raw: str) -> SendResult:
    """Read Cloudflare's delivery envelope for one recipient. A permanent bounce and a
    recipient on Cloudflare's suppression list are permanent failures even though the API
    call itself succeeded."""
    ok = 200 <= status < 300
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        if ok:
            return SendResult(provider="cloudflare", detail="accepted; the answer was unreadable")
        raise _http_failure("Cloudflare", status, raw) from exc
    if not ok or not envelope.get("success"):
        errors = envelope.get("errors")
        reasons = ", ".join(
            f"{error.get('code')} {error.get('message')}"
            for error in (errors if isinstance(errors, list) else [])
            if isinstance(error, dict)
        )
        detail = f"Cloudflare rejected the email: {reasons or 'no reason given'}"
        if ok:
            raise MailerError(detail, permanent=False)
        raise _http_failure("Cloudflare", status, detail)
    result = envelope.get("result")
    result = result if isinstance(result, dict) else {}

    def listed(key: str) -> bool:
        values = result.get(key)
        return isinstance(values, list) and any(
            isinstance(value, str) and value.lower() == recipient.lower() for value in values
        )

    if listed("permanent_bounces"):
        raise MailerError(f"{recipient} permanently bounced", permanent=True)
    if listed("suppressed_recipients"):
        raise MailerError(f"{recipient} is on the Cloudflare suppression list", permanent=True)
    state = "delivered" if listed("delivered") else "queued" if listed("queued") else "accepted"
    message_id = result.get("message_id")
    return SendResult(
        provider="cloudflare",
        provider_id=str(message_id) if message_id else None,
        detail=state,
    )


class CloudflareMailer:
    name = "cloudflare"

    def __init__(
        self,
        account_id: str,
        api_token: str,
        from_name: str,
        from_address: str,
        *,
        transport: httpx.BaseTransport | None = None,
        base_url: str = CLOUDFLARE_API_BASE_URL,
    ) -> None:
        self.account_id = account_id
        self._api_token = api_token
        self.from_name = from_name
        self.from_address = from_address
        self._transport = transport
        self.base_url = base_url.rstrip("/")

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/accounts/{self.account_id}/email/sending/send"

    def request_body(self, email: OutgoingEmail) -> dict[str, Any]:
        sender: dict[str, str] = {"address": self.from_address}
        if self.from_name:
            sender["name"] = self.from_name
        body: dict[str, Any] = {
            "to": email.to,
            "from": sender,
            "subject": email.subject,
            "text": email.text,
        }
        if email.html:
            body["html"] = email.html
        if email.reply_to:
            body["reply_to"] = email.reply_to
        if email.headers:
            body["headers"] = dict(email.headers)
        return body

    def send(self, email: OutgoingEmail) -> SendResult:
        response = _post(
            "Cloudflare", self.endpoint, self._api_token, self.request_body(email), self._transport
        )
        return interpret_cloudflare_response(email.to, response.status_code, response.text)


class SmtpMailer:
    """SMTP submission. ``starttls`` upgrades a plain connection (port 587); without it the
    connection uses implicit TLS (port 465). Credentials never travel unencrypted."""

    name = "smtp"

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        from_name: str,
        from_address: str,
        *,
        starttls: bool = True,
        smtp_factory: Callable[[str, int, float], smtplib.SMTP] | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self._password = password
        self.from_name = from_name
        self.from_address = from_address
        self.starttls = starttls
        self._factory = smtp_factory or self._connect
        self._now = now

    def _connect(self, host: str, port: int, timeout: float) -> smtplib.SMTP:
        if self.starttls:
            return smtplib.SMTP(host, port, timeout=timeout)
        return smtplib.SMTP_SSL(host, port, timeout=timeout)

    def send(self, email: OutgoingEmail) -> SendResult:
        message = build_message(email, self.from_name, self.from_address, date=self._now())
        try:
            with self._factory(self.host, self.port, SMTP_TIMEOUT_S) as smtp:
                if self.starttls:
                    smtp.starttls()
                if self.username:
                    smtp.login(self.username, self._password)
                smtp.send_message(message, from_addr=self.from_address, to_addrs=[email.to])
        except smtplib.SMTPRecipientsRefused as exc:
            code, reply = next(iter(exc.recipients.values()), (0, b""))
            raise MailerError(
                f"{email.to} was refused: {code} {_reply_text(reply)}", permanent=code >= 500
            ) from exc
        except (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused) as exc:
            raise MailerError(
                f"the SMTP server refused the login or the sender: {exc.smtp_code} "
                f"{_reply_text(exc.smtp_error)}",
                permanent=False,
            ) from exc
        except smtplib.SMTPDataError as exc:
            raise MailerError(
                f"the SMTP server refused the message: {exc.smtp_code} "
                f"{_reply_text(exc.smtp_error)}",
                permanent=exc.smtp_code >= 500,
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailerError(f"SMTP delivery failed: {exc}", permanent=False) from exc
        return SendResult(
            provider=self.name, provider_id=message["Message-ID"], detail="accepted by the server"
        )


def _reply_text(reply: bytes | str) -> str:
    text = reply.decode("utf-8", "replace") if isinstance(reply, bytes) else str(reply)
    return " ".join(text.split())[:300]


def build_mailer(cfg: AppConfig, workspace: Workspace) -> Mailer:
    """The configured provider. Raises ConfigError naming what is missing."""
    sender, mail = cfg.sender, cfg.mail
    from_name = sender.sender_name.strip() or sender.company_name.strip()
    from_address = sender.email_from.strip()
    if mail.provider == "log":
        return LogMailer(workspace.outbox_dir, from_name, from_address)
    if not from_address:
        raise ConfigError(f"mail.provider {mail.provider!r} needs sender.email_from")
    if mail.provider == "resend":
        key = secret(mail.resend_api_key_env, "Sending through Resend")
        return ResendMailer(key, from_name, from_address)
    if mail.provider == "cloudflare":
        if not mail.cloudflare_account_id.strip():
            raise ConfigError("mail.provider 'cloudflare' needs mail.cloudflare_account_id")
        token = secret(mail.cloudflare_api_token_env, "Sending through Cloudflare")
        return CloudflareMailer(mail.cloudflare_account_id.strip(), token, from_name, from_address)
    if not mail.smtp.host.strip():
        raise ConfigError("mail.provider 'smtp' needs mail.smtp.host")
    password = secret(mail.smtp.password_env, "Sending through SMTP") if mail.smtp.username else ""
    return SmtpMailer(
        mail.smtp.host.strip(),
        mail.smtp.port,
        mail.smtp.username,
        password,
        from_name,
        from_address,
        starttls=mail.smtp.starttls,
    )
