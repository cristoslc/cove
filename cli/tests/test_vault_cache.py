"""Tests for vault_cache module."""

import ssl
from unittest.mock import patch, MagicMock, call

import pytest

from cove import local_cache, vault_cache
from kv_v2_fake import KVv2Fake


class TestVaultAddrDefault:
    """RED: the CLI default must point at the reachable ingress, not an
    unpublished port on the host loopback."""

    def test_default_addr_is_vault_cove_https(self):
        assert vault_cache.VAULT_ADDR_DEFAULT == "https://vault.cove.local/"

    def test_vault_addr_respects_env_override(self, monkeypatch):
        monkeypatch.setenv("VAULT_ADDR", "http://override.example:8200")
        assert vault_cache._vault_addr() == "http://override.example:8200"

    def test_vault_addr_falls_back_to_default_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("VAULT_ADDR", raising=False)
        assert vault_cache._vault_addr() == "https://vault.cove.local/"


class TestVaultPutOpRef:
    """RED: vault_put_op_ref must fetch from 1Password and write to Vault when uncached."""

    def test_put_fetches_from_op_and_writes_to_vault_when_uncached(self):
        op_ref = "op://Private/Test Item/password"
        secret_value = "s3cret-password"

        with patch("cove.vault_cache.local_cache.get", return_value=None), \
             patch("cove.vault_cache.vault_get_cached", return_value=None), \
             patch("cove.vault_cache._op_read", return_value=secret_value) as mock_op_read, \
             patch("cove.vault_cache._vault_write") as mock_vault_write, \
             patch("cove.vault_cache.local_cache.put") as mock_local_put:

            result = vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

            mock_op_read.assert_called_once_with(op_ref)
            mock_vault_write.assert_called_once_with(op_ref, secret_value)
            mock_local_put.assert_called_once_with(op_ref, secret_value)
            assert result == secret_value

    def test_put_writes_op_ref_as_external_reference_to_vault(self):
        op_ref = "op://Private/My Vault/api-key"
        secret_value = "sk-abcdef123"

        with patch("cove.vault_cache.local_cache.get", return_value=None), \
             patch("cove.vault_cache.vault_get_cached", return_value=None), \
             patch("cove.vault_cache._op_read", return_value=secret_value), \
             patch("cove.vault_cache._vault_write") as mock_vault_write:

            vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

            mock_vault_write.assert_called_once_with(op_ref, secret_value)

    def test_put_force_refresh_skips_caches(self):
        op_ref = "op://Private/Test Item/token"
        secret_value = "fresh-token-999"

        with patch("cove.vault_cache.local_cache.get") as mock_local_get, \
             patch("cove.vault_cache.vault_get_cached") as mock_vault_get, \
             patch("cove.vault_cache._op_read", return_value=secret_value), \
             patch("cove.vault_cache._vault_write"), \
             patch("cove.vault_cache.local_cache.put"):

            vault_cache.vault_put_op_ref(op_ref, force_refresh=True)

            mock_local_get.assert_not_called()
            mock_vault_get.assert_not_called()

    def test_put_always_rereads_op_when_local_cache_is_stale(self):
        """RED (cove issue #93): after a downstream 1Password rotation a bare
        vault-put must flow the freshly read value through the read path into
        both caches, never return the locally cached stale value with rc 0."""
        op_ref = "op://Private/Test Item/host"
        stale_local = "stale-local-value-a"
        fresh_from_op = "fresh-1password-value-b"

        with patch("cove.vault_cache.local_cache.get", return_value=stale_local), \
             patch("cove.vault_cache._op_read", return_value=fresh_from_op) as mock_op_read, \
             patch("cove.vault_cache._vault_write") as mock_vault_write, \
             patch("cove.vault_cache.local_cache.put") as mock_local_put:

            result = vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

            mock_op_read.assert_called_once_with(op_ref)
            mock_vault_write.assert_called_once_with(op_ref, fresh_from_op)
            mock_local_put.assert_called_once_with(op_ref, fresh_from_op)
            assert result == fresh_from_op
            assert result != stale_local, (
                "vault-put reported success while the cache kept the stale value"
            )

    def test_put_always_rereads_op_when_vault_cache_is_stale(self):
        """RED (cove issue #93): a Vault-cache hit must not short-circuit the
        1Password read either; the freshly read value must overwrite it."""
        op_ref = "op://Private/Test Item/username"
        stale_vault = "stale-vault-value-a"
        fresh_from_op = "fresh-1password-value-b"

        with patch("cove.vault_cache.local_cache.get", return_value=None), \
             patch("cove.vault_cache.vault_get_cached", return_value=stale_vault) as mock_vault_get, \
             patch("cove.vault_cache._op_read", return_value=fresh_from_op) as mock_op_read, \
             patch("cove.vault_cache._vault_write") as mock_vault_write, \
             patch("cove.vault_cache.local_cache.put") as mock_local_put:

            result = vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

            mock_op_read.assert_called_once_with(op_ref)
            mock_vault_write.assert_called_once_with(op_ref, fresh_from_op)
            mock_local_put.assert_called_once_with(op_ref, fresh_from_op)
            assert result == fresh_from_op, (
                "vault-put returned the Vault-cached stale value instead of "
                "re-reading 1Password"
            )
            # No cached-skip path may exist: vault-put is sync-from-1Password.
            mock_vault_get.assert_not_called()

    def test_put_raises_on_op_read_failure(self):
        op_ref = "op://Private/Bad Vault/missing-field"

        with patch("cove.vault_cache.local_cache.get", return_value=None), \
             patch("cove.vault_cache.vault_get_cached", return_value=None), \
             patch("cove.vault_cache._op_read", side_effect=RuntimeError("op failed")):

            with pytest.raises(RuntimeError, match="op failed"):
                vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

    def test_put_cached_value_with_op_failure_raises_and_leaves_cache_intact(self):
        """RED (cove issue #93, inverse edge): a 1Password read FAILURE during
        vault-put must raise (non-zero at the CLI), never silently fall back to
        reporting the cached value as success, and leave both caches intact."""
        op_ref = "op://Private/Test Item/token"
        cached_value = "cached-value-before-rotation"

        with patch("cove.vault_cache.local_cache.get", return_value=cached_value), \
             patch("cove.vault_cache._op_read", side_effect=RuntimeError("op read failed")) as mock_op_read, \
             patch("cove.vault_cache._vault_write") as mock_vault_write, \
             patch("cove.vault_cache.local_cache.put") as mock_local_put:

            with pytest.raises(RuntimeError, match="op read failed"):
                vault_cache.vault_put_op_ref(op_ref, force_refresh=False)

            mock_op_read.assert_called_once_with(op_ref)
            mock_vault_write.assert_not_called()
            mock_local_put.assert_not_called()


