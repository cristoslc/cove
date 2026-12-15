"""Staging-isolation contract for the `cove-staging` compose project.

The isolated staging mode (scripts/staging/deploy-isolated.sh) runs the branch
as a PARALLEL compose project (`-p cove-staging`) in the same Colima VM instead
of deploying into the live stack. These tests render

    docker compose -p cove-staging -f docker-compose.yml \
                   -f docker-compose.staging.yml [--profile ...] config

and assert the isolation contract:

  1. project name is cove-staging (even when someone omits -p),
  2. no container_name equals a live container name,
  3. no published host port collides with a live host port,
  4. nginx HTTPS is remapped to 127.0.0.1:9443,
  5. no bind-mount source touches the live data root,
  6. the staging nginx volume list keeps base mount targets in sync.

Tier 0 (unit/config): needs the `docker` compose CLI for rendering but NOT a
running daemon, so it runs in the default gate.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


def _project_root() -> Path:
    start = Path(__file__).resolve().parent
    for _ in range(6):
        if (start / "compose" / "inventory.yml").exists():
            return start
        start = start.parent
    raise RuntimeError(f"Cannot find project root from {__file__}")


PROJECT_ROOT = _project_root()
COMPOSE_DIR = PROJECT_ROOT / "compose"
BASE_COMPOSE = COMPOSE_DIR / "docker-compose.yml"
STAGING_OVERRIDE = COMPOSE_DIR / "docker-compose.staging.yml"


def _teardown_script_in_git_checkout(tmp_path: Path, branch: str) -> tuple[Path, Path]:
    """Copy teardown.sh into a tiny repo so tests control its branch guard."""
    repo_root = tmp_path / f"teardown-{branch}"
    script = repo_root / "scripts" / "staging" / "teardown.sh"
    script.parent.mkdir(parents=True)
    (repo_root / "compose").mkdir()
    shutil.copy2(PROJECT_ROOT / "scripts" / "staging" / "teardown.sh", script)
    result = subprocess.run(
        ["git", "init", "--quiet", "--initial-branch", branch, str(repo_root)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    actual_branch = subprocess.run(
        ["git", "-C", str(repo_root), "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert actual_branch == branch
    return script, repo_root

# Live container names observed on this machine (docker ps, 2026-09-25).
# The staging project must never produce any of these names.
LIVE_CONTAINER_NAMES = {
    "cove-nginx",
    "cove-forgejo",
    "cove-vault",
    "cove-dnsmasq",
    "cove-dnsproxy",
    "cove-ade-server",
    "cove-speedtest-tracker",
    "cove-forgejo-runner",
    "cove-tunnel",
    "cove-bifrost",
    "cove-bifrost-dns",
}

# Live host ports observed on this machine (docker ps; nginx
# owns 443 directly since the pf shim drop; dnsmasq moved to 5354 —
# UDP 5353 is squatted on this Mac by GLKVM Helper):
# nginx 443/tcp + 8080/tcp + 80/tcp, dnsmasq 5354/udp, forgejo ssh 2222,
# bifrost 4002, speedtest 8982.
LIVE_HOST_PORTS = {"443", "80", "8080", "5354", "2222", "4002", "8982"}

# The live stack's data root (never mounted, never written by staging).
LIVE_DATA_ROOT = Path("~/Documents/cove-data").expanduser()

ALL_PROFILES = ["ade", "bifrost", "speedtest", "runner", "tunnel"]

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None, reason="docker compose CLI not available"
)


def _render(*, profiles: list[str] | None = None, with_override: bool = True,
            project: str | None = "cove-staging", tmp_root: Path) -> dict:
    """Render merged compose config to a dict (client-side, no daemon)."""
    cmd = ["docker", "compose"]
    if project is not None:
        cmd += ["-p", project]
    cmd += ["-f", str(BASE_COMPOSE)]
    if with_override:
        assert STAGING_OVERRIDE.exists(), (
            f"missing staging override file: {STAGING_OVERRIDE}"
        )
        cmd += ["-f", str(STAGING_OVERRIDE)]
    for profile in profiles or []:
        cmd += ["--profile", profile]
    cmd += ["config", "--format", "json"]

    env = dict(os.environ)
    fake_staging_root = tmp_root / "cove-data-staging"
    # Bifrost's env_file is validated at compose config time.
    bifrost_dir = fake_staging_root / "bifrost"
    bifrost_dir.mkdir(parents=True, exist_ok=True)
    (bifrost_dir / "local.env").touch(mode=0o600, exist_ok=True)
    env["COVE_DATA_ROOT"] = str(fake_staging_root)
    env["FORGEJO_DATA_ROOT"] = str(fake_staging_root)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, (
        f"compose config failed ({' '.join(cmd)}):\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def fake_roots(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("staging-isolation")


@pytest.fixture(scope="module")
def ade_config(fake_roots) -> dict:
    """Rendered config for the isolated staging bring-up set (--profile ade)."""
    return _render(profiles=["ade"], tmp_root=fake_roots)


@pytest.fixture(scope="module")
def full_config(fake_roots) -> dict:
    """Rendered config with EVERY profile enabled (full-stack collision check)."""
    return _render(profiles=ALL_PROFILES, tmp_root=fake_roots)


@pytest.fixture(scope="module")
def base_nginx_volumes(fake_roots) -> set[str]:
    """Base-only render: nginx mount targets before the staging override."""
    cfg = _render(profiles=["ade"], with_override=False, tmp_root=fake_roots)
    return {v["target"] for v in cfg["services"]["nginx"].get("volumes", [])}


def _published_ports(cfg: dict) -> set[str]:
    """Every host-side published port across all rendered services."""
    ports: set[str] = set()
    for svc in cfg["services"].values():
        for p in svc.get("ports") or []:
            published = p.get("published")
            if published:
                ports.add(str(published))
    return ports


def _bind_sources(cfg: dict) -> list[str]:
    sources = []
    for svc in cfg["services"].values():
        for v in svc.get("volumes") or []:
            if v.get("type") == "bind":
                sources.append(os.path.expanduser(v["source"]))
    return sources


class TestProjectName:
    def test_project_name_with_p_flag(self, ade_config):
        assert ade_config["name"] == "cove-staging"

    def test_project_name_defensive_without_p_flag(self, fake_roots):
        """Even without -p, the override file's `name:` must replace `cove`."""
        cfg = _render(profiles=["ade"], project=None, tmp_root=fake_roots)
        assert cfg["name"] == "cove-staging"


