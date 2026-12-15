"""`cove serve` — autostart the cove stack at login.

Registers a `RunAtLoad` LaunchAgent (label `app.cove.serve`) that, at login,
ensures the Docker runtime is reachable, converges the stack with
`cove up --no-provision --non-interactive`, then unseals Vault. It mirrors the
proven `cove update auto` launchd pattern (`cli/cove/update.py`): render a plist
under `~/Library/LaunchAgents/`, `launchctl bootstrap` it into the user's
session, `launchctl bootout` on stop.

It runs at **login, not boot**: the Vault unseal keys live in the login
keychain, which only login authentication unlocks. A boot-time daemon could not
reach them. The agent is a one-shot job, not a daemon.

Design: docs/musings/cove-serve-autostart.md (Decided 2026-10-22).
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from shutil import which

import click

from cove.update import _bootstrap, _bootout, _cove_bin, _plist_path
from cove.vault import unseal_or_warn

LAUNCHD_LABEL = "app.cove.serve"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
LOG_PATH = Path.home() / "Library" / "Logs" / "cove-serve.log"

# The Docker runtime probe window at login. The engine's own login service may
# still be starting when RunAtLoad fires, so probe before giving up — but stay
# bounded: the agent must always terminate.
DOCKER_PROBE_ATTEMPTS = 15
DOCKER_PROBE_INTERVAL_SECONDS = 2.0

# A failed converge is retried, because the failures this agent actually meets
# are boot races (a runtime still starting, a VM still booting, a Vault still
# coming up) and the agent runs exactly once per login. KeepAlive was rejected
# as the mechanism: it retries forever at launchd's throttle, which would spin
# a permanently broken stack, and none of it is testable. Three attempts with
# two waits cover ~2 minutes past the first, then the agent exits 1 and says so.
UP_ATTEMPTS = 3
UP_RETRY_DELAY_SECONDS = (30, 90)


def _stamp() -> str:
    """Local ISO 8601 timestamp, seconds precision, for one log line."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(message: str = "", *, err: bool = False) -> None:
    """Write one timestamped line.

    launchd appends this agent's stdout and stderr verbatim, so an untimestamped
    log is the default. After the 2026-12-15 outage the log's last entry could
    not be placed in time at all (`last reboot` said 00:36, the file's mtime
    said 07:27), and reconstructing the 7 h 30 m window took six reads. Every
    line this module writes carries its own time; `_run_up_streaming` stamps
    the converge's output the same way.
    """
    text = f"{_stamp()} {message}".rstrip()
    click.echo(text, err=err)



def _launchctl(*args: str, check: bool) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["launchctl", *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=check,
    )


def _agent_loaded() -> bool:
    """True when launchd has this label loaded, which is the actual state.

    Asked of launchd (`print <service target>`), never inferred from the plist
    file: the two disagree exactly when a registration half-failed, and that
    disagreement made `cove serve stop` report "not installed" while the agent
    was running (2026-10-27).
    """
    result = _launchctl("print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}", check=False)
    return result.returncode == 0


def _render_plist() -> str:
    cove_bin = _cove_bin()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>ProgramArguments</key>
    <array>
        <string>{cove_bin}</string>
        <string>serve</string>
        <string>run</string>
    </array>
    <key>StandardOutPath</key><string>{LOG_PATH}</string>
    <key>StandardErrorPath</key><string>{LOG_PATH}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>{_plist_path(cove_bin)}</string>
        <key>HOME</key><string>{Path.home()}</string>
    </dict>