class TestVaultTLSContext:
    """RED: requests to https://vault.cove/ must verify against the cove root CA,
    not the system trust store (which on a fresh box may not have it installed)."""

    def test_ssl_context_loads_cove_root_ca(self, monkeypatch):
        import tempfile
        from pathlib import Path

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        from datetime import datetime, timedelta, timezone

        key = ec.generate_private_key(ec.SECP256R1())
        subject = issuer = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "test-cove-root-ca")]
        )
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
            .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        ca_bytes = cert.public_bytes(serialization.Encoding.PEM)

        with tempfile.TemporaryDirectory() as d:
            cafile = Path(d) / "rootCA.pem"
            cafile.write_bytes(ca_bytes)
            monkeypatch.setattr(
                "cove.vault_cache._cove_ca_path", lambda: cafile
            )
            ctx = vault_cache._vault_ssl_context()
            assert isinstance(ctx, ssl.SSLContext)
            assert ctx.verify_mode == ssl.CERT_REQUIRED

    def test_vault_request_passes_ssl_context_to_urlopen(self, monkeypatch):
        monkeypatch.setenv("VAULT_ADDR", "https://vault.cove")
        monkeypatch.setattr("cove.vault_cache._vault_token", lambda: "tok")
        monkeypatch.setattr(
            "cove.vault_cache._vault_ssl_context",
            lambda: ssl.create_default_context(),
        )
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = mock_urlopen.return_value.__enter__.return_value
            mock_resp.status = 200
            mock_resp.read.return_value = b'{"data": {"data": {"value": "v"}}}'
            vault_cache.vault_get_cached("op://Private/Item/field")
            args, kwargs = mock_urlopen.call_args
            assert "context" in kwargs, "urlopen must be called with an SSL context"
            assert isinstance(kwargs["context"], ssl.SSLContext)

    def test_vault_request_url_has_no_double_slash(self, monkeypatch):
        """The default VAULT_ADDR ends with a trailing slash
        ('https://vault.cove.local/'). _vault_request must NOT produce a
        double-slash URL ('https://vault.cove.local//v1/...'), which Vault
        rejects with HTTP 404. Regression: the auto-gen APP_KEY flow failed
        with 'Vault write failed ... HTTP 404' because of this."""
        monkeypatch.setenv("VAULT_ADDR", "https://vault.cove.local/")
        monkeypatch.setattr("cove.vault_cache._vault_token", lambda: "tok")
        monkeypatch.setattr(
            "cove.vault_cache._vault_ssl_context",
            lambda: ssl.create_default_context(),
        )
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = mock_urlopen.return_value.__enter__.return_value
            mock_resp.status = 200
            mock_resp.read.return_value = b'{"data": {"data": {"value": "v"}}}'
            vault_cache.vault_get_cached("op://Private/Item/field")
            args, kwargs = mock_urlopen.call_args
            url = args[0].full_url if args else kwargs.get("url", "")
            assert "//v1/" not in url, (
                f"URL must not contain a double slash before /v1/, got: {url}"
            )


REF = "op://Private/Test Item/password"
OTHER_REF = "op://Private/Other Item/token"
META_PATH = "secret/metadata/op-cache/private/test-item/password"


