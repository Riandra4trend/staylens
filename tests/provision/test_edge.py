from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from staylens.config import AppConfig
from staylens.errors import ConfigError, ProvisionError
from staylens.provision import CommandResult, child_environment
from staylens.provision.edge import MAX_ASSET_BYTES, EdgeHost
from staylens.schemas.leads import PreviewRecord
from staylens.storage.workspace import Workspace
from support.cloudflare import ACCOUNT_ID, SIGNED_OUT, ZonesApi, whoami_result

ConfigFactory = Callable[..., AppConfig]
SiteFactory = Callable[..., Path]
TOKEN = "Ab3_dE-9xYz0"


class Dns:
    """A DNS-over-HTTPS stand-in: the hosts in ``resolving`` have an A record."""

    def __init__(self, *resolving: str, broken: bool = False) -> None:
        self.resolving = set(resolving)
        self.broken = broken
        self.asked: list[str] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        name = request.url.params["name"]
        self.asked.append(name)
        if self.broken:
            return httpx.Response(502)
        if name in self.resolving:
            return httpx.Response(200, json={"Status": 0, "Answer": [{"data": "192.0.2.1"}]})
        return httpx.Response(200, json={"Status": 3})


class Tools:
    """npm and wrangler stand-ins. `npm ci` installs a wrangler package marker."""

    def __init__(self, deploy: CommandResult | None = None) -> None:
        self.deploy_result = deploy or CommandResult(0, "Deployed staylens-edge triggers", "")
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, argv: Any, cwd: Path | None, env: Any) -> CommandResult:
        call = list(argv)
        self.calls.append((call, cwd))
        if call[:2] == ["npm", "ci"]:
            assert cwd is not None
            marker = cwd / "node_modules" / "wrangler" / "package.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("{}", encoding="utf-8")
            return CommandResult(0, "added 69 packages", "")
        if call[0] == "npx" and call[-1] == "whoami":
            assert cwd is not None
            return whoami_result(cwd)
        if call[0] == "npx":
            return self.deploy_result
        raise AssertionError(f"unexpected command {call}")

    @property
    def installs(self) -> int:
        return sum(1 for call, _ in self.calls if call[:2] == ["npm", "ci"])

    @property
    def deploys(self) -> list[tuple[list[str], Path | None]]:
        return [(call, cwd) for call, cwd in self.calls if call[-2:] == ["wrangler", "deploy"]]


@pytest.fixture
def tools() -> Tools:
    return Tools()


def edge_host(
    cfg: AppConfig,
    workspace: Workspace,
    tools: Any,
    source: Path,
    dns: Dns | None = None,
    zones: ZonesApi | None = None,
) -> EdgeHost:
    return EdgeHost(
        cfg,
        workspace,
        tools,
        dns_client=(dns or Dns()).client,
        api_client=(zones or ZonesApi()).client,
        source_dir=source,
    )


def site_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def preview(token: str, expires_at: datetime) -> PreviewRecord:
    return PreviewRecord(
        lead_id=f"agoda:{token}",
        token=token,
        url=f"https://view.example.com/{token}/",
        expires_at=expires_at,
    )


# ------------------------------------------------------------ wrangler.jsonc


