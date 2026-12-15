"""Tests for Forgejo webhook allowlist: compose env, bringup .env render,
group_vars default, and adversarial wildcard/empty-value attempts.

Also pins the cache-first admin-password provisioning in
`compose/provision_forgejo.yml` (`TestProvisionCredentialCacheFirst`, plus a
behavior check that executes the `creds`-tagged tasks with a fake `cove`).

Implements issue #44 — Forgejo's upstream default webhook.ALLOWED_HOST_LIST
is `external`, which blocks webhook delivery to loopback/private targets.
Cove overrides it with an explicit, configurable allowlist defaulting to
`loopback` (declared in code per IaC bias).

Unit/config tests (always runnable):
  - Validate compose forgejo env has FORGEJO__webhook__ALLOWED_HOST_LIST
    with resolved default `loopback`
  - Validate bringup.yml .env render includes FORGEJO_WEBHOOK_ALLOWED_HOST_LIST
    with the group_vars default pipeline
  - Validate group_vars/all.yml defines forgejo_webhook_allowed_host_list

Adversarial tests:
  - The resolved compose default must NOT be `*` (wildcard allow-all)
  - The resolved compose default must NOT be empty

Run all:   pytest cli/tests/test_forgejo.py
Run unit:  pytest cli/tests/test_forgejo.py -m "not e2e and not staging"
"""

from pathlib import Path

import os
import ipaddress
import re
import shutil
import subprocess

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


def _load_compose() -> dict:
    with open(COMPOSE_DIR / "docker-compose.yml") as f:
        return yaml.safe_load(f)


def _load_group_vars() -> dict:
    with open(COMPOSE_DIR / "group_vars" / "all.yml") as f:
        return yaml.safe_load(f)


def _compose_default(value: str) -> str:
    """Resolve a `${VAR:-default}` compose substitution to its default."""
    text = str(value).strip()
    if text.startswith("${") and ":-" in text:
        return text[text.index(":-") + 2 : text.rindex("}")]
    return text


class TestComposeWebhookAllowlist:
    """Validate the forgejo service declares webhook.ALLOWED_HOST_LIST."""

    def test_forgejo_service_exists(self):
        data = _load_compose()
        assert "forgejo" in data["services"], "forgejo service missing from compose"

    def test_forgejo_env_has_webhook_allowed_host_list(self):
        data = _load_compose()
        env = data["services"]["forgejo"].get("environment", {})
        assert "FORGEJO__webhook__ALLOWED_HOST_LIST" in env, (
            "forgejo environment must declare FORGEJO__webhook__ALLOWED_HOST_LIST"
        )

    def test_compose_default_is_loopback(self):
        data = _load_compose()
        env = data["services"]["forgejo"].get("environment", {})
        value = env["FORGEJO__webhook__ALLOWED_HOST_LIST"]
        assert _compose_default(value) == "loopback", (
            f"webhook allowlist default must be loopback, got: {value}"
        )

    def test_env_value_is_configurable_via_env_var(self):
        data = _load_compose()
        env = data["services"]["forgejo"].get("environment", {})
        value = str(env["FORGEJO__webhook__ALLOWED_HOST_LIST"])
        assert "FORGEJO_WEBHOOK_ALLOWED_HOST_LIST" in value, (
            "compose must read the allowlist from FORGEJO_WEBHOOK_ALLOWED_HOST_LIST"
        )


class TestBringupEnvRender:
    """Validate bringup.yml renders the allowlist into the compose .env."""

    def test_env_render_includes_webhook_allowlist(self):
        with open(COMPOSE_DIR / "bringup.yml") as f:
            content = f.read()
        assert "FORGEJO_WEBHOOK_ALLOWED_HOST_LIST=" in content, (
            "bringup.yml .env render must include FORGEJO_WEBHOOK_ALLOWED_HOST_LIST="
        )

    def test_env_render_uses_group_vars_default(self):
        with open(COMPOSE_DIR / "bringup.yml") as f:
            content = f.read()
        assert (
            "FORGEJO_WEBHOOK_ALLOWED_HOST_LIST={{ forgejo_webhook_allowed_host_list "
            "| default('loopback') }}"
        ) in content, (
            ".env render must pipe forgejo_webhook_allowed_host_list through "
            "default('loopback')"
        )


