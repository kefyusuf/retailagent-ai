import pytest

from retailagent.security.authorization import (
    DenyAllPolicy,
    Grant,
    Permission,
    effective_permissions,
    is_authorized,
)
from retailagent.security.identity import Identity

ISS = "https://issuer.test.invalid/"


def _identity(scopes: set[str], subject: str = "user-123") -> Identity:
    return Identity(
        issuer=ISS, subject=subject, client_id="c", scopes=frozenset(scopes)
    )


GRANT = Grant(
    permissions=frozenset({Permission.INVENTORY_READ}),
    store_ids=frozenset({"store-1", "store-2"}),
)


def test_permission_requires_both_token_scope_and_server_grant() -> None:
    assert effective_permissions(_identity({"inventory:read"}), GRANT) == {
        Permission.INVENTORY_READ
    }
    assert effective_permissions(_identity(set()), GRANT) == frozenset()
    empty_grant = Grant(permissions=frozenset(), store_ids=frozenset({"store-1"}))
    assert effective_permissions(_identity({"inventory:read"}), empty_grant) == (
        frozenset()
    )


def test_unknown_token_scopes_grant_nothing() -> None:
    identity = _identity({"inventory:write", "admin", "*", "inventory:*"})
    assert effective_permissions(identity, GRANT) == frozenset()


def test_authorized_for_granted_stores() -> None:
    identity = _identity({"inventory:read"})
    read = Permission.INVENTORY_READ
    assert is_authorized(identity, GRANT, read, ["store-1"])
    assert is_authorized(identity, GRANT, read, ["store-1", "store-2"])


@pytest.mark.parametrize(
    "store_ids",
    [
        [],
        ["store-3"],
        ["store-1", "store-3"],
        ["store-10"],
        ["store"],
        ["STORE-1"],
        ["store-1 "],
        ["*"],
    ],
    ids=repr,
)
def test_store_scope_is_exact_and_all_items_must_be_granted(
    store_ids: list[str],
) -> None:
    identity = _identity({"inventory:read"})
    assert not is_authorized(identity, GRANT, Permission.INVENTORY_READ, store_ids)


def test_missing_principal_or_scope_is_denied() -> None:
    read = Permission.INVENTORY_READ
    assert not is_authorized(_identity({"inventory:read"}), None, read, ["store-1"])
    assert not is_authorized(_identity(set()), GRANT, read, ["store-1"])


def test_deny_all_policy_has_no_principals() -> None:
    assert DenyAllPolicy().grant_for(ISS, "user-123") is None
    assert DenyAllPolicy().grant_for(ISS, "") is None


def test_grant_is_immutable() -> None:
    with pytest.raises(AttributeError):
        GRANT.store_ids = frozenset({"*"})  # type: ignore[misc]


def test_permissions_are_read_only() -> None:
    # M3-02 adds sales:read and inventory:simulate (side-effect-free D1); still
    # no write, approval or execution permission.
    assert {p.value for p in Permission} == {
        "inventory:read",
        "sales:read",
        "inventory:simulate",
        "policy:read",
    }
