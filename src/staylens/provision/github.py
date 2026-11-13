"""Private tour repositories through the `gh` and `git` command line tools.

Design decisions:

- No token handling here. `gh` owns the credentials; git authenticates over HTTPS by asking
  `gh auth git-credential` (every other configured helper is switched off for that command),
  so nothing secret is written to a remote URL, a config file or the registry.
- Repositories belong in the operator's personal account. An organization as the target owner
  is refused unless ``github.allow_organization`` says otherwise, and the check runs before
  any repository is read or created.
- A repository is only ever adopted when it provably belongs to the tour: its tour.json on
  the default branch carries the tour id. One more case is recognised so a run interrupted
  between "create" and the first push can resume: a repository that is still empty and whose
  description ends with the ``[tour <id>]`` marker this module wrote when creating it.
  Anything else of the same name is somebody's repository and is never touched.
- ``push_snapshot`` never clones. It builds the commit in a temporary git directory whose work
  tree is the snapshot directory itself, on top of the remote's current ``main`` (fetched at
  depth 1), so the push is a fast-forward of exactly one commit and history is kept. An
  unchanged snapshot produces no commit. Line endings are never converted and neither the
  operator's ignore rules, hooks nor commit signing take part: the commit is the directory,
  byte for byte.
- Commit messages are the caller's plain description of the change. Trailers that credit a
  co-author are refused: these commits have one author, the configured one.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from staylens.config import AppConfig
from staylens.errors import ProvisionError
from staylens.provision import CommandResult, CommandRunner, run_command, tail
from staylens.schemas.tour import TourConfig
from staylens.storage.io import write_json, write_text_atomic

STEP = "repo"
GITHUB_URL = "https://github.com"
BRANCH = "main"
REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_TRAILER_PATTERN = re.compile(r"^\s*co-authored-by\s*:", re.IGNORECASE | re.MULTILINE)
_GH_ENV = {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

GITATTRIBUTES = """\
*.jpg binary
*.jpeg binary
*.png binary
*.webp binary
*.avif binary
*.gif binary
*.ico binary
"""


@dataclass(frozen=True)
class GitHubAccount:
    login: str
    type: str  # "User" or "Organization"
    id: int


def tour_marker(tour_id: str) -> str:
    """Suffix of the description of every repository this module creates."""
    return f"[tour {tour_id}]"


def write_snapshot(config: TourConfig, media_dir: Path, out_dir: Path, *, live_url: str) -> Path:
    """Write the repository content of a tour into ``out_dir`` (replacing what is there):
    tour.json without the owner block, media/, README.md and .gitattributes."""
    if not media_dir.is_dir():
        raise ProvisionError(STEP, f"media directory {media_dir} does not exist", retryable=False)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    write_json(out_dir / "tour.json", config.model_dump(mode="json", exclude={"owner"}))
    shutil.copytree(media_dir, out_dir / "media")
    write_text_atomic(out_dir / ".gitattributes", GITATTRIBUTES)
    write_text_atomic(out_dir / "README.md", _readme(config, live_url))
    return out_dir


def _readme(config: TourConfig, live_url: str) -> str:
    return f"""\
# {config.title}

Source of the virtual tour published at <{live_url}>.

This repository is the complete, self-contained order behind that site. It is written by the
StayLens provisioner; every commit is one snapshot of the tour as it was published.

- `tour.json`: the tour configuration (scenes, links between them, hotspots, branding and
  contact details). Scene sources and the logo are paths relative to `media/`.
- `media/`: the source images of the scenes and the logo, as delivered.

## Rebuilding the site

The site is static and is generated from these two inputs alone:

1. Check out this repository.
2. Load `tour.json` as a StayLens `TourConfig` and run the site builder
   (`staylens.tour.build.build_site`) with `media/` as the media root. It reprojects the
   images, writes the viewer and produces a directory with `index.html` and `tour.json`.
3. Publish that directory as `sites/{config.slug}/` in the edge Worker's deploy directory and
   deploy the Worker.