def test_custom_domain_config_lists_one_route_per_live_host_plus_previews(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    path = host.prepare(["villa-sol.example.com", "Casa-Luna.Example.com", "villa-sol.example.com"])

    assert path == workspace.edge_dir / "wrangler.jsonc"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["routes"] == [
        {"pattern": "view.example.com", "custom_domain": True},
        {"pattern": "casa-luna.example.com", "custom_domain": True},
        {"pattern": "villa-sol.example.com", "custom_domain": True},
    ]
    assert config["name"] == "staylens-edge"
    assert config["main"] == "src/index.ts"
    assert config["workers_dev"] is False
    assert config["assets"] == {
        "directory": "./sites",
        "binding": "ASSETS",
        "run_worker_first": True,
        "html_handling": "none",
        "not_found_handling": "none",
    }
    assert config["vars"] == {
        "BASE_DOMAIN": "example.com",
        "PREVIEWS_HOST": "view.example.com",
        "PASSTHROUGH": "false",
    }
    assert len(config["compatibility_date"]) == 10
    assert "account_id" not in config


def test_wildcard_config_is_one_zone_route_and_attaches_no_custom_domain(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    cfg = make_cfg(
        hosting={
            "mode": "wildcard",
            "previews_label": "look",
            "worker_name": "tours-edge",
            "account_id": "0123456789abcdef",
        }
    )

    host = edge_host(cfg, workspace, tools, worker_source)
    path = host.prepare(["villa-sol.example.com"])

    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["routes"] == [{"pattern": "*.example.com/*", "zone_name": "example.com"}]
    assert host.configured_hosts() == []
    assert config["vars"]["PASSTHROUGH"] == "true"
    assert config["vars"]["PREVIEWS_HOST"] == "look.example.com"
    assert config["name"] == "tours-edge"
    assert config["account_id"] == "0123456789abcdef"


def test_prepare_also_writes_a_local_config_without_routes(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    cfg = make_cfg(hosting={"account_id": "0123456789abcdef"})
    path = edge_host(cfg, workspace, tools, worker_source).prepare(["villa-sol.example.com"])

    deployed = json.loads(path.read_text(encoding="utf-8"))
    local = json.loads((workspace.edge_dir / "wrangler.dev.jsonc").read_text(encoding="utf-8"))
    assert "routes" not in local
    assert "account_id" not in local
    assert {**local, "routes": deployed["routes"], "account_id": "0123456789abcdef"} == deployed


def test_passthrough_is_off_when_configured_off_and_always_off_on_custom_domains(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    wildcard_off = make_cfg(hosting={"mode": "wildcard", "passthrough_unknown_hosts": False})
    custom_on = make_cfg(hosting={"mode": "custom_domain", "passthrough_unknown_hosts": True})

    for cfg in (wildcard_off, custom_on):
        config = edge_host(cfg, workspace, tools, worker_source).wrangler_config([])
        assert config["vars"]["PASSTHROUGH"] == "false"


@pytest.mark.parametrize(
    "bad_host",
    ["villa-sol.other.org", "example.com", "view.example.com", "a.b.example.com",
     "_p.example.com", "ab.example.com", "*.example.com"],
)  # fmt: skip
def test_hosts_that_are_not_tour_hosts_are_refused(
    bad_host: str, make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    with pytest.raises(ProvisionError) as caught:
        host.prepare([bad_host])
    assert caught.value.retryable is False
    assert not host.config_path.exists()


def test_prepare_needs_a_base_domain(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    cfg = make_cfg(hosting={"base_domain": ""})

    with pytest.raises(ConfigError):
        edge_host(cfg, workspace, tools, worker_source).prepare([])


def test_prepare_copies_the_worker_and_installs_dependencies_once(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    host.prepare([])
    (worker_source / "src" / "index.ts").write_text("export default { v: 2 };\n", encoding="utf-8")
    (worker_source / "src" / "routing.ts").write_text("export {};\n", encoding="utf-8")
    host.prepare([])

    deploy_dir = workspace.edge_dir
    assert (deploy_dir / "src" / "index.ts").read_text(encoding="utf-8") == (
        "export default { v: 2 };\n"
    )
    assert (deploy_dir / "src" / "routing.ts").is_file()
    assert (deploy_dir / "package.json").is_file()
    assert workspace.edge_sites_dir.is_dir()
    assert tools.installs == 1
    assert tools.calls[0][1] == deploy_dir


def test_prepare_lists_the_previews_the_worker_serves(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)
    # The repository's copy names the sample preview; it must not reach a deployment.
    (worker_source / "src" / "previews.json").write_text(
        '{"SampleToken01": 4102444800}\n', encoding="utf-8"
    )
    ends = datetime(2030, 1, 1, 12, tzinfo=UTC)
    listed = workspace.edge_dir / "src" / "previews.json"

    host.prepare([], [preview(TOKEN, ends), preview("Zz9_other-01", ends + timedelta(days=3))])
    # Epoch seconds: the unit the Worker compares against.
    assert json.loads(listed.read_text(encoding="utf-8")) == {
        TOKEN: 1893499200,
        "Zz9_other-01": 1893758400,
    }

    host.prepare([], [preview(TOKEN, ends)])
    assert json.loads(listed.read_text(encoding="utf-8")) == {TOKEN: 1893499200}

    host.prepare([])
    assert json.loads(listed.read_text(encoding="utf-8")) == {}


def test_a_changed_lock_file_reinstalls_dependencies(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)
    host.prepare([])

    (worker_source / "package-lock.json").write_text('{"lockfileVersion": 4}\n', encoding="utf-8")
    host.prepare([])

    assert tools.installs == 2


def test_a_failed_install_is_retryable_and_tried_again_next_time(
    make_cfg: ConfigFactory, workspace: Workspace, worker_source: Path
) -> None:
    attempts: list[int] = []

    def failing_npm(argv: Any, cwd: Path | None, env: Any) -> CommandResult:
        attempts.append(1)
        return CommandResult(1, "", "npm error network ETIMEDOUT")

    host = EdgeHost(make_cfg(), workspace, failing_npm, source_dir=worker_source)

    for _ in range(2):
        with pytest.raises(ProvisionError, match="ETIMEDOUT") as caught:
            host.prepare([])
        assert caught.value.retryable is True
    assert len(attempts) == 2


# ------------------------------------------------------------ sites


def test_put_site_publishes_a_copy_and_a_replacement_drops_stale_files(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    make_site: SiteFactory,
) -> None:  # fmt: skip
    host = edge_host(make_cfg(), workspace, tools, worker_source)
    published = workspace.edge_sites_dir / "villa-sol"

    assert host.put_site("villa-sol", make_site("t-1", extra=3)) == 5
    assert host.put_site("villa-sol", make_site("t-1", extra=1)) == 3

    assert site_files(published) == {"index.html", "tour.json", "scenes/scene-0.jpg"}
    assert host.file_count() == 3
    assert site_files(workspace.edge_dir) == {
        f"sites/villa-sol/{name}" for name in site_files(published)
    }


def test_previews_are_published_below_the_previews_directory(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    make_site: SiteFactory,
) -> None:  # fmt: skip
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    host.put_site(f"_p/{TOKEN}", make_site())
    host.put_site("villa-sol", make_site())

    assert (workspace.edge_sites_dir / "_p" / TOKEN / "index.html").is_file()
    assert host.file_count() == 4
    assert host.remove_site(f"_p/{TOKEN}") is True
    assert host.remove_site(f"_p/{TOKEN}") is False
    assert site_files(workspace.edge_sites_dir) == {"villa-sol/index.html", "villa-sol/tour.json"}


@pytest.mark.parametrize(
    "name",
    ["", "_p", "_p/", "_p/short", f"_p/{TOKEN}/tour", f"_p/{TOKEN}.x", "_p/../villa-sol",
     "../outside", "villa-sol/../other", "villa/sol", "Villa-Sol", "ab", "_x/abcdefgh1",
     "villa-sol\\x", ".staging", "a" * 41],
)  # fmt: skip
def test_site_names_are_validated(
    name: str, make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    make_site: SiteFactory,
) -> None:  # fmt: skip
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    site = make_site()

    with pytest.raises(ProvisionError) as put:
        host.put_site(name, site)
    with pytest.raises(ProvisionError) as removed:
        host.remove_site(name)
    assert (put.value.retryable, removed.value.retryable) == (False, False)
    assert host.file_count() == 0


def test_a_directory_without_index_html_is_not_a_site(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    tmp_path: Path,
) -> None:  # fmt: skip
    (tmp_path / "not-a-site").mkdir()
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    with pytest.raises(ProvisionError, match=r"index\.html"):
        host.put_site("villa-sol", tmp_path / "not-a-site")


def test_the_file_limit_counts_all_sites_but_not_the_version_being_replaced(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    make_site: SiteFactory,
) -> None:  # fmt: skip
    host = edge_host(make_cfg(hosting={"max_files": 7}), workspace, tools, worker_source)
    host.put_site("villa-sol", make_site(extra=2))  # 4 files
    host.put_site(f"_p/{TOKEN}", make_site(extra=1))  # 3 files -> exactly 7

    with pytest.raises(ProvisionError, match=r"hosting\.max_files is 7") as caught:
        host.put_site("casa-luna", make_site())
    assert caught.value.retryable is False
    assert not (workspace.edge_sites_dir / "casa-luna").exists()
    with pytest.raises(ProvisionError, match="would bring the Worker to 8"):
        host.put_site("villa-sol", make_site(extra=3))
    assert host.file_count() == 7

    assert host.put_site("villa-sol", make_site(extra=2)) == 4
    assert host.put_site("villa-sol", make_site(extra=0)) == 2
    assert host.put_site("casa-luna", make_site()) == 2
    assert host.file_count() == 7


def test_a_file_too_large_for_static_assets_is_refused(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    make_site: SiteFactory,
) -> None:  # fmt: skip
    site = make_site()
    with (site / "film.mp4").open("wb") as handle:
        handle.truncate(MAX_ASSET_BYTES + 1)
    host = edge_host(make_cfg(), workspace, tools, worker_source)

    with pytest.raises(ProvisionError, match=r"film\.mp4") as caught:
        host.put_site("villa-sol", site)
    assert caught.value.retryable is False
    assert host.file_count() == 0


# ------------------------------------------------------------ deploy and preflight


def test_deploy_runs_wrangler_in_the_deploy_directory_and_returns_its_output(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source)
    host.prepare(["villa-sol.example.com"])

    output = host.deploy()

    assert output == "Deployed staylens-edge triggers"
    assert [(call[-2:], cwd) for call, cwd in tools.deploys] == [
        (["wrangler", "deploy"], workspace.edge_dir)
    ]
    assert "--dry-run" not in tools.deploys[0][0]


def test_a_failed_deploy_is_retryable_and_carries_the_end_of_the_output(
    make_cfg: ConfigFactory, workspace: Workspace, worker_source: Path
) -> None:
    noise = "\n".join(f"uploading asset {index}" for index in range(200))
    tools = Tools(
        deploy=CommandResult(1, noise, "X [ERROR] A request to the Cloudflare API failed")
    )
    host = edge_host(make_cfg(), workspace, tools, worker_source)
    host.prepare(["villa-sol.example.com"])

    with pytest.raises(ProvisionError) as caught:
        host.deploy()

    assert caught.value.step == "deploy"
    assert caught.value.retryable is True
    assert "A request to the Cloudflare API failed" in str(caught.value)
    assert "uploading asset 199" in str(caught.value)
    assert "uploading asset 0\n" not in str(caught.value)


def test_deploy_without_prepare_is_refused(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    with pytest.raises(ProvisionError, match="prepare"):
        edge_host(make_cfg(), workspace, tools, worker_source).deploy()
    assert tools.deploys == []


def test_preflight_refuses_a_new_host_that_already_resolves(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns("villa-sol.example.com")
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns)
    host.prepare(["villa-sol.example.com", "casa-luna.example.com"])

    with pytest.raises(ProvisionError, match=r"villa-sol\.example\.com already resolve") as caught:
        host.deploy()

    assert caught.value.retryable is False
    assert "casa-luna" not in str(caught.value)
    assert tools.deploys == []


def test_preflight_lets_live_tour_hosts_keep_their_records(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns("villa-sol.example.com")
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns)
    host.prepare(["villa-sol.example.com", "casa-luna.example.com"])

    host.deploy(known_hosts=["villa-sol.example.com"])

    assert len(tools.deploys) == 1
    assert set(dns.asked) == {"casa-luna.example.com", "view.example.com"}


def test_a_previews_host_that_already_resolves_is_refused_until_this_workspace_deployed_it(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns("view.example.com")
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns)
    host.prepare([])

    with pytest.raises(ProvisionError, match=r"view\.example\.com already resolve") as caught:
        host.deploy()
    assert caught.value.retryable is False
    assert "previews_label" in str(caught.value)
    assert tools.deploys == []

    dns.resolving.clear()
    host.deploy()
    dns.resolving.add("view.example.com")  # the record that first deploy created
    host.deploy()
    assert len(tools.deploys) == 2


def test_hosts_of_an_earlier_deploy_pass_the_preflight_once_they_resolve(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns()
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns)
    host.prepare(["villa-sol.example.com"])
    host.deploy()

    dns.resolving.add("villa-sol.example.com")  # the record the first deploy created
    host.prepare(["villa-sol.example.com", "casa-luna.example.com"])
    host.deploy()

    assert len(tools.deploys) == 2


def test_a_host_attached_by_a_deploy_that_failed_half_way_is_not_mistaken_for_a_stranger(
    make_cfg: ConfigFactory, workspace: Workspace, worker_source: Path
) -> None:
    dns = Dns()
    tools = Tools(deploy=CommandResult(1, "", "failed after attaching villa-sol.example.com"))
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns)
    host.prepare(["villa-sol.example.com"])
    with pytest.raises(ProvisionError):
        host.deploy()

    dns.resolving.add("villa-sol.example.com")
    tools.deploy_result = CommandResult(0, "Deployed", "")

    assert host.deploy() == "Deployed"


def test_wildcard_mode_needs_no_dns_preflight(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns("villa-sol.example.com", "look.example.com")
    host = edge_host(make_cfg(hosting={"mode": "wildcard"}), workspace, tools, worker_source, dns)
    host.prepare(["villa-sol.example.com"])

    host.deploy()

    assert dns.asked == []
    assert len(tools.deploys) == 1


def test_an_unanswered_dns_lookup_blocks_the_deploy_but_is_retryable(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, tools, worker_source, Dns(broken=True))
    host.prepare(["villa-sol.example.com"])

    with pytest.raises(ProvisionError, match="preflight") as caught:
        host.deploy()

    assert caught.value.retryable is True
    assert tools.deploys == []


# ------------------------------------------------------------ Cloudflare sign-in


class Recorder:
    """A runner that keeps the environment changes of every wrangler call."""

    def __init__(self, tools: Tools, *, signed_in: bool = True) -> None:
        self.tools = tools
        self.signed_in = signed_in
        self.envs: list[dict[str, str | None]] = []

    def __call__(self, argv: Any, cwd: Path | None, env: Any) -> CommandResult:
        if list(argv)[:1] == ["npx"]:
            self.envs.append(dict(env or {}))
            if list(argv)[-1] == "whoami" and not self.signed_in:
                return SIGNED_OUT
        return self.tools(argv, cwd, env)


def signed_in_profile(root: Path) -> Path:
    credentials = root / ".wrangler" / "config" / "default.toml"
    credentials.parent.mkdir(parents=True)
    credentials.write_text('oauth_token = "x"\n', encoding="utf-8")
    return root


def project_host(
    cfg: AppConfig, workspace: Workspace, runner: Any, source: Path, tmp_path: Path, **kwargs: Any
) -> EdgeHost:
    options: dict[str, Any] = {
        "dns_client": Dns().client,
        "api_client": ZonesApi().client,
        "source_dir": source,
        "profile": tmp_path / "profile",
        "legacy_wrangler_dir": tmp_path / "no-legacy",
    }
    return EdgeHost(cfg, workspace, runner, **{**options, **kwargs})


def test_without_the_projects_own_sign_in_nothing_is_deployed_or_recorded(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path, tmp_path: Path
) -> None:
    dns = Dns()
    host = project_host(
        make_cfg(hosting={"login": "project"}), workspace, tools, worker_source, tmp_path,
        dns_client=dns.client,
    )  # fmt: skip
    host.prepare(["villa-sol.example.com"])

    with pytest.raises(ProvisionError, match="staylens edge login") as caught:
        host.deploy()

    assert caught.value.retryable is False
    assert tools.deploys == [] and dns.asked == []
    assert host.deployed_hosts() == set()


def test_the_projects_sign_in_is_used_and_credentials_of_the_shell_are_dropped(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token-of-the-mail-provider")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "another-account")
    monkeypatch.delenv("STAYLENS_CLOUDFLARE_API_TOKEN", raising=False)
    recorder = Recorder(tools)
    profile = signed_in_profile(tmp_path / "profile")
    host = project_host(
        make_cfg(hosting={"login": "project"}), workspace, recorder, worker_source, tmp_path
    )
    host.prepare([])

    host.deploy()

    for changes in recorder.envs:  # whoami and deploy alike
        assert changes["XDG_CONFIG_HOME"] == str(profile)
        child = child_environment(changes)
        assert child is not None
        assert "CLOUDFLARE_API_TOKEN" not in child
        assert child.get("CLOUDFLARE_ACCOUNT_ID") != "another-account"


def test_an_api_token_replaces_every_login(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("STAYLENS_CLOUDFLARE_API_TOKEN", " deploy-token ")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token-of-the-mail-provider")
    recorder = Recorder(tools)
    zones = ZonesApi(tokens=("deploy-token",))
    cfg = make_cfg(hosting={"login": "project", "account_id": ACCOUNT_ID})
    host = project_host(cfg, workspace, recorder, worker_source, tmp_path, api_client=zones.client)
    host.prepare([])

    host.deploy()

    changes = recorder.envs[-1]
    assert changes["CLOUDFLARE_API_TOKEN"] == "deploy-token"
    assert changes["CLOUDFLARE_ACCOUNT_ID"] == ACCOUNT_ID
    assert "XDG_CONFIG_HOME" not in changes
    with pytest.raises(ProvisionError, match="API token"):
        host.login()


def test_a_legacy_wrangler_folder_rules_out_a_separate_sign_in(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path, tmp_path: Path
) -> None:
    legacy = tmp_path / ".wrangler"
    legacy.mkdir()
    signed_in_profile(tmp_path / "profile")
    host = project_host(
        make_cfg(hosting={"login": "project"}), workspace, tools, worker_source, tmp_path,
        legacy_wrangler_dir=legacy,
    )  # fmt: skip
    host.prepare([])

    with pytest.raises(ProvisionError, match=r"hosting\.login") as caught:
        host.deploy()

    assert caught.value.retryable is False and tools.deploys == []


def test_login_runs_in_the_terminal_against_the_profile_and_reports_the_account(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path, tmp_path: Path
) -> None:
    seen: list[tuple[list[str], dict[str, str | None]]] = []

    def terminal(argv: Any, cwd: Path | None, env: Any) -> int:
        seen.append((list(argv), dict(env or {})))
        return 0

    host = project_host(
        make_cfg(hosting={"login": "project"}), workspace, Recorder(tools), worker_source,
        tmp_path, interactive=terminal,
    )  # fmt: skip
    host.prepare([])

    identity = host.login()

    argv, env = seen[0]
    assert argv[-2:] == ["wrangler", "login"]
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "profile")
    assert identity.signed_in is True and identity.email == "owner@example.com"
    assert identity.accounts == (("Owner's Account", ACCOUNT_ID),)
    assert identity.credentials_file == workspace.edge_dir / "wrangler-credentials.toml"


def test_a_failed_login_and_a_signed_out_profile_are_reported(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path, tmp_path: Path
) -> None:
    cfg = make_cfg(hosting={"login": "project"})
    cancelled = project_host(
        cfg, workspace, Recorder(tools), worker_source, tmp_path, interactive=lambda *_: 1
    )
    cancelled.prepare([])
    with pytest.raises(ProvisionError, match="wrangler login exited with code 1"):
        cancelled.login()

    signed_out = project_host(
        cfg, workspace, Recorder(tools, signed_in=False), worker_source, tmp_path
    )
    identity = signed_out.whoami()
    assert identity.signed_in is False and identity.accounts == ()


# ------------------------------------------------------------ the zone decides the account


def test_a_sign_in_that_cannot_see_the_zone_deploys_nothing(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    dns = Dns()
    zones = ZonesApi("another-company.com")
    host = edge_host(make_cfg(), workspace, tools, worker_source, dns, zones)
    host.prepare(["villa-sol.example.com"])

    with pytest.raises(ProvisionError, match="has no Cloudflare zone for") as caught:
        host.deploy()

    assert caught.value.retryable is False
    assert "staylens edge login" in str(caught.value)
    assert tools.deploys == [] and dns.asked == []
    assert host.deployed_hosts() == set()


def test_the_worker_is_deployed_to_the_account_that_owns_the_zone(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    recorder = Recorder(tools)
    zones = ZonesApi(account_id="f" * 32)
    host = edge_host(make_cfg(), workspace, recorder, worker_source, zones=zones)
    host.prepare([])

    host.deploy()

    assert recorder.envs[-1]["CLOUDFLARE_ACCOUNT_ID"] == "f" * 32
    zone = host.resolve_zone()
    assert (zone.name, zone.zone_id, zone.account_name) == (
        "example.com", "zone-example.com", "Owner's Account",
    )  # fmt: skip


def test_a_base_domain_below_the_zone_is_routed_through_the_zone(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    zones = ZonesApi("example.com")
    cfg = make_cfg(hosting={"base_domain": "tours.example.com", "mode": "wildcard"})
    host = edge_host(cfg, workspace, tools, worker_source, zones=zones)
    path = host.prepare(["villa-sol.tours.example.com"])

    host.deploy()

    assert zones.asked == ["tours.example.com", "example.com"]
    assert json.loads(path.read_text(encoding="utf-8"))["routes"] == [
        {"pattern": "*.tours.example.com/*", "zone_name": "example.com"}
    ]
    assert len(tools.deploys) == 1


def test_a_configured_account_must_be_the_one_that_owns_the_zone(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    cfg = make_cfg(hosting={"account_id": "a" * 32})
    host = edge_host(cfg, workspace, tools, worker_source)
    host.prepare([])

    with pytest.raises(ProvisionError, match=r"hosting\.account_id") as caught:
        host.deploy()

    assert caught.value.retryable is False and tools.deploys == []


def test_a_zone_that_is_not_active_yet_is_not_deployed_to(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(
        make_cfg(), workspace, tools, worker_source, zones=ZonesApi(zone_status="pending")
    )
    host.prepare([])

    with pytest.raises(ProvisionError, match=r"example\.com is pending") as caught:
        host.deploy()

    assert caught.value.retryable is False and tools.deploys == []


@pytest.mark.parametrize(
    ("zones", "retryable", "message"),
    [
        (ZonesApi(tokens=("someone-else",)), False, "refused to list zones"),
        (ZonesApi(http_status=502), True, "HTTP 502"),
        (ZonesApi(unreachable=True), True, "cannot reach the Cloudflare API"),
    ],
)
def test_an_unanswered_zone_question_blocks_the_deploy(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path,
    zones: ZonesApi, retryable: bool, message: str,
) -> None:  # fmt: skip
    host = edge_host(make_cfg(), workspace, tools, worker_source, zones=zones)
    host.prepare([])

    with pytest.raises(ProvisionError, match=message) as caught:
        host.deploy()

    assert caught.value.retryable is retryable
    assert tools.deploys == []


def test_a_signed_out_wrangler_is_told_how_to_sign_in(
    make_cfg: ConfigFactory, workspace: Workspace, tools: Tools, worker_source: Path
) -> None:
    host = edge_host(make_cfg(), workspace, Recorder(tools, signed_in=False), worker_source)
    host.prepare([])

    with pytest.raises(ProvisionError, match="not signed in to Cloudflare") as caught:
        host.deploy()

    assert caught.value.retryable is False and tools.deploys == []