class TestContainerNames:
    def test_ade_set_never_matches_live(self, ade_config):
        for svc, spec in ade_config["services"].items():
            name = spec.get("container_name")
            assert name, f"service {svc} has no container_name"
            assert name not in LIVE_CONTAINER_NAMES, (
                f"staging container name '{name}' (service {svc}) collides with live"
            )

    def test_full_stack_never_matches_live(self, full_config):
        for svc, spec in full_config["services"].items():
            name = spec.get("container_name")
            assert name, f"service {svc} has no container_name"
            assert name not in LIVE_CONTAINER_NAMES, (
                f"staging container name '{name}' (service {svc}) collides with live"
            )

    def test_all_names_use_staging_prefix(self, full_config):
        for svc, spec in full_config["services"].items():
            name = spec.get("container_name") or ""
            assert re.fullmatch(r"cove-staging-[a-z0-9-]+", name), (
                f"staging container name '{name}' (service {svc}) lacks "
                f"the cove-staging- prefix"
            )


class TestHostPorts:
    def test_nginx_https_remapped_to_9443_loopback(self, ade_config):
        ports = ade_config["services"]["nginx"].get("ports") or []
        assert ports == [
            {
                "mode": "ingress",
                "host_ip": "127.0.0.1",
                "target": 443,
                "published": "9443",
                "protocol": "tcp",
            }
        ], f"nginx staging ports not remapped to 127.0.0.1:9443: {ports}"

    def test_ade_set_no_live_port_collisions(self, ade_config):
        collisions = _published_ports(ade_config) & LIVE_HOST_PORTS
        assert not collisions, (
            f"staging (ade set) publishes live ports: {sorted(collisions)}"
        )

    def test_full_stack_no_live_port_collisions(self, full_config):
        collisions = _published_ports(full_config) & LIVE_HOST_PORTS
        assert not collisions, (
            f"staging (full stack) publishes live ports: {sorted(collisions)}"
        )


class TestDataRootIsolation:
    def test_no_bind_mount_under_live_data_root(self, full_config):
        live_prefix = str(LIVE_DATA_ROOT) + os.sep
        offenders = [
            s for s in _bind_sources(full_config)
            if s == str(LIVE_DATA_ROOT) or s.startswith(live_prefix)
        ]
        assert not offenders, (
            f"staging mounts paths under the live data root "
            f"({LIVE_DATA_ROOT}): {offenders}"
        )

    def test_staging_mounts_use_staging_data_root(self, ade_config, fake_roots):
        staging_root = str(fake_roots / "cove-data-staging")
        data_mounted = [
            s for s in _bind_sources(ade_config) if s.startswith(staging_root)
        ]
        assert data_mounted, "no staging bind mounts resolved from COVE_DATA_ROOT"


