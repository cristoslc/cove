"""Boot-time tolerance of the `docker ps` probe inside `cove up`.

Regression suite for the 2026-12-15 outage. The login agent
(`cove serve run`, one run per login) called `cove up`, whose first Docker call
was `docker ps` with a 15 s timeout. OrbStack had answered `docker info` but had
not finished starting, so the probe raised `TimeoutExpired`, the bring-up
aborted, and the stack was left half up with Vault sealed: forge HTTPS was dead
for 7 h 30 m and nothing retried.

Two properties are pinned here:

1. A slow runtime is retried with backoff, so one `docker ps` that outlasts 15 s
   no longer ends the whole converge.
2. When every attempt fails, the caller gets `None` and a WARNING naming what
   it is skipping. The probes must not raise, and they must not pretend an empty
   Docker world with no words said.
"""

import subprocess

import pytest

from cove import cli as cli_mod


@pytest.fixture()
def docker_ps(monkeypatch):
    """Drive `_docker_ps_names` with scripted `docker ps` outcomes.

    `outcomes` is consumed in order; each item is either an exception instance
    to raise, a (returncode, stdout, stderr) tuple, or "ok" shorthand for a
    healthy listing. Every attempt and every sleep is recorded.
    """

    class World:
        def __init__(self):
            self.calls: list = []
            self.sleeps: list = []
            self.outcomes: list = []

    world = World()
    monkeypatch.setattr(cli_mod.time, "sleep", lambda s: world.sleeps.append(s))

    def fake_run(argv, *a, **kw):
        world.calls.append((list(argv), kw))
        item = world.outcomes.pop(0) if world.outcomes else "ok"
        if isinstance(item, BaseException):
            raise item
        if item == "ok":
            return subprocess.CompletedProcess(argv, 0, stdout="cove-nginx\n", stderr="")
        rc, out, err = item
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)

    monkeypatch.setattr(cli_mod.subprocess, "run", fake_run)

    world.timeout = lambda: subprocess.TimeoutExpired(cmd="docker ps", timeout=15)
    return world


class TestDockerPsRetriesASlowRuntime:
    def test_a_timed_out_probe_is_retried_and_the_names_still_arrive(self, docker_ps):
        docker_ps.outcomes = [docker_ps.timeout()]

        names = cli_mod._docker_ps_names(purpose="testing")

        assert names == ["cove-nginx"]
        assert len(docker_ps.calls) == 2
        assert docker_ps.sleeps == [2.0], "one retry must wait the first backoff"

    def test_the_backoff_grows_across_attempts(self, docker_ps):
        docker_ps.outcomes = [
            docker_ps.timeout(),
            docker_ps.timeout(),
            docker_ps.timeout(),
        ]

        assert cli_mod._docker_ps_names(purpose="testing") == ["cove-nginx"]
        assert docker_ps.sleeps == [2.0, 4.0, 8.0]

    def test_a_healthy_runtime_costs_one_call_and_no_sleep(self, docker_ps):
        cli_mod._docker_ps_names(purpose="testing")

        assert len(docker_ps.calls) == 1
        assert docker_ps.sleeps == []

    def test_a_refusing_daemon_is_retried_too(self, docker_ps):
        """A starting runtime can also answer with a non-zero status; the
        incident's shape was a timeout, but the same boot window produces
        `Cannot connect to the Docker daemon`."""
        docker_ps.outcomes = [(1, "", "Cannot connect to the Docker daemon")]

        assert cli_mod._docker_ps_names(purpose="testing") == ["cove-nginx"]
        assert len(docker_ps.calls) == 2


class TestExhaustedAttemptsWarnAndDoNotRaise:
    def test_all_attempts_timing_out_returns_none_with_a_named_warning(
        self, docker_ps, capsys
    ):
        docker_ps.outcomes = [docker_ps.timeout() for _ in range(4)]

        assert cli_mod._docker_ps_names(purpose="reconciling the optionals") is None

        err = capsys.readouterr().err
        assert "WARNING: `docker ps` timed out after 15s" in err
        assert "attempt 4/4" in err
        assert "reconciling the optionals is skipped for this run" in err

    def test_the_failure_is_reported_with_the_daemon_message(self, docker_ps, capsys):
        docker_ps.outcomes = [(1, "", "Cannot connect to the Docker daemon")] * 4

        assert cli_mod._docker_ps_names(purpose="testing") is None
        assert "Cannot connect to the Docker daemon" in capsys.readouterr().err

    def test_optional_profile_detection_returns_empty_instead_of_raising(
        self, docker_ps, capsys
    ):
        """The exact 2026-12-15 traceback: `_detect_running_optional_profiles`
        propagated `TimeoutExpired` out of `cove up` and ended the bring-up."""
        docker_ps.outcomes = [docker_ps.timeout() for _ in range(4)]

        assert cli_mod._detect_running_optional_profiles() == []
        assert "skipped for this run" in capsys.readouterr().err

    def test_running_container_enumeration_returns_empty_instead_of_raising(
        self, docker_ps, capsys
    ):
        docker_ps.outcomes = [docker_ps.timeout() for _ in range(4)]

        assert cli_mod._running_compose_containers() == []
        assert "skipped for this run" in capsys.readouterr().err


class TestFailLoudStillApplies:
    def test_a_missing_docker_binary_is_not_swallowed(self, docker_ps):
        """Tolerating a slow runtime is not tolerating no runtime. A machine
        without `docker` on PATH is a broken install, and retrying it four times
        with backoff would only delay the error."""
        docker_ps.outcomes = [FileNotFoundError("docker")]

        with pytest.raises(FileNotFoundError):
            cli_mod._docker_ps_names(purpose="testing")
        assert len(docker_ps.calls) == 1
