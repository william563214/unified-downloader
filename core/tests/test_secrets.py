"""saved secrets stay readable and changeable when the keychain refuses a value."""

from __future__ import annotations

import json

import pytest

from udl import secrets
from udl.postprocess import zip_passwords as zp


@pytest.fixture
def keychain(monkeypatch):
    """in-memory keychain with the size limit of Windows Credential Manager."""
    keyring = pytest.importorskip("keyring")
    store = {}

    def set_password(_service, name, value):
        if len(value.encode("utf-16-le")) > 2560:
            raise OSError("value too long")
        store[name] = value

    monkeypatch.setattr(keyring, "set_password", set_password)
    monkeypatch.setattr(keyring, "get_password", lambda _service, name: store.get(name))
    monkeypatch.setattr(keyring, "delete_password", lambda _service, name: store.pop(name))
    return store


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(zp.sys, "platform", "win32")


def test_a_value_the_keychain_refuses_replaces_the_old_one(keychain):
    secrets.set_secret("k", "old")
    secrets.set_secret("k", "x" * 2000)
    assert secrets.get_secret("k") == "x" * 2000
    secrets.set_secret("k", "short")
    assert secrets.get_secret("k") == "short"


def test_long_password_list_on_windows(keychain, windows):
    passwords = [f"password number {n}" for n in range(60)]
    for password in passwords:
        zp.add_password(password, label="label")
    entries = zp.load_password_entries()
    assert [e.password for e in entries] == passwords
    assert "password number" not in json.dumps(secrets._read_fallback())

    zp.promote_password(entries[-1].id)
    zp.update_password(entries[0].id, password="changed")
    assert zp.remove_password(entries[1].id)
    left = [password for _id, password in zp.passwords_for_try()]
    assert left == [passwords[-1], "changed", *passwords[2:-1]]
    assert zp.clear_passwords() == 59
    assert zp.load_password_entries() == []
    assert not any("password number" in value for value in keychain.values())


def test_list_saved_by_an_earlier_version_is_read_and_converted(keychain, windows):
    old = [{"id": f"id{n}", "label": f"l{n}", "password": f"pw{n}"} for n in range(3)]
    keychain["zip.passwords"] = json.dumps({"entries": old})
    assert [e.password for e in zp.load_password_entries()] == ["pw0", "pw1", "pw2"]
    zp.add_password("pw3")
    assert [e.password for e in zp.load_password_entries()] == ["pw0", "pw1", "pw2", "pw3"]
    assert [e.label for e in zp.load_password_entries()] == ["l0", "l1", "l2", ""]
    assert "pw0" not in keychain["zip.passwords"]


def test_single_password_of_the_first_version_is_read(keychain, windows):
    keychain["zip.password"] = "first"
    assert [e.password for e in zp.load_password_entries()] == ["first"]
    assert [e.password for e in zp.load_password_entries()] == ["first"]


def test_other_systems_keep_the_list_in_one_entry(keychain, monkeypatch):
    # every keychain entry can cost the user a permission prompt after an update
    monkeypatch.setattr(zp.sys, "platform", "darwin")
    zp.add_password("a")
    zp.add_password("b")
    assert list(keychain) == ["zip.passwords"]
    assert [e.password for e in zp.load_password_entries()] == ["a", "b"]
