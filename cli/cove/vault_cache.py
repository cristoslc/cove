"""Vault-backed cache for 1Password op:// references."""

import json
import os
import platform
import re
import ssl
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from cove import local_cache


VAULT_ADDR_DEFAULT = "https://vault.cove.local/"
VAULT_KV_MOUNT = "secret"
VAULT_OP_CACHE_PREFIX = "op-cache"


def parse_op_ref(ref: str) -> tuple[str, str, str]:
    if not ref.startswith("op://"):
        raise ValueError(f"Not an op:// reference: {ref!r}")
    parts = ref[len("op://") :].split("/")
    if len(parts) < 3:
        raise ValueError(f"op:// reference must have vault/item/field: {ref!r}")
    return parts[0], parts[1], "/".join(parts[2:])


def _slugify(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"[^a-z0-9_-]+", "-", s)
    s = re.sub(r"-+", "-", s)
    return s.strip("-")


def op_ref_to_vault_path(ref: str) -> str:
    vault, item, field = parse_op_ref(ref)
    return (
        f"{VAULT_KV_MOUNT}/data/{VAULT_OP_CACHE_PREFIX}"
        f"/{_slugify(vault)}/{_slugify(item)}/{_slugify(field)}"
    )


def op_ref_to_vault_metadata_path(ref: str) -> str:
    """The KV v2 metadata path for a reference (destroy lives here, not on data)."""
    vault, item, field = parse_op_ref(ref)
    return (
        f"{VAULT_KV_MOUNT}/metadata/{VAULT_OP_CACHE_PREFIX}"
        f"/{_slugify(vault)}/{_slugify(item)}/{_slugify(field)}"
    )


def _vault_addr() -> str:
    return os.environ.get("VAULT_ADDR", VAULT_ADDR_DEFAULT)


def _cove_ca_path() -> Path:
    """Return the path to the cove root CA certificate used for TLS verification."""
    from cove.certs import ca_path

    return ca_path() / "rootCA.pem"


def _vault_ssl_context() -> ssl.SSLContext:
    """Build an SSL context that verifies against the cove root CA.

    Falls back to the system trust store if the cove CA file is missing
    (e.g. before ``cove certs ensure-ca`` has run).
    """
    ctx = ssl.create_default_context()
    ca = _cove_ca_path()
    if ca.is_file():
        ctx.load_verify_locations(cafile=str(ca))
    return ctx


def _vault_token() -> str:
    tok = os.environ.get("VAULT_TOKEN")
    if tok:
        return tok
    from cove.constants import vault_keystore_prefix

    token_service = f"{vault_keystore_prefix()}/root-token"
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if platform.system() == "Darwin":
        cmd = [
            "security",
            "find-generic-password",
            "-a",
            user,
            "-s",
            token_service,
            "-w",
        ]
    else:
        cmd = [
            "secret-tool",
            "lookup",
            "service",
            token_service,
            "account",
            user,
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise RuntimeError(
            "No Vault token. Set VAULT_TOKEN or run bootstrap_vault.yml first.\n"
            f"Tried: {' '.join(cmd)}\n"
            f"stderr: {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _vault_request(
    method: str, path: str, body: Optional[dict] = None, _allow_retry: bool = True
) -> tuple[int, dict]:
    url = f"{_vault_addr().rstrip('/')}/v1/{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Vault-Token", _vault_token())
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, context=_vault_ssl_context()) as resp:
            content = resp.read().decode()
            return resp.status, (json.loads(content) if content else {})
    except urllib.error.HTTPError as e:
        if e.code == 503 and _allow_retry:
            from cove import vault_unseal

            vault_unseal.ensure_unsealed()
            return _vault_request(method, path, body, _allow_retry=False)
        content = e.read().decode()
        try:
            parsed = json.loads(content) if content else {}
        except json.JSONDecodeError:
            parsed = {"error": content}
        return e.code, parsed


def vault_get_cached(op_ref: str) -> Optional[str]:
    path = op_ref_to_vault_path(op_ref)
    status, body = _vault_request("GET", path)
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError(f"Vault read failed at {path}: HTTP {status} {body}")
    return body.get("data", {}).get("data", {}).get("value")


def _vault_write(op_ref: str, value: str) -> None:
    path = op_ref_to_vault_path(op_ref)
    status, body = _vault_request(
        "POST",
        path,
        {
            "data": {"value": value, "op_ref": op_ref},
        },
    )
    if status not in (200, 204):
        raise RuntimeError(f"Vault write failed at {path}: HTTP {status} {body}")


