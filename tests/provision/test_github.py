from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig
from staylens.errors import ProvisionError
from staylens.provision import CommandResult, run_command
from staylens.provision.github import GitHubHost, tour_marker, write_snapshot
from staylens.schemas.tour import TourConfig

ConfigFactory = Callable[..., AppConfig]
TourFactory = Callable[..., TourConfig]

TOUR_ID = "5f0c2f0e-6c1b-4d0a-9d55-0d6e1f3a7b21"
OTHER_ID = "11111111-2222-4333-8444-555555555555"
USER = {"login": "riandra", "type": "User", "id": 4242}
NOT_FOUND = CommandResult(1, '{"message":"Not Found"}', "gh: Not Found (HTTP 404)")
EMPTY_REPO = CommandResult(1, "", "gh: Git Repository is empty. (HTTP 409)")


def ok(payload: Any) -> CommandResult:
    return CommandResult(0, payload if isinstance(payload, str) else json.dumps(payload), "")


class FakeGh:
    """Answers `gh` from a table keyed by the API path (or "repo create"); `git` runs for
    real, so pushes go to the local bare repositories the tests set up."""

    def __init__(self, responses: dict[str, CommandResult]) -> None:
        self.responses = {"user": ok(USER), **responses}
        self.gh_calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], cwd: Path | None, env: Mapping[str, str] | None
    ) -> CommandResult:
        if argv[0] != "gh":
            return run_command(argv, cwd, env)
        args = list(argv[1:])
        self.gh_calls.append(args)
        key = "repo create" if args[:2] == ["repo", "create"] else args[-1]
        if key not in self.responses:
            raise AssertionError(f"unexpected gh call: {args}")
        return self.responses[key]

    @property
    def created(self) -> list[list[str]]:
        return [call for call in self.gh_calls if call[:2] == ["repo", "create"]]


def repo_json(*, private: bool = True, description: str = "") -> CommandResult:
    return ok({"private": private, "description": description, "default_branch": "main"})


# ------------------------------------------------------------ account and owner


def test_account_reports_login_type_and_id(make_cfg: ConfigFactory) -> None:
    account = GitHubHost(make_cfg(), FakeGh({})).account()

    assert (account.login, account.type, account.id) == ("riandra", "User", 4242)


def test_signed_out_gh_is_not_retried(make_cfg: ConfigFactory) -> None:
    gh = FakeGh(
        {"user": CommandResult(4, "", "To get started with GitHub CLI, run: gh auth login")}
    )

    with pytest.raises(ProvisionError) as caught:
        GitHubHost(make_cfg(), gh).account()
    assert caught.value.retryable is False


def test_an_organization_owner_is_refused_before_anything_is_created(
    make_cfg: ConfigFactory,
) -> None:
    gh = FakeGh({"users/acme-studio": ok({"login": "acme-studio", "type": "Organization"})})
    host = GitHubHost(make_cfg(github={"owner": "acme-studio"}), gh)

    with pytest.raises(ProvisionError, match="organization") as caught:
        host.ensure_repo("staylens-tour-villa-sol", "Villa Sol", TOUR_ID)
    assert caught.value.retryable is False
    assert gh.created == []
    with pytest.raises(ProvisionError, match="organization"):
        host.push_snapshot("staylens-tour-villa-sol", Path("unused"), "Publish")


def test_a_login_that_is_itself_an_organization_is_refused(make_cfg: ConfigFactory) -> None:
    gh = FakeGh({"user": ok({"login": "acme-studio", "type": "Organization", "id": 7})})

    with pytest.raises(ProvisionError, match="organization"):
        GitHubHost(make_cfg(), gh).ensure_repo("staylens-tour-villa-sol", "Villa Sol", TOUR_ID)
    assert gh.created == []


def test_an_organization_is_used_when_explicitly_allowed(make_cfg: ConfigFactory) -> None:
    gh = FakeGh(
        {
            "users/acme-studio": ok({"login": "acme-studio", "type": "Organization"}),
            "repos/acme-studio/staylens-tour-villa-sol": NOT_FOUND,
            "repo create": ok(""),
        }
    )
    cfg = make_cfg(github={"owner": "acme-studio", "allow_organization": True})

    full_name = GitHubHost(cfg, gh).ensure_repo("staylens-tour-villa-sol", "Villa Sol", TOUR_ID)

    assert full_name == "acme-studio/staylens-tour-villa-sol"


def test_another_users_account_cannot_be_the_owner(make_cfg: ConfigFactory) -> None:
    gh = FakeGh({"users/someone-else": ok({"login": "someone-else", "type": "User"})})

    with pytest.raises(ProvisionError, match="someone-else") as caught:
        GitHubHost(make_cfg(github={"owner": "someone-else"}), gh).owner()
    assert caught.value.retryable is False


