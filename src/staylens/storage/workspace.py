"""Workspace layout. Everything the tool produces lives under one directory:

<workspace>/
  staylens.db                  leads, contacts, messages, suppressions, tours, LLM cache
  raw/<source>/                captured API/HTML snapshots (debugging, test fixtures)
  leads/<lead>/photos/         downloaded photos
  leads/<lead>/video/          storyboard and rendered videos
  leads/<lead>/tour/           preview tour site
  previews/<token>/            preview landing pages as published
  tours/<slug>/                purchased tours: config, media, built site, git working copy
  edge/                        Cloudflare Worker deploy directory (sites/ = static assets)
  outbox/                      .eml files written by the log mailer
  reasoning/                   working directory of the agent CLI
  reports/                     review.html
"""

from __future__ import annotations

from pathlib import Path

from staylens.schemas.leads import lead_dir_name


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root

    def ensure(self) -> Workspace:
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    @property
    def db_path(self) -> Path:
        return self.root / "staylens.db"

    def raw_dir(self, source: str) -> Path:
        return self.root / "raw" / source

    def lead_dir(self, lead_id: str) -> Path:
        return self.root / "leads" / lead_dir_name(lead_id)

    def preview_dir(self, token: str) -> Path:
        return self.root / "previews" / token

    def tour_dir(self, slug: str) -> Path:
        return self.root / "tours" / slug

    @property
    def edge_dir(self) -> Path:
        return self.root / "edge"

    @property
    def edge_sites_dir(self) -> Path:
        return self.edge_dir / "sites"

    @property
    def outbox_dir(self) -> Path:
        return self.root / "outbox"

    @property
    def reasoning_dir(self) -> Path:
        return self.root / "reasoning"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    @property
    def browser_profile_dir(self) -> Path:
        return self.root / "browser-profile"