@pytest.fixture()
def local_store(monkeypatch, tmp_path):
    """Point the file cache at a temp dir so a test never reads the real one."""
    monkeypatch.setattr(local_cache, "_CACHE_DIR", tmp_path / "cove")
    monkeypatch.setattr(local_cache, "_CACHE_FILE", tmp_path / "cove" / "op-cache.json")


@pytest.fixture()
def kv(monkeypatch):
    """Replace the Vault HTTP seam with the in-memory KV v2 fake."""
    fake = KVv2Fake()
    monkeypatch.setattr(vault_cache, "_vault_request", fake.request)
    return fake


class TestVaultForget:
    def test_forget_deletes_metadata_not_the_soft_delete_path(self, kv):
        """A data-path DELETE is a soft delete an undelete can reverse, so the
        verb must destroy the metadata instead."""
        vault_cache._vault_write(REF, "value")

        assert vault_cache.vault_forget(REF) is True

        assert ("DELETE", META_PATH) in kv.calls
        assert not any(
            method == "DELETE" and path.startswith("secret/data/")
            for method, path in kv.calls
        )
        assert vault_cache.vault_get_cached(REF) is None
        assert META_PATH.split("/metadata/", 1)[1] not in kv.meta

    def test_forget_is_idempotent_on_an_absent_ref(self, kv):
        vault_cache._vault_write(REF, "value")

        assert vault_cache.vault_forget(REF) is True
        assert vault_cache.vault_forget(REF) is False

    def test_forget_raises_when_the_metadata_read_fails(self, monkeypatch):
        def boom(method, path, body=None, _allow_retry=True):
            return 500, {"errors": ["storage unavailable"]}

        monkeypatch.setattr(vault_cache, "_vault_request", boom)
        with pytest.raises(RuntimeError, match="metadata read failed"):
            vault_cache.vault_forget(REF)


class TestForgetOpRef:
    def test_clears_both_stores(self, kv, local_store):
        local_cache.put(REF, "value")
        vault_cache._vault_write(REF, "value")

        assert vault_cache.forget_op_ref(REF) == (True, True)

        assert local_cache.get(REF) is None
        assert vault_cache.vault_get_cached(REF) is None

    def test_absent_ref_reports_both_stores_untouched(self, kv, local_store):
        assert vault_cache.forget_op_ref(REF) == (False, False)

    def test_vault_failure_leaves_the_local_copy_readable(self, monkeypatch, local_store):
        """Order matters: a Vault error must fail loud while the value still
        resolves, not leave a half-purged cache reported as success."""
        local_cache.put(REF, "value")

        def boom(method, path, body=None, _allow_retry=True):
            return 500, {"errors": ["storage unavailable"]}

        monkeypatch.setattr(vault_cache, "_vault_request", boom)
        with pytest.raises(RuntimeError):
            vault_cache.forget_op_ref(REF)

        assert local_cache.get(REF) == "value"


class TestVaultListRefs:
    def test_returns_the_stored_ref_spelling(self, kv):
        vault_cache._vault_write(REF, "one")
        vault_cache._vault_write(OTHER_REF, "two")

        assert vault_cache.vault_list_refs() == sorted([REF, OTHER_REF])

    def test_empty_store_lists_nothing(self, kv):
        assert vault_cache.vault_list_refs() == []

    def test_non_latest_versions_are_not_resurrected(self, kv):
        """Forgetting destroys metadata, so a later write starts at version 1."""
        vault_cache._vault_write(REF, "value")
        vault_cache.vault_forget(REF)
        vault_cache._vault_write(REF, "value-again")

        assert kv.versions["op-cache/private/test-item/password"] == 1
        assert vault_cache.vault_list_refs() == [REF]

    def test_entry_without_a_stored_ref_falls_back_to_its_slug_path(self, kv):
        """Entries written before `op_ref` was stored cannot be spelled as they
        were cached; the slug path still addresses the same Vault entry."""
        kv.meta["op-cache/homelab/bytqxintw43bgcmcub5rf67jye/password"] = {}

        assert vault_cache.vault_list_refs() == [
            "op://homelab/bytqxintw43bgcmcub5rf67jye/password"
        ]

    def test_the_derived_ref_forgets_the_same_vault_path(self, kv):
        kv.meta["op-cache/homelab/bytqxintw43bgcmcub5rf67jye/password"] = {}
        derived = vault_cache.vault_list_refs()[0]

        assert vault_cache.vault_forget(derived) is True
        assert "op-cache/homelab/bytqxintw43bgcmcub5rf67jye/password" not in kv.meta

    def test_soft_deleted_residual_is_listed_and_forgettable(self, kv):
        """A data-path soft delete leaves metadata behind; enumeration must
        surface it rather than hide the leftover."""
        vault_cache._vault_write(REF, "value")
        kv.request("DELETE", "secret/data/op-cache/private/test-item/password")

        assert vault_cache.vault_list_refs() == ["op://private/test-item/password"]
        assert vault_cache.vault_forget("op://private/test-item/password") is True
        assert "op-cache/private/test-item/password" not in kv.meta