class TestGroupVars:
    """Validate group_vars/all.yml declares the allowlist default."""

    def test_group_vars_defines_webhook_allowlist(self):
        data = _load_group_vars()
        assert "forgejo_webhook_allowed_host_list" in data, (
            "group_vars/all.yml must define forgejo_webhook_allowed_host_list"
        )

    def test_group_vars_default_is_loopback(self):
        data = _load_group_vars()
        assert data["forgejo_webhook_allowed_host_list"] == "loopback", (
            f"forgejo_webhook_allowed_host_list must default to 'loopback', "
            f"got: {data['forgejo_webhook_allowed_host_list']!r}"
        )


class TestAdversarial:
    """The allowlist must never ship as wildcard `*` or empty."""

    def test_compose_default_is_not_wildcard(self):
        data = _load_compose()
        env = data["services"]["forgejo"].get("environment", {})
        value = str(env["FORGEJO__webhook__ALLOWED_HOST_LIST"])
        assert _compose_default(value) != "*", (
            "webhook allowlist default must not be wildcard '*' — "
            "that disables the SSRF guard entirely"
        )

    def test_compose_default_is_not_empty(self):
        data = _load_compose()
        env = data["services"]["forgejo"].get("environment", {})
        value = str(env["FORGEJO__webhook__ALLOWED_HOST_LIST"])
        default = _compose_default(value)
        assert default.strip() != "", (
            "webhook allowlist default must not be empty — Forgejo would fall "
            "back to its own (external) default and silently block delivery"
        )

    def test_group_vars_default_is_not_wildcard_or_empty(self):
        data = _load_group_vars()
        value = str(data["forgejo_webhook_allowed_host_list"]).strip()
        assert value not in ("*", ""), (
            f"group_vars default must not be '*' or empty, got: {value!r}"
        )


def _provision_tasks() -> list[dict]:
    with open(COMPOSE_DIR / "provision_forgejo.yml") as f:
        return yaml.safe_load(f)[0]["tasks"]


def _task_named(tasks: list[dict], fragment: str) -> dict:
    hits = [t for t in tasks if fragment in str(t.get("name", ""))]
    assert len(hits) == 1, (
        f"expected exactly one provision task matching {fragment!r}, "
        f"got {[t.get('name') for t in hits]}"
    )
    return hits[0]


def _argv(task: dict) -> list[str]:
    """Normalize a command task's argv (dict form, string form, or none)."""
    cmd = task.get("ansible.builtin.command")
    if isinstance(cmd, dict):
        return [str(a) for a in cmd.get("argv", [])]
    if isinstance(cmd, str):
        return cmd.split()
    return []


# --- Behavior harness -------------------------------------------------------
# `ansible-core` is a dev dependency (see `[dependency-groups]` in
# `cli/pyproject.toml`), so `ansible-playbook` is on PATH in a normal dev venv
# and this block always runs. The credential tasks carry `tags: [creds]`, so
# `--tags creds` executes exactly that block against localhost with a fake
# `cove` on PATH, and the fake records what ansible actually ran. That is a
# real behavior check, not a re-read of the YAML.

ANSIBLE_PLAYBOOK = shutil.which("ansible-playbook")

_FAKE_COVE = """#!/bin/bash
# Fake `cove`: records every invocation, models the Vault cache in {marker}.
echo "$*" >> {log}
if [ "$1 $2" = "creds vault-get" ]; then
  if [ -f {marker} ]; then printf 'secret-value'; exit 0; fi
  exit 1
fi
if [ "$1 $2" = "creds vault-put" ]; then
  if [ {put_rc} -ne 0 ]; then exit {put_rc}; fi
  touch {marker}
  exit 0
fi
exit 0
"""


