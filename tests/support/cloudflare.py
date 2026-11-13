"""Stand-ins for what a deploy asks Cloudflare: `wrangler whoami` and the zones API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from staylens.provision import CommandResult

ACCOUNT_ID = "0123456789abcdef0123456789abcdef"
OAUTH_TOKEN = "oauth-test"

_WHOAMI = """\
 ⛅️ wrangler 4.162.0
Getting User settings...
👋 You are logged in with an OAuth Token, associated with the email {email}.
🔐 Credentials are stored in: {credentials}
┌──────────────────────────┬──────────────────────────────────┐
│ Account Name             │ Account ID                       │
├──────────────────────────┼──────────────────────────────────┤
│ Owner's Account          │ {account_id} │
└──────────────────────────┴──────────────────────────────────┘
"""
SIGNED_OUT = CommandResult(
    0, "Getting User settings...\nYou are not authenticated. Please run `wrangler login`.", ""
)


def whoami_result(
    cwd: Path, *, email: str = "owner@example.com", account_id: str = ACCOUNT_ID
) -> CommandResult:
    """What `wrangler whoami` prints for a signed-in user whose credentials file is in ``cwd``."""
    credentials = cwd / "wrangler-credentials.toml"
    credentials.write_text(f'oauth_token = "{OAUTH_TOKEN}"\n', encoding="utf-8")
    text = _WHOAMI.format(email=email, credentials=credentials, account_id=account_id)
    return CommandResult(0, text, "")


class ZonesApi:
    """GET /zones?name=...: the zones in ``zones`` belong to ``account_id``."""

    def __init__(
        self,
        *zones: str,
        account_id: str = ACCOUNT_ID,
        tokens: tuple[str, ...] = (OAUTH_TOKEN,),
        zone_status: str = "active",
        http_status: int = 200,
        unreachable: bool = False,
    ) -> None:
        self.zones = set(zones or ("example.com",))
        self.account_id = account_id
        self.tokens = set(tokens)
        self.zone_status = zone_status
        self.http_status = http_status
        self.unreachable = unreachable
        self.asked: list[str] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        name = request.url.params["name"]
        self.asked.append(name)
        if request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.tokens:
            return httpx.Response(403, json={"success": False, "result": None})
        if self.http_status != 200:
            return httpx.Response(self.http_status, json={"success": False, "result": None})
        result: list[dict[str, Any]] = []
        if name in self.zones:
            result.append(
                {
                    "id": f"zone-{name}",
                    "name": name,
                    "status": self.zone_status,
                    "account": {"id": self.account_id, "name": "Owner's Account"},
                }
            )
        return httpx.Response(200, json={"success": True, "result": result})