class TestOverrideDrift:
    def test_nginx_mount_targets_match_base(self, ade_config, base_nginx_volumes):
        """The override redefines nginx volumes; targets must match base exactly
        so a future base mount addition cannot be silently dropped in staging."""
        staging_targets = {
            v["target"] for v in ade_config["services"]["nginx"].get("volumes", [])
        }
        assert staging_targets == base_nginx_volumes


class TestGeneratedOverrideNetworkReservation:
    """The generated override must keep dynamic addresses off the ingress pin.

    The base file confines dynamic allocation above the pinned nginx address
    (compose/docker-compose.yml, `ip_range`). The staging override REPLACES the
    base `ipam.config` list, so it has to carry the reservation itself —
    otherwise staging re-opens the hole it was written to avoid: a container
    started while nginx is down takes 172.29.0.10 and nginx never starts
    ("failed to set up container networking: Address already in use").
    """

    SCRIPT = PROJECT_ROOT / "scripts" / "staging" / "deploy-isolated.sh"

    @staticmethod
    def _heredoc(file_name: str) -> str:
        text = TestGeneratedOverrideNetworkReservation.SCRIPT.read_text()
        opener = f'cat > "${file_name}" <<EOF\n'
        assert opener in text, (
            f"deploy-isolated.sh no longer renders {file_name} from a heredoc"
        )
        start = text.index(opener) + len(opener)
        return text[start : text.index("\nEOF\n", start)]

    def test_staging_override_reserves_the_ingress_address(self):
        override = yaml.safe_load(self._heredoc("STAGING_COMPOSE_OVERRIDE"))
        pool = override["networks"]["default"]["ipam"]["config"][0]
        subnet = ipaddress.ip_network(pool["subnet"])
        ip_range = ipaddress.ip_network(pool["ip_range"])
        assert ip_range.subnet_of(subnet)

        staging_env = self._heredoc("STAGING_ENV_FILE")
        nginx_ip = re.search(r"^NGINX_IP=(\S+)$", staging_env, re.M).group(1)
        assert ipaddress.ip_address(nginx_ip) in subnet
        assert ipaddress.ip_address(nginx_ip) not in ip_range, (
            "the staging dynamic pool must never hand out the pinned ingress address"
        )

    def test_staging_override_reserves_the_bifrost_sink_address(self):
        override = yaml.safe_load(self._heredoc("STAGING_COMPOSE_OVERRIDE"))
        pool = override["networks"]["bifrost-egress"]["ipam"]["config"][0]
        subnet = ipaddress.ip_network(pool["subnet"])
        ip_range = ipaddress.ip_network(pool["ip_range"])
        assert ip_range.subnet_of(subnet)
        pinned = override["services"]["bifrost-dns"]["networks"]["bifrost-egress"][
            "ipv4_address"
        ]
        assert ipaddress.ip_address(pinned) in subnet
        assert ipaddress.ip_address(pinned) not in ip_range

    def test_network_migration_also_watches_the_dynamic_range(self):
        """A network from before the reservation is recreated, not reused."""
        text = self.SCRIPT.read_text()
        assert "CURRENT_IP_RANGE" in text, (
            "deploy-isolated.sh must compare the existing network's ip_range; "
            "without it a pre-reservation staging network is kept and the hole returns"
        )