def _run_creds_block(tmp_path: Path, *, warm: bool, put_rc: int = 0):
    """Run the playbook's `creds`-tagged tasks; return (rc, recorded calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.log"
    marker = tmp_path / "cached"
    shim = bin_dir / "cove"
    shim.write_text(
        _FAKE_COVE.format(log=log, marker=marker, put_rc=put_rc)
    )
    shim.chmod(0o755)
    if warm:
        marker.touch()
    proc = subprocess.run(
        [
            "ansible-playbook",
            "-i",
            str(COMPOSE_DIR / "inventory.yml"),
            "--tags",
            "creds",
            str(COMPOSE_DIR / "provision_forgejo.yml"),
        ],
        capture_output=True,
        text=True,
        cwd=str(COMPOSE_DIR),
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        timeout=300,
        check=False,
    )
    calls = []
    if log.exists():
        calls = [line.split()[:2] for line in log.read_text().splitlines()]
    return proc, calls


@pytest.mark.skipif(
    ANSIBLE_PLAYBOOK is None,
    reason=(
        "ansible-playbook is missing from PATH, which a normal dev venv never "
        "does: ansible-core is in the `dev` dependency group. Run `uv sync` "
        "in cli/ (or `uv run --directory cli pytest`) to install it."
    ),
)
class TestProvisionCredentialCacheFirstBehavior:
    """Execute the playbook's credential block and check what it actually ran."""

    def test_warm_cache_never_invokes_vault_put(self, tmp_path):
        proc, calls = _run_creds_block(tmp_path, warm=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert ["creds", "vault-put"] not in calls, (
            "a warm converge must not call vault-put (that re-reads 1Password "
            f"and prompts); recorded calls: {calls}"
        )
        assert calls.count(["creds", "vault-get"]) == 2, (
            "a warm converge must read the cache twice: the guard and the "
            f"read-back. recorded calls: {calls}"
        )

    def test_cold_cache_syncs_once_then_reads_back(self, tmp_path):
        proc, calls = _run_creds_block(tmp_path, warm=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert calls.count(["creds", "vault-put"]) == 1, (
            f"a cache miss must sync exactly once; recorded calls: {calls}"
        )
        assert calls[-1] == ["creds", "vault-get"], (
            "the last call must be the read-back that feeds admin_password; "
            f"recorded calls: {calls}"
        )

    def test_failed_one_password_read_fails_the_play(self, tmp_path):
        proc, calls = _run_creds_block(tmp_path, warm=False, put_rc=1)
        assert proc.returncode != 0, (
            "a failed vault-put (1Password unavailable or locked) must fail the "
            "converge loudly, never continue with an uncached value"
        )
        assert ["creds", "vault-put"] in calls


class TestProvisionCredentialCacheFirst:
    """provision_forgejo.yml must treat the Vault cache as authoritative.

    `cove creds vault-put` ALWAYS re-reads 1Password (contract from issue #93:
    a rotation must never be served a stale cache), and `cove creds vault-get`
    is the read path (local cache, then Vault) that never touches 1Password.
    The playbook therefore has to check the cache first and sync only on a
    miss; otherwise every converge needs an unlocked 1Password, including
    `cove serve` -> `cove up` on a reboot.
    """

    def test_cache_check_uses_read_path_and_runs_before_put(self):
        tasks = _provision_tasks()
        check = _task_named(tasks, "Check 1P forgejo admin item cached")
        put = _task_named(tasks, "Cache admin password in Vault")
        assert "vault-get" in _argv(check), (
            "the cache guard must use the read path (`cove creds vault-get`), "
            f"got argv={_argv(check)!r}"
        )
        assert "vault-put" in _argv(put), (
            f"the sync task must call `cove creds vault-put`, got argv={_argv(put)!r}"
        )
        names = [str(t.get("name", "")) for t in tasks]
        assert names.index(check["name"]) < names.index(put["name"]), (
            "the cache guard must run BEFORE the vault-put sync"
        )

    def test_put_is_gated_on_cache_miss(self):
        put = _task_named(_provision_tasks(), "Cache admin password in Vault")
        assert put.get("when") == "pwd_check.rc != 0", (
            "vault-put must be conditional on a cache miss "
            f"(when: pwd_check.rc != 0), got when={put.get('when')!r}"
        )

    def test_put_less_path_exists_on_cache_hit(self):
        tasks = _provision_tasks()
        hit = _task_named(tasks, "Report cache hit")
        assert hit.get("when") == "pwd_check.rc == 0", (
            "a cache HIT path must be reported and continue with exit 0, "
            f"got when={hit.get('when')!r}"
        )
        puts = [t for t in tasks if "vault-put" in _argv(t)]
        assert len(puts) == 1, (
            "exactly one vault-put task may exist, so a cache hit cannot "
            f"invoke a second unconditional put; got {[t.get('name') for t in puts]}"
        )

    def test_admin_password_fact_reads_cache_not_masked_put_stdout(self):
        tasks = _provision_tasks()
        fact = _task_named(tasks, "Set admin password fact")
        assert "admin_pw_resolve.stdout" in fact["ansible.builtin.set_fact"]["admin_password"]
        readers = [t for t in tasks if t.get("register") == "admin_pw_resolve"]
        assert len(readers) == 1, (
            "exactly one task may register admin_pw_resolve (the read-back)"
        )
        reader = readers[0]
        assert "vault-get" in _argv(reader), (
            "admin_password must come from the read path; `vault-put` stdout is "
            f"a mask, never the secret. got argv={_argv(reader)!r}"
        )
        assert "when" not in reader, (
            "the read-back must run on BOTH branches (hit and miss) so the "
            "admin password fact is always the cached value"
        )

class TestProvisionTokenHygiene:
    """A converge must not leave one more admin token behind every run.

    Forgejo token names are unique per user, so the play mints
    `cove-provision-<epoch>`; nothing revoked the predecessor, and 102
    epoch-named admin tokens had accumulated by 2026-11-01. The fix sweeps
    tokens from earlier converges *before* minting, which is the only ordering
    that can never revoke the token the same run is about to use.

    These are logic-level checks on the play: no Forgejo instance is touched.
    """

    @staticmethod
    def _sweep_pattern(tasks: list[dict]) -> str:
        task = _task_named(tasks, "Select provisioning tokens minted by earlier")
        expr = str(task["ansible.builtin.set_fact"]["stale_provision_tokens"])
        match = re.search(r"select\('match',\s*'([^']+)'\)", expr)
        assert match, f"sweep must filter token names with a select('match') pattern: {expr!r}"
        return match.group(1)

    @staticmethod
    def _mint_name_template(tasks: list[dict]) -> str:
        task = _task_named(tasks, "Generate provisioning API token")
        argv = _argv(task)
        assert "--token-name" in argv, f"mint task lost --token-name: {argv!r}"
        return argv[argv.index("--token-name") + 1]

    def _minted_name(self, tasks: list[dict], epoch: int) -> str:
        template = self._mint_name_template(tasks)
        return re.sub(r"\{\{\s*ansible_date_time\.epoch\s*\}\}", str(epoch), template)

    def test_sweep_runs_between_the_list_and_the_mint(self):
        tasks = _provision_tasks()
        names = [str(t.get("name", "")) for t in tasks]

        def index(fragment: str) -> int:
            hits = [i for i, n in enumerate(names) if fragment in n]
            assert len(hits) == 1, f"expected one task matching {fragment!r}, got {hits}"
            return hits[0]

        listing = index("List access tokens to find provisioning tokens")
        sweep = index("Revoke provisioning tokens from earlier converges")
        mint = index("Generate provisioning API token")
        assert listing < sweep < mint, (
            "the order must be list -> revoke -> mint. Revoking after minting "
            "would delete the token the same run is using: "
            f"list={listing} sweep={sweep} mint={mint}"
        )

    def test_sweep_pattern_matches_minted_names_and_spares_persistent_ones(self):
        tasks = _provision_tasks()
        pattern = self._sweep_pattern(tasks)
        minted = self._minted_name(tasks, 1793556804)
        assert re.match(pattern + r"$", minted), (
            f"the sweep pattern {pattern!r} must match the names the mint produces "
            f"(e.g. {minted!r}) or the tokens never get cleaned up"
        )
        for keep in ("cove-provision-pages", "cove-provision", "cove-push", "cove-push-2"):
            assert not re.match(pattern + r"$", keep), (
                f"the sweep pattern {pattern!r} must not match {keep!r}: pages "
                "provisioning and the push credential are persistent by design"
            )

    def test_two_converges_leave_exactly_one_provisioning_token(self):
        tasks = _provision_tasks()
        pattern = self._sweep_pattern(tasks)
        tokens = ["cove-provision-pages", "cove-provision", "cove-provision-1793556804"]

        for epoch in (1793556805, 1793556806):
            stale = [n for n in tokens if re.match(pattern + r"$", n)]
            tokens = [n for n in tokens if n not in stale]
            tokens.append(self._minted_name(tasks, epoch))

        epoch_named = [n for n in tokens if re.match(pattern + r"$", n)]
        assert len(epoch_named) == 1, (
            "two converges must leave exactly one epoch-named provisioning token, "
            f"not grow per run; got {epoch_named}"
        )
        assert "cove-provision-pages" in tokens, "pages provisioning token must survive the sweep"
        assert "cove-provision" in tokens, "the legacy bare token must survive the sweep"

    def test_sweep_tolerates_a_token_already_gone(self):
        tasks = _provision_tasks()
        task = _task_named(tasks, "Revoke provisioning tokens from earlier converges")
        status = task["ansible.builtin.uri"].get("status_code")
        assert status == [204, 404], (
            "a second converge, or two runs racing, must not fail on an already "
            f"deleted token; got status_code={status!r}"
        )

    def test_sweep_authenticates_with_the_cached_admin_password(self):
        tasks = _provision_tasks()
        for fragment in (
            "List access tokens to find provisioning tokens",
            "Revoke provisioning tokens from earlier converges",
        ):
            task = _task_named(tasks, fragment)
            uri = task["ansible.builtin.uri"]
            assert uri.get("url_password") == "{{ admin_password }}", (
                f"{fragment!r} must use the cached admin password; a token cannot "
                "list other tokens"
            )
            assert uri.get("force_basic_auth") is True, (
                f"{fragment!r} must force basic auth, or ansible sends no header "
                "until challenged and the call 401s against the API"
            )
            assert task.get("no_log") is True, (
                f"{fragment!r} carries the admin password and must set no_log"
            )


class TestCheckModePreview:
    """`--check` must preview the play, not die on a healthy Vault.

    `ansible.builtin.uri` and `ansible.builtin.command` declare
    `supports_check_mode=False`, so Ansible skips them under `--check` and
    their registers stay undefined. The seal guard then read
    `vault_health.json.sealed | default(true)` as "sealed", so no preview of
    this play was possible: the operator about to run it against the live
    instance could not dry-run it at all.

    Read-only probes now set `check_mode: false`; mutating steps keep the
    default (skipped), and the play ends the preview before the token mint,
    which is a write every later task depends on.
    """

    PROBES = (
        "Check Vault seal status",
        "Check if tailscale is up",
        "Check 1P forgejo admin item cached",
        "Read admin password from the Vault cache",
        "Detect whether Forgejo is in install mode",
        "List access tokens to find provisioning tokens",
    )
    MUTATING = (
        "Generate provisioning API token",
        "Revoke provisioning tokens from earlier converges",
        "Complete Forgejo install",
        "Cache admin password in Vault",
        "Generate dedicated ed25519 SSH key",
        "Register forgejo-runner",
    )

    def test_read_only_probes_run_under_check_mode(self):
        tasks = _provision_tasks()
        for fragment in self.PROBES:
            task = _task_named(tasks, fragment)
            assert task.get("check_mode") is False, (
                f"{fragment!r} must set `check_mode: false`: it is a read-only "
                "probe, and without it `--check` skips the task, leaves the "
                "register undefined, and the following guard fails on a "
                "healthy instance"
            )

    def test_mutating_tasks_never_force_check_mode_off(self):
        tasks = _provision_tasks()
        for fragment in self.MUTATING:
            task = _task_named(tasks, fragment)
            assert task.get("check_mode") is not False, (
                f"{fragment!r} is a write and must keep the default behavior: "
                "a preview must never mint, revoke, install, or register"
            )

    def test_preview_stops_before_the_mint(self):
        tasks = _provision_tasks()
        names = [str(t.get("name", "")) for t in tasks]
        stop = _task_named(tasks, "Stop the preview before the token mint")
        mint = _task_named(tasks, "Generate provisioning API token")
        assert stop.get("ansible.builtin.meta") == "end_play", (
            "the checkpoint must be meta: end_play"
        )
        assert stop.get("when") == "ansible_check_mode", (
            "the checkpoint must fire only in check mode; a real run must "
            f"continue to the mint, got when={stop.get('when')!r}"
        )
        assert names.index(stop["name"]) < names.index(mint["name"]), (
            "the checkpoint must precede the mint, or the preview ends in an "
            "undefined-variable failure at the next task that needs the token"
        )


@pytest.mark.skipif(
    ANSIBLE_PLAYBOOK is None,
    reason="ansible-playbook is missing from PATH (ansible-core is a dev dependency)",
)
def test_check_mode_passes_the_seal_guard_against_a_healthy_vault(tmp_path):
    """Run the real probe + guard under `--check` against a stub health API.

    Copies the two tasks verbatim from the playbook, points `vault_addr` at a
    local server that answers `{"sealed": false}`, and asserts the check-mode
    run finishes. With `check_mode: false` removed from the probe, the uri is
    skipped, the guard falls back to `default(true)`, and the play fails.
    """
    import http.server
    import json as _json
    import threading

    tasks = _provision_tasks()
    probe = [
        _task_named(tasks, "Check Vault seal status"),
        _task_named(tasks, "Fail if Vault sealed"),
    ]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            body = _json.dumps(
                {"initialized": True, "sealed": False, "version": "1.20.4"}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence the per-request log line
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        playbook = tmp_path / "seal-guard.yml"
        playbook.write_text(
            yaml.safe_dump(
                [
                    {
                        "hosts": "localhost",
                        "gather_facts": False,
                        "vars": {"vault_addr": f"http://127.0.0.1:{port}"},
                        "tasks": probe,
                    }
                ]
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [ANSIBLE_PLAYBOOK, "-i", "localhost,", "-c", "local", "--check", str(playbook)],
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env={**os.environ, "ANSIBLE_NOCOLOR": "1"},
            timeout=180,
            check=False,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert proc.returncode == 0, (
        "a --check run against an unsealed Vault must not fail:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )
    assert "TASK [Fail if Vault sealed]" in proc.stdout
    after = proc.stdout.split("TASK [Fail if Vault sealed]", 1)[1]
    assert "skipping: [localhost]" in after[:300], (
        "the guard must skip on a healthy Vault, not fail; got:\n" + after[:400]
    )


def test_forgejo_trusts_exactly_the_ingress_address():
    """The trusted proxy is the nginx container, not the whole bridge.

    The operator ruled the exact-address option (dec_mlnlo1wcrzbc), and asked
    whether the address can be guaranteed. It can, because the default network
    now declares a subnet and nginx pins an address inside it.
    """
    compose = _load_compose()
    subnet = compose["networks"]["default"]["ipam"]["config"][0]["subnet"]
    assert subnet == "172.28.0.0/24"

    nginx_address = compose["services"]["nginx"]["networks"]["default"]["ipv4_address"]
    trusted = compose["services"]["forgejo"]["environment"][
        "FORGEJO__security__REVERSE_PROXY_TRUSTED_PROXIES"
    ]
    # both are `${VAR:-default}` forms; compare the defaults
    nginx_default = nginx_address.split(":-", 1)[1].rstrip("}")
    trusted_default = trusted.split(":-", 1)[1].rstrip("}")
    assert nginx_default == trusted_default == "172.28.0.10"

    network_prefix = subnet.split("/")[0].rsplit(".", 1)[0]
    assert nginx_default.startswith(network_prefix + "."), (
        "the pinned address must live inside the declared subnet"
    )
    assert trusted_default != "*", "the wildcard must never be the default again"

    # A declared subnet does not reserve the pin: dynamic allocation hands out
    # the lowest free address, so a container started while nginx is down takes
    # 172.28.0.10 and nginx then fails with "Address already in use"
    # (2026-12-15, forgejo-runner held it). ip_range keeps dynamic addresses
    # strictly above the pinned one.
    ip_range = compose["networks"]["default"]["ipam"]["config"][0]["ip_range"]
    assert ipaddress.ip_network(ip_range).subnet_of(ipaddress.ip_network(subnet))
    assert ipaddress.ip_address(nginx_default) not in ipaddress.ip_network(ip_range), (
        "the dynamic pool must never hand out the pinned ingress address"
    )


class TestForgejoSshHostKeyDurability:
    """The forge's SSH host identity must survive a container recreate.

    Forgejo writes its SSH host keys to /data/ssh, and sshd reads them from
    there. That path used to sit on the container's anonymous /data volume, so
    every recreate generated new keys and every client that pinned the old
    fingerprint failed with "REMOTE HOST IDENTIFICATION HAS CHANGED"
    (2026-11-19T00:22, after the container was recreated at 00:17). The host
    keys belong on a host bind next to git/ and gitea/, which already persist.
    """

    HOST_KEY_MOUNT = "${FORGEJO_DATA_ROOT}/forgejo/ssh-host-keys:/data/ssh"

    def test_compose_binds_a_host_directory_for_ssh_host_keys(self):
        volumes = _load_compose()["services"]["forgejo"]["volumes"]
        assert self.HOST_KEY_MOUNT in volumes, (
            "Forgejo's host keys must live on a host bind mount; an anonymous "
            f"/data volume regenerates them on every recreate: {volumes}"
        )

    def test_no_other_volume_targets_data_ssh(self):
        volumes = _load_compose()["services"]["forgejo"]["volumes"]
        targets = [v.split(":")[1] for v in volumes]
        assert targets.count("/data/ssh") == 1, (
            f"exactly one mount may own /data/ssh, got {volumes}"
        )

    def test_bringup_creates_the_host_key_directory(self):
        bringup = (COMPOSE_DIR / "bringup.yml").read_text(encoding="utf-8")
        assert "{{ cove_data_root }}/forgejo/ssh-host-keys" in bringup, (
            "a fresh install must create the host-key directory before compose "
            "starts the container, like forgejo/git and forgejo/gitea"
        )