def test_owner_matching_the_login_in_another_case_is_the_personal_account(
    make_cfg: ConfigFactory,
) -> None:
    assert GitHubHost(make_cfg(github={"owner": "Riandra"}), FakeGh({})).owner() == "riandra"


# ------------------------------------------------------------ ensure_repo


def test_an_absent_repository_is_created_private_in_the_personal_account(
    make_cfg: ConfigFactory,
) -> None:
    gh = FakeGh({"repos/riandra/staylens-tour-villa-sol": NOT_FOUND, "repo create": ok("")})

    full_name = GitHubHost(make_cfg(), gh).ensure_repo(
        "staylens-tour-villa-sol", "Virtual tour: Villa Sol", TOUR_ID
    )

    assert full_name == "riandra/staylens-tour-villa-sol"
    assert gh.created == [
        [
            "repo",
            "create",
            "riandra/staylens-tour-villa-sol",
            "--private",
            "--description",
            f"Virtual tour: Villa Sol [tour {TOUR_ID}]",
        ]
    ]


def test_a_repository_carrying_this_tour_id_is_adopted(make_cfg: ConfigFactory) -> None:
    gh = FakeGh(
        {
            "repos/riandra/staylens-tour-villa-sol": repo_json(),
            "repos/riandra/staylens-tour-villa-sol/contents/tour.json": ok(
                {"id": TOUR_ID, "slug": "villa-sol"}
            ),
        }
    )

    full_name = GitHubHost(make_cfg(), gh).ensure_repo("staylens-tour-villa-sol", "x", TOUR_ID)

    assert full_name == "riandra/staylens-tour-villa-sol"
    assert gh.created == []


@pytest.mark.parametrize(
    "responses",
    [
        pytest.param({"contents/tour.json": ok({"id": OTHER_ID})}, id="tour.json of another tour"),
        pytest.param({"contents/tour.json": ok("not json at all")}, id="unreadable tour.json"),
        pytest.param({"contents/tour.json": ok(["id", TOUR_ID])}, id="tour.json is not an object"),
        pytest.param({"contents/tour.json": NOT_FOUND}, id="no tour.json, foreign description"),
        pytest.param(
            {
                "contents/tour.json": NOT_FOUND,
                "description": f"Virtual tour {tour_marker(TOUR_ID)}",
                "commits?per_page=1": ok([{"sha": "abc"}]),
            },
            id="our marker but already has commits",
        ),
        pytest.param(
            {
                "contents/tour.json": NOT_FOUND,
                "description": f"Virtual tour {tour_marker(OTHER_ID)}",
                "commits?per_page=1": EMPTY_REPO,
            },
            id="empty with another tour's marker",
        ),
    ],
)
def test_a_foreign_repository_of_that_name_is_never_adopted(
    responses: dict[str, Any], make_cfg: ConfigFactory
) -> None:
    base = "repos/riandra/staylens-tour-villa-sol"
    table = {base: repo_json(description=responses.pop("description", "My holiday photos"))}
    table.update({f"{base}/{path}": result for path, result in responses.items()})
    gh = FakeGh(table)

    with pytest.raises(ProvisionError, match="does not belong to tour") as caught:
        GitHubHost(make_cfg(), gh).ensure_repo("staylens-tour-villa-sol", "x", TOUR_ID)
    assert caught.value.step == "repo"
    assert caught.value.retryable is False
    assert gh.created == []


def test_an_empty_repository_created_for_this_tour_is_adopted(make_cfg: ConfigFactory) -> None:
    base = "repos/riandra/staylens-tour-villa-sol"
    gh = FakeGh(
        {
            base: repo_json(description=f"Virtual tour: Villa Sol {tour_marker(TOUR_ID)}"),
            f"{base}/contents/tour.json": NOT_FOUND,
            f"{base}/commits?per_page=1": EMPTY_REPO,
        }
    )

    assert GitHubHost(make_cfg(), gh).ensure_repo("staylens-tour-villa-sol", "x", TOUR_ID) == (
        "riandra/staylens-tour-villa-sol"
    )


def test_a_public_repository_of_this_tour_is_refused(make_cfg: ConfigFactory) -> None:
    base = "repos/riandra/staylens-tour-villa-sol"
    gh = FakeGh({base: repo_json(private=False), f"{base}/contents/tour.json": ok({"id": TOUR_ID})})

    with pytest.raises(ProvisionError, match="public") as caught:
        GitHubHost(make_cfg(), gh).ensure_repo("staylens-tour-villa-sol", "x", TOUR_ID)
    assert caught.value.retryable is False


