"""Pins against anonymous-volume leaks from image-declared VOLUMEs.

Two images in the stack declare a VOLUME at their data root: Forgejo at /data
and Bifrost at /app/data. Compose that bind-mounts only subpaths of that root,
without mounting the root path itself, makes Docker mint a fresh anonymous
64-hex volume on every recreate. Measured on 2026-11-30: five orphans from the
Forgejo service and thirty from Bifrost (about 1.2 GB), each with no name and
no owner once the container is gone.

The fix is a named volume at the root path with the state-bearing subpaths
still bound underneath. These pins fail if either mount or its declaration is
removed, because the leak returns silently: nothing breaks, volumes just pile
up.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = REPO_ROOT / "compose" / "docker-compose.yml"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def test_forgejo_mounts_the_volume_root_its_image_declares() -> None:
    volumes = _compose()["services"]["forgejo"]["volumes"]
    assert "forgejo-data:/data" in volumes, (
        "the Forgejo image declares VOLUME /data; without a mount at that exact "
        "path every recreate leaves an anonymous volume behind"
    )


def test_bifrost_mounts_the_volume_root_its_image_declares() -> None:
    volumes = _compose()["services"]["bifrost"]["volumes"]
    assert "bifrost-data:/app/data" in volumes, (
        "the Bifrost image declares VOLUME /app/data; binding only the two "
        "config files leaves the directory on an anonymous volume per recreate"
    )


def test_the_named_volumes_are_declared_at_the_top_level() -> None:
    declared = _compose().get("volumes") or {}
    for name in ("forgejo-data", "bifrost-data"):
        assert name in declared, f"{name} must be declared under the top-level volumes"


def test_the_state_bearing_binds_still_sit_under_the_roots() -> None:
    services = _compose()["services"]
    forgejo = services["forgejo"]["volumes"]
    bifrost = services["bifrost"]["volumes"]
    assert "${FORGEJO_DATA_ROOT}/forgejo/gitea:/data/gitea" in forgejo
    assert "${FORGEJO_DATA_ROOT}/forgejo/ssh-host-keys:/data/ssh" in forgejo
    assert "${COVE_DATA_ROOT}/bifrost/config.json:/app/data/config.json:ro" in bifrost
    assert "${COVE_DATA_ROOT}/bifrost/config.db:/app/data/config.db" in bifrost
