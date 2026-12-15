"""Tests for the pinned-artifact inventory (cove.pins) and `cove --sbom`."""

import json
from pathlib import Path

import yaml
from cove.pins import Pin, _classifier, _component_name, _resolve_ref, all_pins

REPO_ROOT = Path(__file__).resolve().parents[2]


def _compose_dir() -> Path:
    """Use the real repo compose dir when present; else a synthetic fixture."""
    if (REPO_ROOT / "compose" / "docker-compose.yml").exists():
        return REPO_ROOT / "compose"
    return _write_synthetic()


def _write_synthetic() -> Path:
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="pins-test-"))
    (tmp / "inventory.yml").write_text("compose: {}\n")
    (tmp / "docker-compose.yml").write_text(
        yaml.safe_dump(
            {
                "services": {
                    "dnsproxy": {
                        "image": "adguard/dnsproxy:v0.86.0@sha256:abc",
                        "command": ["--https-port=8053"],
                    },
                    "web": {"image": "nginx:1.27-alpine"},
                    "floater": {"image": "ghcr.io/org/floater:latest@sha256:xyz"},
                    "built-svc": {
                        "build": {
                            "context": "./svc",
                            "dockerfile": "Dockerfile",
                            "args": {"APP_VERSION": "${APP_VERSION:-1.2.3}"},
                        },
                        "image": "cove-built-svc:1.2.3",
                    },
                }
            }
        )
    )
    svc_dir = tmp / "svc"
    svc_dir.mkdir()
    (svc_dir / "Dockerfile").write_text("FROM node:24-bookworm-slim\nRUN echo hi\n")
    return tmp


def _as_dict(pins: list[Pin]) -> dict[tuple[str, str], Pin]:
    return {(p.name, p.kind): p for p in pins}


def test_resolve_ref_env_default():
    assert _resolve_ref("${ADE_IMAGE:-cove-ade:0.44.0}") == "cove-ade:0.44.0"
    assert _resolve_ref("nginx:1.27-alpine") == "nginx:1.27-alpine"


def test_classifier_kinds():
    assert _classifier("adguard/dnsproxy:v0.86.0@sha256:abc") == "tag+digest"
    assert _classifier("ghcr.io/org/floater:latest@sha256:xyz") == "digest"
    assert _classifier("hashicorp/vault:1.20@sha256:268") == "tag+digest"
    assert _classifier("nginx:1.27-alpine") == "tag"
    assert _classifier("postgres:16-alpine") == "tag"
    assert _classifier("codeberg.org/forgejo/forgejo:15") == "tag"


def test_component_name():
    assert _component_name("data.forgejo.org/forgejo/runner:11") == "runner"
    assert _component_name("nginx:1.27-alpine") == "nginx"
    assert _component_name("ghcr.io/stacklok/toolhive:v0.51.4@sha256:abc") == "toolhive"


def test_inventory_parses_real_compose():
    pins = _as_dict(all_pins(REPO_ROOT / "compose"))
    assert pins[("dnsproxy", "image")].classified == "tag+digest"
    assert pins[("dnsproxy", "image")].ref.startswith("adguard/dnsproxy:v0.86.0@")
    assert pins[("vault", "image")].classified == "tag+digest"
    # group_vars is authoritative: digest comes from there, location reflects it
    assert pins[("vault", "image")].location == "group_vars/all.yml"
    assert pins[("vault", "image")].ref.startswith("openbao/openbao:2.7.")
    assert pins[("forgejo", "image")].location == "group_vars/all.yml"
    assert pins[("ade", "image")].classified == "built"
    assert pins[("ade.BB_APP_VERSION", "dependency")].ref == "0.44.0"
    assert any(p.name == "alpine" and p.kind == "base" for p in pins.values())
    assert any(p.name == "node" and p.kind == "base" for p in pins.values())
    # no latest without digest survives
    for p in pins.values():
        if p.classified == "digest":
            assert ":latest@" in p.ref


def test_pins_module_json_output():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "cove.pins", str(REPO_ROOT / "compose")],
        capture_output=True,
        text=True,
        cwd=cli_dir(),
        check=False,  # returncode asserted below
    )
    assert result.returncode == 0, result.stderr
    inventory = json.loads(result.stdout)
    assert any(p["name"] == "dnsproxy" and p["classified"] == "tag+digest" for p in inventory)