</dict>
</plist>
"""


@click.group("serve", help="Autostart the cove stack at login (RunAtLoad agent).")
def serve() -> None:
    """Register a login agent that converges the stack and unseals Vault."""


@serve.command("start")
def serve_start() -> None:
    """Register the login agent (idempotent: re-register replaces it).

    At each login the agent ensures the Docker runtime is reachable, runs
    `cove up --no-provision --non-interactive`, then unseals Vault. One-shot,
    not a daemon; the first real activation is the operator running this.

    Examples:

        cove serve start
    """
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(_render_plist())
    _bootout(LAUNCHD_LABEL)
    _bootstrap(LAUNCHD_LABEL, PLIST_PATH)
    click.echo(f"Login autostart enabled ({PLIST_PATH}).")


@serve.command("stop")
@click.option("--off", "off_", is_flag=True,
              help="Accepted alias, matching `cove update auto --off`.")
def serve_stop(off_: bool) -> None:
    """Unload the login agent and remove its plist.

    Examples:

        cove serve stop

        cove serve stop --off
    """
    _ = off_  # `--off` is an accepted alias; removal is the same either way
    installed = PLIST_PATH.exists()
    loaded = _agent_loaded()
    _bootout(LAUNCHD_LABEL)
    if installed:
        PLIST_PATH.unlink()
    if installed or loaded:
        plist_state = "removed the plist" if installed else "the plist was already absent"
        click.echo(f"Login autostart disabled ({plist_state}; agent unloaded).")
    else:
        click.echo("Login autostart was not installed; nothing to do.")


@serve.command("status")
def serve_status() -> None:
    """Report whether the login agent is installed and loaded.

    Examples:

        cove serve status
    """
    installed = PLIST_PATH.exists()
    loaded = _agent_loaded()
    click.echo(f"plist:   {'installed' if installed else 'absent'} ({PLIST_PATH})")
    click.echo(f"agent:   {'loaded' if loaded else 'not loaded'}")
    if installed and not loaded:
        click.echo("Run `cove serve start` to (re)load it.")


def _docker_daemon_answers() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # A runtime that cannot answer `docker info` inside 15 s is not up yet.
        # Letting the timeout escape ended the agent with a traceback instead of
        # retrying the probe (2026-12-15), so it counts as "no answer".
        return False
    return result.returncode == 0


def _wait_for_docker(*, attempts: int) -> bool:
    """Bounded poll for a Docker daemon. Returns True as soon as one answers."""
    for attempt in range(attempts):
        if _docker_daemon_answers():
            return True
        if attempt < attempts - 1:
            time.sleep(DOCKER_PROBE_INTERVAL_SECONDS)
    return False


def _ensure_docker_runtime() -> bool:
    """True when a Docker daemon answers.

    Probe first; fall back to `colima start` once **only** when nothing answers,
    so a healthy non-Colima engine (OrbStack, Docker Desktop) is never displaced.
    """
    if _wait_for_docker(attempts=DOCKER_PROBE_ATTEMPTS):
        return True
    if which("colima"):
        click.echo("No Docker daemon answered; starting Colima...")
        subprocess.run(
            ["colima", "start"], stdin=subprocess.DEVNULL, check=False
        )
        return _wait_for_docker(attempts=DOCKER_PROBE_ATTEMPTS)
    return False


def _run_up_streaming() -> int:
    """Converge the stack, echoing every line of `cove up` with a timestamp.

    `cove up` is long and chatty (Ansible output), so its stdout and stderr are
    merged and read line by line; each line is stamped as it arrives, which is
    what makes `cove-serve.log` placeable in time. Returns the exit status.
    """
    proc = subprocess.Popen(
        [_cove_bin(), "up", "--no-provision", "--non-interactive"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    for line in proc.stdout or []:
        text = line.rstrip("\n")
        if text.strip():
            _log(text)
        else:
            click.echo()
    return proc.wait()


@serve.command("run", hidden=True)
def serve_run() -> None:
    """The login agent payload: ensure the runtime, converge, unseal.

    Hidden: this is what the LaunchAgent invokes (`cove serve run`), not an
    operator command. Bounded and non-interactive by construction.
    """
    _log("Login autostart starting (Docker runtime, then converge).")
    if not _ensure_docker_runtime():
        _log(
            "WARNING: No Docker daemon answered; cannot autostart the stack. "
            "Start the engine (Docker Desktop, OrbStack, or `colima start`) "
            "and run `cove serve run` again.",
            err=True,
        )
        raise SystemExit(1)

    up_ok = False
    unsealed_ok = False
    for attempt in range(1, UP_ATTEMPTS + 1):
        _log(
            f"Converging (attempt {attempt}/{UP_ATTEMPTS}): "
            "`cove up --no-provision --non-interactive`"
        )
        rc = _run_up_streaming()
        up_ok = rc == 0
        if not up_ok:
            _log(
                f"WARNING: `cove up` exited {rc}; the stack may be incomplete. "
                "Check `cove status`.",
                err=True,
            )
        unsealed_ok = unseal_or_warn(context="Vault")
        if up_ok and unsealed_ok:
            break
        if attempt < UP_ATTEMPTS:
            delay = UP_RETRY_DELAY_SECONDS[attempt - 1]
            _log(
                f"Retrying in {delay}s: this agent gets one run per login, and "
                "the failures it meets are boot races that a second attempt clears."
            )
            time.sleep(delay)

    if not (up_ok and unsealed_ok):
        _log("Login autostart FAILED: see the warnings above.", err=True)
        raise SystemExit(1)
    _log("Login autostart complete: stack converged, Vault unsealed.")