class TestTeardownProfileCoverage:
    """teardown.sh must enable every profile deploy-isolated.sh can start.

    A profile-gated service whose profile is not enabled in the teardown's
    compose down is not part of the project for that down (and
    --remove-orphans does not catch it), leaving an orphan container behind
    (observed: cove-staging-toolhive survived a --profile ade teardown).
    """

    def test_teardown_enables_every_deploy_profile(self):
        deploy_profiles = set(
            re.findall(
                r"--profile\s+([a-z0-9_-]+)",
                (PROJECT_ROOT / "scripts" / "staging" / "deploy-isolated.sh").read_text(),
            )
        )
        assert deploy_profiles, "deploy-isolated.sh declares no --profile flags"
        compose_profiles = set()
        for compose_file in (BASE_COMPOSE, STAGING_OVERRIDE):
            compose_services = next(
                value
                for key, value in yaml.compose(compose_file.read_text()).value
                if key.value == "services"
            )
            for _, service in compose_services.value:
                profile_node = next(
                    (value for key, value in service.value if key.value == "profiles"),
                    None,
                )
                if profile_node is not None:
                    compose_profiles.update(
                        profile.value for profile in profile_node.value
                    )
        teardown_text = (
            PROJECT_ROOT / "scripts" / "staging" / "teardown.sh"
        ).read_text()
        teardown_profiles = set(
            re.findall(r"--profile\s+([a-z0-9_-]+)", teardown_text)
        )
        missing = (deploy_profiles | compose_profiles) - teardown_profiles
        assert not missing, (
            f"teardown.sh does not enable profile(s) {sorted(missing)} that "
            f"staging can start; profile-gated containers would survive "
            f"teardown as orphans"
        )

    def test_teardown_rejects_data_root_overlapping_live_root(self, tmp_path):
        live_root = tmp_path / "cove-data"
        live_root.mkdir()
        sentinel = live_root / "keep.txt"
        sentinel.write_text("live data")
        staging_parent = tmp_path / "cove-data-staging"
        staging_parent.mkdir()
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        docker = fake_bin / "docker"
        docker.write_text("#!/bin/sh\n[ \"$1\" = info ]\n")
        docker.chmod(0o755)
        teardown_script, checkout = _teardown_script_in_git_checkout(
            tmp_path, branch="review-branch"
        )
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{fake_bin}:{env['PATH']}",
                "COVE_STAGING_DATA_ROOT": str(staging_parent / ".." / "cove-data"),
                "COVE_LIVE_DATA_ROOT": str(live_root),
            }
        )

        result = subprocess.run(
            [
                "bash",
                str(teardown_script),
                "review-branch",
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0
        assert "staging and live data roots overlap" in result.stderr
        assert sentinel.read_text() == "live data"

    def test_teardown_rejects_main_branch_in_isolated_checkout(self, tmp_path):
        live_root = tmp_path / "cove-data"
        live_root.mkdir()
        sentinel = live_root / "keep.txt"
        sentinel.write_text("live data")
        staging_root = tmp_path / "cove-data-staging"
        staging_root.mkdir()
        teardown_script, checkout = _teardown_script_in_git_checkout(
            tmp_path, branch="main"
        )

        result = subprocess.run(
            ["bash", str(teardown_script), "review-branch"],
            cwd=checkout,
            env={
                **os.environ,
                "COVE_STAGING_DATA_ROOT": str(staging_root),
                "COVE_LIVE_DATA_ROOT": str(live_root),
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0
        assert "refusing to tear down from production branch 'main'" in result.stderr
        assert sentinel.read_text() == "live data"


class TestStagingProvisioningContract:
    """The isolated deploy provisions compose, not Ansible or Vault state.

    Staging selects option 2 of the staging decision: OpenBao is left
    uninitialized and the vault dependency is optional. These guards keep that
    choice from drifting silently in either direction.
    """

    def test_deploy_isolated_does_not_run_provisioning(self):
        text = (
            PROJECT_ROOT / "scripts" / "staging" / "deploy-isolated.sh"
        ).read_text()
        for forbidden in ("ansible-playbook", "operator init", "vault kv put"):
            assert forbidden not in text, (
                f"deploy-isolated.sh now runs {forbidden!r}; isolated staging "
                f"is supposed to leave OpenBao uninitialized (option 2). "
                f"Update docs/guides/staging.md and the vault boundary test "
                f"together if option 1 landed."
            )

    def test_deploy_isolated_shares_docker_socket_gid(self):
        """Both socket consumers get the same resolved gid.

        ToolHive's compose default (991) does not match the Colima/OrbStack
        root:root 660 socket; the mismatch is a restart loop that reports
        "no container runtime available" and turns the mcp.cove E2E into 502s.
        """
        text = (
            PROJECT_ROOT / "scripts" / "staging" / "deploy-isolated.sh"
        ).read_text()
        for key in ("FORGEJO_RUNNER_DOCKER_GID", "TOOLHIVE_DOCKER_GID"):
            assert re.search(
                rf"^{key}=\$STAGING_DOCKER_GID$", text, re.MULTILINE
            ), (
                f"staging.env does not set {key} from the resolved socket gid; "
                f"the socket-consuming container would crash-loop"
            )

    def test_e2e_runs_the_vault_boundary_module(self):
        text = (PROJECT_ROOT / "scripts" / "staging" / "e2e.sh").read_text()
        assert "tests/test_e2e_vault_staging.py" in text, (
            "the isolated staging target no longer runs the vault boundary "
            "test; a sealed vault would become invisible in the tier-2 output"
        )


class TestStagingRuntimeFiles:
    def test_deploy_isolated_rejects_canonical_live_root_alias(self, tmp_path):
        live_root = tmp_path / "live-data"
        live_root.mkdir()
        staging_root = tmp_path / "cove-data-staging"
        staging_root.symlink_to(live_root, target_is_directory=True)
        env = os.environ.copy()
        env["COVE_STAGING_DATA_ROOT"] = str(staging_root)
        env["COVE_LIVE_DATA_ROOT"] = str(live_root)

        result = subprocess.run(
            ["bash", str(PROJECT_ROOT / "scripts" / "staging" / "deploy-isolated.sh"), "review-branch"],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
        )

        assert result.returncode != 0
        assert "staging and live data roots overlap" in result.stderr
        assert list(live_root.iterdir()) == []
