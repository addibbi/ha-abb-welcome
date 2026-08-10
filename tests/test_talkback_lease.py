"""Entry-wide talkback ownership contract."""

from __future__ import annotations

import pytest
from conftest import load_modules

RUNTIME = load_modules("gateway_runtime")["gateway_runtime"]


def test_same_holder_and_owner_acquire_is_idempotent() -> None:
    lease = RUNTIME.TalkbackLease()
    holder = object()

    lease.acquire(holder, "card-session")
    lease.acquire(holder, "card-session")

    assert lease.active
    assert lease.owns(holder, "card-session")
    assert lease.owner_for(holder) == "card-session"


@pytest.mark.parametrize("same_holder", [False, True])
def test_active_lease_rejects_every_takeover(same_holder: bool) -> None:
    lease = RUNTIME.TalkbackLease()
    first_holder = object()
    contender = first_holder if same_holder else object()
    lease.acquire(first_holder, "first-session")

    with pytest.raises(
        RuntimeError, match="already owned by another session"
    ):
        lease.acquire(contender, "second-session")

    assert lease.owns(first_holder, "first-session")
    assert lease.public_owner == "first-session"


def test_stale_holder_or_owner_cannot_release_current_lease() -> None:
    lease = RUNTIME.TalkbackLease()
    holder = object()
    lease.acquire(holder, "current-session")

    assert not lease.release(object(), "current-session")
    assert not lease.release(holder, "stale-session")
    assert lease.active
    assert lease.owns(holder, "current-session")
    assert lease.owner_for(object()) == ""

    assert lease.release(holder, "current-session")
    assert not lease.active
    assert lease.public_owner == ""


def test_legacy_empty_owner_maps_to_one_stable_private_identity() -> None:
    lease = RUNTIME.TalkbackLease()
    holder = object()

    lease.acquire(holder, "")
    lease.acquire(holder, "   ")

    assert lease.active
    assert lease.owns(holder, "")
    assert lease.owns(holder, "\t")
    assert lease.public_owner == ""
    assert lease.owner_for(holder) == ""
    assert lease.release(holder, " ")
    assert not lease.active


def test_stale_generation_cannot_release_reacquired_same_owner() -> None:
    lease = RUNTIME.TalkbackLease()
    holder = object()

    stale_token = lease.acquire(holder, "card-session")
    assert lease.owns_token(holder, "card-session", stale_token)
    assert lease.release(holder, "card-session", token=stale_token)

    current_token = lease.acquire(holder, "card-session")
    assert current_token != stale_token
    assert not lease.owns_token(holder, "card-session", stale_token)
    assert lease.owns_token(holder, "card-session", current_token)
    assert not lease.release(holder, "card-session", token=stale_token)
    assert lease.active
    assert lease.owns(holder, "card-session")

    assert lease.release(holder, "card-session", token=current_token)
    assert not lease.active