@pytest.mark.parametrize(
    "responses",
    [
        {
            "repos/riandra/staylens-tour-villa-sol": CommandResult(
                1, "", "gh: Bad Gateway (HTTP 502)"
            )
        },
        {
            "repos/riandra/staylens-tour-villa-sol": NOT_FOUND,
            "repo create": CommandResult(1, "", "error connecting to api.github.com"),
        },
    ],
)
def test_github_outages_are_retryable(
    responses: dict[str, CommandResult], make_cfg: ConfigFactory
) -> None:
    with pytest.raises(ProvisionError) as caught:
        GitHubHost(make_cfg(), FakeGh(responses)).ensure_repo(
            "staylens-tour-villa-sol", "x", TOUR_ID
        )
    assert caught.value.retryable is True


@pytest.mark.parametrize("name", ["", "has space", "owner/name", "..", "a" * 101, "x;rm"])
def test_repository_names_are_validated(name: str, make_cfg: ConfigFactory) -> None:
    with pytest.raises(ProvisionError) as caught:
        GitHubHost(make_cfg(), FakeGh({})).ensure_repo(name, "x", TOUR_ID)
    assert caught.value.retryable is False


# ------------------------------------------------------------ push_snapshot


def git(git_dir: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--git-dir", str(git_dir), *args], check=True, capture_output=True
    ).stdout


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    """An empty bare repository where https://github.com/riandra/tour-repo.git would be."""
    path = tmp_path / "remotes" / "riandra" / "tour-repo.git"
    path.mkdir(parents=True)
    git(path, "init", "--quiet", "--bare", "--initial-branch=trunk")
    return path


@pytest.fixture
def host(bare: Path, make_cfg: ConfigFactory) -> GitHubHost:
    return GitHubHost(make_cfg(), FakeGh({}), remote_base=str(bare.parents[1]))


def tree(bare: Path) -> dict[str, bytes]:
    names = git(bare, "ls-tree", "-r", "--name-only", "main").decode().split()
    return {name: git(bare, "show", f"main:{name}") for name in names}


def commits(bare: Path) -> list[str]:
    return git(bare, "rev-list", "main").decode().split()