Tour id: `{config.id}`
"""


class GitHubHost:
    def __init__(
        self,
        cfg: AppConfig,
        runner: CommandRunner = run_command,
        *,
        remote_base: str = GITHUB_URL,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self._remote_base = remote_base.rstrip("/")
        self._account: GitHubAccount | None = None
        self._owner: str | None = None

    # ------------------------------------------------------------ gh

    def _gh(self, *args: str) -> CommandResult:
        return self._run([self.cfg.tools.gh, *args], None, _GH_ENV)

    def _gh_json(self, what: str, *args: str) -> Any:
        result = self._gh(*args)
        if result.code != 0:
            signed_out = "gh auth login" in result.output
            raise ProvisionError(
                STEP, f"{what} failed: {tail(result.output, 5)}", retryable=not signed_out
            )
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise ProvisionError(STEP, f"{what} returned unreadable JSON") from exc

    @staticmethod
    def _is_status(result: CommandResult, status: int) -> bool:
        return result.code != 0 and f"HTTP {status}" in result.output

    def account(self) -> GitHubAccount:
        """The account `gh` is signed in to."""
        if self._account is None:
            data = self._gh_json("reading the signed-in GitHub account", "api", "user")
            try:
                self._account = GitHubAccount(
                    login=str(data["login"]), type=str(data["type"]), id=int(data["id"])
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ProvisionError(STEP, "`gh api user` did not describe an account") from exc
        return self._account

    def owner(self) -> str:
        """The account that holds the tour repositories. Refuses organizations (unless
        allowed) and user accounts other than the signed-in one."""
        if self._owner is not None:
            return self._owner
        account = self.account()
        configured = self.cfg.github.owner.strip()
        if not configured or configured.lower() == account.login.lower():
            owner, owner_type = account.login, account.type
        else:
            data = self._gh_json(
                f"reading the GitHub account {configured}", "api", f"users/{configured}"
            )
            owner, owner_type = str(data.get("login", configured)), str(data.get("type", ""))
            if owner_type == "User":
                raise ProvisionError(
                    STEP,
                    f"github.owner is the user account {owner}, but gh is signed in as "
                    f"{account.login}: repositories can only be created in your own account",
                    retryable=False,
                )
        if owner_type == "Organization" and not self.cfg.github.allow_organization:
            raise ProvisionError(
                STEP,
                f"{owner} is an organization; tour repositories belong in the personal "
                "account (set github.allow_organization to use it anyway)",
                retryable=False,
            )
        if owner_type not in ("User", "Organization"):
            raise ProvisionError(
                STEP, f"{owner} has the unsupported account type {owner_type!r}", retryable=False
            )
        self._owner = owner
        return owner

    # ------------------------------------------------------------ repositories

    def full_name(self, name: str) -> str:
        if not REPO_NAME_PATTERN.fullmatch(name) or name in (".", ".."):
            raise ProvisionError(STEP, f"{name!r} is not a repository name", retryable=False)
        return f"{self.owner()}/{name}"

    def remote_url(self, name: str) -> str:
        return f"{self._remote_base}/{self.full_name(name)}.git"

    def ensure_repo(self, name: str, description: str, tour_id: str) -> str:
        """Create the tour's repository, or adopt the existing one when it carries this
        tour id. Returns ``owner/name``. A repository of that name that belongs to
        something else is a non-retryable ProvisionError."""
        full = self.full_name(name)
        visibility = "private" if self.cfg.github.private else "public"
        view = self._gh("api", f"repos/{full}")
        if self._is_status(view, 404):
            created = self._gh(
                "repo",
                "create",
                full,
                f"--{visibility}",
                "--description",
                f"{description.strip()} {tour_marker(tour_id)}".strip(),
            )
            if created.code != 0:
                raise ProvisionError(STEP, f"creating {full} failed: {tail(created.output, 5)}")
            return full
        if view.code != 0:
            raise ProvisionError(STEP, f"reading {full} failed: {tail(view.output, 5)}")
        try:
            repo = json.loads(view.stdout)
            is_private = bool(repo["private"])
            existing_description = str(repo.get("description") or "")
        except (ValueError, KeyError, TypeError) as exc:
            raise ProvisionError(STEP, f"reading {full} returned unreadable JSON") from exc

        if not self._belongs_to(full, tour_id, existing_description):
            raise ProvisionError(
                STEP,
                f"{full} already exists and does not belong to tour {tour_id}; it is left "
                "untouched. Rename or remove it, or choose another slug",
                retryable=False,
            )
        if self.cfg.github.private and not is_private:
            raise ProvisionError(
                STEP,
                f"{full} belongs to this tour but is public; make it private before the "
                "owner's media is pushed to it",
                retryable=False,
            )
        return full

    def _belongs_to(self, full: str, tour_id: str, description: str) -> bool:
        manifest = self._gh(
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/{full}/contents/tour.json",
        )
        if manifest.code == 0:
            try:
                data = json.loads(manifest.stdout)
            except ValueError:
                return False
            return isinstance(data, dict) and data.get("id") == tour_id
        if not self._is_status(manifest, 404):
            raise ProvisionError(
                STEP, f"reading tour.json of {full} failed: {tail(manifest.output, 5)}"
            )
        if not description.rstrip().endswith(tour_marker(tour_id)):
            return False
        commits = self._gh("api", f"repos/{full}/commits?per_page=1")
        if commits.code != 0 and not self._is_status(commits, 409):
            raise ProvisionError(
                STEP, f"reading the commits of {full} failed: {tail(commits.output, 5)}"
            )
        return self._is_status(commits, 409)  # 409 = "Git Repository is empty"

    # ------------------------------------------------------------ git

    def author(self) -> tuple[str, str]:
        account = self.account()
        name = self.cfg.github.author_name.strip() or account.login
        email = (
            self.cfg.github.author_email.strip()
            or f"{account.id}+{account.login}@users.noreply.github.com"
        )
        return name, email

    def _credential_args(self) -> list[str]:
        gh = self.cfg.tools.gh
        helper = gh if gh == "gh" else '"' + gh.replace("\\", "/") + '"'
        return [
            "-c",
            "credential.helper=",
            "-c",
            f"credential.helper=!{helper} auth git-credential",
        ]

    def _git(
        self,
        what: str,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        ok: tuple[int, ...] = (0,),
    ) -> CommandResult:
        result = self._run([self.cfg.tools.git, *args], cwd, {**_GIT_ENV, **(env or {})})
        if result.code not in ok:
            raise ProvisionError(STEP, f"git {what} failed: {tail(result.output, 8)}")
        return result

    def push_snapshot(self, name: str, files_dir: Path, message: str) -> str:
        """Make ``main`` of the repository equal to ``files_dir`` with one new commit on top
        of its current head. Returns the sha of the head afterwards (the existing head when
        the content is already identical)."""
        url = self.remote_url(name)
        message = message.strip()
        if not message:
            raise ProvisionError(STEP, "a commit needs a message", retryable=False)
        if _TRAILER_PATTERN.search(message):
            raise ProvisionError(
                STEP, "commit messages must not carry co-author trailers", retryable=False
            )
        if not files_dir.is_dir() or not any(files_dir.iterdir()):
            raise ProvisionError(STEP, f"nothing to commit in {files_dir}", retryable=False)
        author_name, author_email = self.author()
        work_tree = files_dir.resolve()
        auth = self._credential_args()
        ref = f"refs/heads/{BRANCH}"

        with tempfile.TemporaryDirectory(prefix="staylens-git-") as tmp:
            local = [
                "--git-dir", str(Path(tmp) / "snapshot.git"),
                "--work-tree", str(work_tree),
                "-c", "core.autocrlf=false",
                "-c", "core.safecrlf=false",
                "-c", "core.longpaths=true",
                "-c", "core.fileMode=false",
                "-c", f"core.hooksPath={Path(tmp) / 'no-hooks'}",
                "-c", "commit.gpgsign=false",
                "-c", f"user.name={author_name}",
                "-c", f"user.email={author_email}",
            ]  # fmt: skip
            self._git(
                "init", [*local, "init", "--quiet", f"--initial-branch={BRANCH}"], cwd=work_tree
            )
            remote_head = self._git(
                "ls-remote", [*auth, "ls-remote", url, ref], cwd=work_tree
            ).stdout.split()
            parent = remote_head[0] if remote_head else None
            if parent is not None:
                self._git(
                    "fetch",
                    [*local, *auth, "fetch", "--quiet", "--depth", "1", url, ref],
                    cwd=work_tree,
                )
                self._git("update-ref", [*local, "update-ref", ref, "FETCH_HEAD"], cwd=work_tree)
            # --force: the operator's global ignore rules must not drop files from the snapshot.
            self._git("add", [*local, "add", "--all", "--force", "."], cwd=work_tree)
            if parent is not None:
                diff = self._git(
                    "diff",
                    [*local, "diff", "--cached", "--quiet", "HEAD"],
                    cwd=work_tree,
                    ok=(0, 1),
                )
                if diff.code == 0:
                    return parent
            self._git(
                "commit",
                [*local, "commit", "--quiet", "--no-verify", "--cleanup=verbatim", "-m", message],
                cwd=work_tree,
                env={
                    "GIT_AUTHOR_NAME": author_name,
                    "GIT_AUTHOR_EMAIL": author_email,
                    "GIT_COMMITTER_NAME": author_name,
                    "GIT_COMMITTER_EMAIL": author_email,
                },
            )
            sha = self._git(
                "rev-parse", [*local, "rev-parse", "HEAD"], cwd=work_tree
            ).stdout.strip()
            self._git("push", [*local, *auth, "push", "--quiet", url, f"HEAD:{ref}"], cwd=work_tree)
        return sha
