"""Unit tests for the local op:// cache's delete and refs surface."""

import stat

import pytest

from cove import local_cache

REF = "op://Private/Test Item/password"
OTHER_REF = "op://Private/Other Item/token"


@pytest.fixture()
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(local_cache, "_CACHE_DIR", tmp_path / "cove")
    monkeypatch.setattr(local_cache, "_CACHE_FILE", tmp_path / "cove" / "op-cache.json")
    return tmp_path / "cove" / "op-cache.json"


def test_put_get_delete_roundtrip(store):
    local_cache.put(REF, "value")
    assert local_cache.get(REF) == "value"

    assert local_cache.delete(REF) is True
    assert local_cache.get(REF) is None


def test_delete_absent_ref_reports_false_and_leaves_the_file(store):
    local_cache.put(REF, "value")

    assert local_cache.delete(OTHER_REF) is False
    assert local_cache.get(REF) == "value"


def test_delete_absent_ref_without_a_file_creates_nothing(store):
    assert local_cache.delete(REF) is False
    assert not store.exists()


def test_refs_lists_keys_sorted_never_values(store):
    local_cache.put(OTHER_REF, "secret-two")
    local_cache.put(REF, "secret-one")

    refs = local_cache.refs()

    assert refs == sorted([REF, OTHER_REF])
    assert "secret-one" not in "".join(refs)


def test_saved_file_stays_owner_only(store):
    local_cache.put(REF, "value")

    assert stat.S_IMODE(store.stat().st_mode) == 0o600