def vault_forget(op_ref: str) -> bool:
    """Destroy a reference's cache entry in Vault; True when an entry existed.

    Deletes the KV v2 **metadata**, not the data path. A data-path DELETE is a
    soft delete: the next read answers 404, but the version is still there and
    an `undelete` with its version number brings the value back (verified
    against OpenBao 2.7.2 on 2026-12-10). Metadata deletion removes every
    version and the metadata itself, so nothing can resurrect the value.

    Presence is read from metadata because KV v2 answers 204 to a metadata
    DELETE whether or not the path existed; the GET is what makes "not cached"
    truthful.
    """
    path = op_ref_to_vault_metadata_path(op_ref)
    status, body = _vault_request("GET", path)
    if status == 404:
        return False
    if status != 200:
        raise RuntimeError(f"Vault metadata read failed at {path}: HTTP {status} {body}")
    status, body = _vault_request("DELETE", path)
    if status not in (200, 204):
        raise RuntimeError(f"Vault delete failed at {path}: HTTP {status} {body}")
    return True


def forget_op_ref(op_ref: str) -> tuple[bool, bool]:
    """Remove a reference from both stores; returns (local_removed, vault_removed).

    Vault goes first and the local file second, because a Vault failure must
    leave the local copy readable: the command then fails loud while the value
    still resolves, instead of reporting a partial purge as success.
    """
    vault_removed = vault_forget(op_ref)
    local_removed = local_cache.delete(op_ref)
    return local_removed, vault_removed


def _vault_list(path: str) -> list[str]:
    """One KV v2 metadata listing level; a missing folder is empty, not an error."""
    status, body = _vault_request("GET", f"{path}?list=true")
    if status == 404:
        return []
    if status != 200:
        raise RuntimeError(f"Vault list failed at {path}: HTTP {status} {body}")
    return sorted(body.get("data", {}).get("keys", []))


def vault_list_refs() -> list[str]:
    """Every reference cached in Vault, spelled as it was cached when possible.

    KV v2 listings return slugs, which cannot be turned back into the original
    title, so each leaf is read for its stored `op_ref`. Entries written before
    that field existed (and soft-deleted residuals, whose data no longer reads)
    fall back to the slug path as `op://vault/item/field`: that spelling
    slugifies back to the same Vault path, so `vault-forget` still addresses
    the entry. Values are read by the Vault API but never returned or printed
    here.
    """
    root = f"{VAULT_KV_MOUNT}/metadata/{VAULT_OP_CACHE_PREFIX}"
    found: set[str] = set()
    for vault_key in _vault_list(root):
        vault_path = f"{root}/{vault_key.rstrip('/')}"
        for item_key in _vault_list(vault_path):
            item_path = f"{vault_path}/{item_key.rstrip('/')}"
            for field_key in _vault_list(item_path):
                if field_key.endswith("/"):
                    raise RuntimeError(
                        f"Unexpected nested cache folder at {item_path}/{field_key}; "
                        "the cache layout is exactly vault/item/field"
                    )
                meta_path = f"{item_path}/{field_key}"
                vault_slug, item_slug, field_slug = meta_path[len(root) + 1 :].split("/")
                derived = f"op://{vault_slug}/{item_slug}/{field_slug}"
                status, body = _vault_request(
                    "GET", meta_path.replace("/metadata/", "/data/", 1)
                )
                if status == 404:
                    found.add(derived)
                    continue
                if status != 200:
                    raise RuntimeError(
                        f"Vault read failed at {meta_path}: HTTP {status} {body}"
                    )
                stored = body.get("data", {}).get("data", {}).get("op_ref")
                found.add(stored or derived)
    return sorted(found)


def _op_read(op_ref: str) -> str:
    """Resolve a reference through the provider seam.

    The store is the seam for readers; the provider is the seam for filling it.
    A scoped service account selects the unattended SDK path, otherwise the
    interactive CLI path is used.
    """
    from cove.secret_providers import read_secret

    return read_secret(op_ref)


def vault_put_op_ref(op_ref: str, force_refresh: bool = False) -> str:
    """Sync the referenced 1Password value into the cove caches.

    Contract (cove issue #93): ALWAYS re-reads 1Password, then writes the
    freshly read value to Vault and the local cache. Never consults the
    caches on the way in; a cached value must not short-circuit the sync,
    which is how a stale value survived upstream rotations with rc 0.
    ``force_refresh`` is accepted for backward compatibility and is now
    redundant: there is no cached-skip path left to bypass. Skip-if-cached
    semantics belong on read paths (``vault_get_cached``) only.
    """
    value = _op_read(op_ref)
    _vault_write(op_ref, value)
    local_cache.put(op_ref, value)
    return value