def cli_dir() -> str:
    return str(Path(__file__).resolve().parents[1])


def test_sbom_about_flag_prints_matrix():
    from click.testing import CliRunner

    from cove.cli import app

    fixture = _write_synthetic()
    result = CliRunner(env={"COVE_COMPOSE_DIR": str(fixture)}).invoke(app, ["--sbom"])
    assert result.exit_code == 0, result.output
    assert "dnsproxy" in result.output
    assert "v0.86.0@sha256:abc" in result.output
    assert "scripts/sbom.sh" in result.output


def test_sbom_about_flag_is_about_only():
    """The flag must never mutate: no sbom/ directory is created or written."""
    from click.testing import CliRunner

    from cove.cli import app

    fixture = _write_synthetic()
    result = CliRunner(env={"COVE_COMPOSE_DIR": str(fixture)}).invoke(app, ["--sbom"])
    assert result.exit_code == 0, result.output
    assert not (Path.cwd() / "sbom").exists()
    assert not (fixture / "sbom").exists()


def test_one_inventory_row_per_image_ref():
    """The collector was printed twice until 2026-12-15: `otel_collector` (the
    group var, which carries the digest) and `otel-collector` (the service). One
    image is one row, or an SBOM keyed by either name covers only half of it."""
    pins = all_pins(REPO_ROOT / "compose")
    refs = [p.ref for p in pins if p.kind == "image"]
    duplicated = sorted({ref for ref in refs if refs.count(ref) > 1})

    assert not duplicated, (
        f"image pins whose reference appears more than once: {duplicated}. "
        "group_vars/all.yml is authoritative; a compose row for the same image "
        "must fold into it, not sit beside it under another name."
    )


def test_group_var_image_row_takes_the_service_name():
    """Underscores in the group var, hyphens in the service: the surviving name
    is the service's, because that is what a deployment and an SBOM name."""
    pins = _as_dict(all_pins(REPO_ROOT / "compose"))

    assert ("otel-collector", "image") in pins
    assert ("otel_collector", "image") not in pins
    assert pins[("otel-collector", "image")].location == "group_vars/all.yml"


def test_every_image_pin_has_a_cyclonedx_snapshot():
    """`scripts/release.sh` attaches `sbom/*.cdx.json` to both hosts' releases,
    and nothing failed when one was missing: four image pins shipped without a
    bill of materials until 2026-12-15. Base images (a Dockerfile `FROM`) stay
    exempt, matching `scripts/sbom.sh`, which walks image-kind pins only."""
    pins = all_pins(REPO_ROOT / "compose")
    images = {p.name for p in pins if p.kind == "image"}
    snapshots = {path.name.removesuffix(".cdx.json") for path in (REPO_ROOT / "sbom").glob("*.cdx.json")}

    missing = sorted(images - snapshots)

    assert not missing, (
        f"image pins with no sbom/<name>.cdx.json: {missing}. Build or pull the "
        "image, run `bash scripts/sbom.sh <name>`, and commit the snapshot."
    )


def test_every_snapshot_was_generated_from_the_pinned_ref():
    """A BOM describing the previous tag looks current and is not, which is worse
    than none. Found 2026-12-15: `vault.cdx.json` still described Vault 1.20
    through the whole OpenBao 2.7.2 migration, and `forgejo.cdx.json` described
    tag `15` while the pin had moved to `15.0.11`. Trivy records the exact input
    reference it scanned, so the pin and the BOM can be compared verbatim."""
    pins = {pin.name: pin for pin in all_pins(REPO_ROOT / "compose") if pin.kind == "image"}
    stale = []
    for name, pin in pins.items():
        path = REPO_ROOT / "sbom" / f"{name}.cdx.json"
        if not path.exists():
            continue  # the missing-snapshot test owns that failure
        component = (json.loads(path.read_text()).get("metadata") or {}).get("component") or {}
        if component.get("name") != pin.ref:
            stale.append({"component": name, "sbom": component.get("name"), "pin": pin.ref})

    assert not stale, (
        f"SBOMs generated from a reference that is no longer pinned: {stale}. "
        "Re-run `bash scripts/sbom.sh <name>` after a pin bump; the release "
        "attaches these files as the bill of materials for that image."
    )