def write_files(root: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


FIRST = {
    "tour.json": b'{\n  "id": "x"\n}\n',
    "README.md": b"# Villa Sol\r\nCRLF stays CRLF\r\n",
    ".gitattributes": b"*.jpg binary\n",
    "media/scenes/pool.jpg": b"\xff\xd8\xff\xe0\r\n\x00binary\r\n",
    "media/scenes/old-room.jpg": b"\xff\xd8\xff\xe0old",
}
SECOND = {
    "tour.json": b'{\n  "id": "x",\n  "title": "changed"\n}\n',
    "README.md": FIRST["README.md"],
    ".gitattributes": FIRST[".gitattributes"],
    "media/scenes/pool.jpg": FIRST["media/scenes/pool.jpg"],
    "media/scenes/new-room.jpg": b"\xff\xd8\xff\xe0new",
}


def test_first_push_leaves_exactly_the_snapshot_in_one_commit(
    host: GitHubHost, bare: Path, tmp_path: Path
) -> None:
    files_dir = write_files(tmp_path / "snapshot", FIRST)

    sha = host.push_snapshot("tour-repo", files_dir, "Publish tour villa-sol")

    assert tree(bare) == FIRST
    assert commits(bare) == [sha]
    assert not (files_dir / ".git").exists()


def test_commit_carries_the_default_author_and_only_the_given_message(
    host: GitHubHost, bare: Path, tmp_path: Path
) -> None:
    host.push_snapshot("tour-repo", write_files(tmp_path / "snapshot", FIRST), "Publish tour")

    author, committer, message = (
        git(bare, "log", "-1", "--format=%an <%ae>%x00%cn <%ce>%x00%B", "main").decode().split("\0")
    )
    assert author == "riandra <4242+riandra@users.noreply.github.com>"
    assert committer == author
    assert message.strip() == "Publish tour"


def test_commit_carries_the_configured_author(
    bare: Path, tmp_path: Path, make_cfg: ConfigFactory
) -> None:
    cfg = make_cfg(github={"author_name": "Studio Sol", "author_email": "studio@sol.example"})
    host = GitHubHost(cfg, FakeGh({}), remote_base=str(bare.parents[1]))

    host.push_snapshot("tour-repo", write_files(tmp_path / "snapshot", FIRST), "Publish tour")

    identity = git(bare, "log", "-1", "--format=%an <%ae> / %cn <%ce>", "main").decode().strip()
    assert identity == "Studio Sol <studio@sol.example> / Studio Sol <studio@sol.example>"


def test_a_later_push_adds_one_commit_and_mirrors_removals(
    host: GitHubHost, bare: Path, tmp_path: Path
) -> None:
    first = host.push_snapshot("tour-repo", write_files(tmp_path / "one", FIRST), "Publish tour")

    second = host.push_snapshot("tour-repo", write_files(tmp_path / "two", SECOND), "Update tour")

    assert tree(bare) == SECOND
    assert commits(bare) == [second, first]


def test_pushing_an_identical_snapshot_adds_no_commit(
    host: GitHubHost, bare: Path, tmp_path: Path
) -> None:
    first = host.push_snapshot("tour-repo", write_files(tmp_path / "one", FIRST), "Publish tour")

    again = host.push_snapshot("tour-repo", write_files(tmp_path / "two", FIRST), "Publish tour")

    assert again == first
    assert commits(bare) == [first]


@pytest.mark.parametrize(
    "message",
    [
        "Publish tour\n\nCo-authored-by: Someone <someone@example.com>",
        "co-authored-by: x <y@z>",
        " ",
    ],
)
def test_messages_with_co_author_trailers_or_no_text_are_refused(
    message: str, host: GitHubHost, bare: Path, tmp_path: Path
) -> None:
    with pytest.raises(ProvisionError) as caught:
        host.push_snapshot("tour-repo", write_files(tmp_path / "snapshot", FIRST), message)
    assert caught.value.retryable is False
    assert git(bare, "for-each-ref").strip() == b""


def test_an_empty_snapshot_is_refused(host: GitHubHost, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    with pytest.raises(ProvisionError, match="nothing to commit") as caught:
        host.push_snapshot("tour-repo", tmp_path / "empty", "Publish tour")
    assert caught.value.retryable is False


def test_an_unreachable_remote_is_retryable(tmp_path: Path, make_cfg: ConfigFactory) -> None:
    host = GitHubHost(make_cfg(), FakeGh({}), remote_base=str(tmp_path / "nowhere"))

    with pytest.raises(ProvisionError, match="git ls-remote failed") as caught:
        host.push_snapshot("tour-repo", write_files(tmp_path / "snapshot", FIRST), "Publish tour")
    assert caught.value.retryable is True


def test_git_authenticates_through_gh_only(tmp_path: Path, make_cfg: ConfigFactory) -> None:
    seen: list[list[str]] = []

    def runner(
        argv: Sequence[str], cwd: Path | None, env: Mapping[str, str] | None
    ) -> CommandResult:
        if argv[0] == "gh":
            return ok(USER)
        seen.append(list(argv))
        return CommandResult(128, "", "fatal: stop here") if "ls-remote" in argv else ok("")

    host = GitHubHost(make_cfg(), runner)
    with pytest.raises(ProvisionError):
        host.push_snapshot("tour-repo", write_files(tmp_path / "snapshot", FIRST), "Publish tour")

    remote_call = next(call for call in seen if "ls-remote" in call)
    helpers = [arg for arg in remote_call if arg.startswith("credential.helper=")]
    assert helpers == ["credential.helper=", "credential.helper=!gh auth git-credential"]
    assert "https://github.com/riandra/tour-repo.git" in remote_call
    assert not any("@" in arg and arg.startswith("https://") for arg in remote_call)


# ------------------------------------------------------------ repository content


def test_snapshot_holds_config_without_owner_media_readme_and_gitattributes(
    tmp_path: Path, make_tour: TourFactory
) -> None:
    config = make_tour(
        id=TOUR_ID,
        owner={"name": "Maya Owner", "email": "maya@villa-sol.example"},
        scenes=[{"id": "pool", "title": "Pool", "source": "scenes/pool.jpg"}],
        branding={"logo": "logo.png"},
    )
    media = write_files(
        tmp_path / "media", {"scenes/pool.jpg": b"\xff\xd8\xffpool", "logo.png": b"\x89PNG"}
    )
    stale = write_files(tmp_path / "repo", {"media/scenes/removed.jpg": b"old"})

    out = write_snapshot(config, media, stale, live_url="https://villa-sol.example.com/")

    files = {path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()}
    assert files == {
        "tour.json", "README.md", ".gitattributes", "media/scenes/pool.jpg", "media/logo.png",
    }  # fmt: skip
    stored = json.loads((out / "tour.json").read_text(encoding="utf-8"))
    assert "owner" not in stored
    assert "maya" not in (out / "tour.json").read_text(encoding="utf-8").lower()
    assert TourConfig.model_validate(stored) == config.model_copy(update={"owner": None})
    assert (out / "media/scenes/pool.jpg").read_bytes() == b"\xff\xd8\xffpool"
    attributes = (out / ".gitattributes").read_text(encoding="utf-8").split("\n")
    assert {"*.jpg binary", "*.jpeg binary", "*.png binary", "*.webp binary"} <= set(attributes)
    readme = (out / "README.md").read_text(encoding="utf-8")
    assert "https://villa-sol.example.com/" in readme
    assert "maya" not in readme.lower()
