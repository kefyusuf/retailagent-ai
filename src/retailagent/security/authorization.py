"""Deterministic, server-side, default-deny authorization.

A caller may act only where both hold:

* the verified token delegates the permission (``scope``), and
* the trusted server-side policy grants it to ``(issuer, subject)`` together
  with the exact store IDs involved.

Token claims such as ``roles`` or store lists, request headers, query or body
fields and model/tool arguments are never authority.
"""

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from retailagent.security.identity import Identity


class Permission(StrEnum):
    """Permission vocabulary. Read-only until approvals exist (M7).

    ``inventory:simulate`` allows a side-effect-free transfer calculation
    (D1); it grants no write.
    """

    INVENTORY_READ = "inventory:read"
    SALES_READ = "sales:read"
    INVENTORY_SIMULATE = "inventory:simulate"
    POLICY_READ = "policy:read"


@dataclass(frozen=True, slots=True)
class Grant:
    """What the trusted policy allows one principal: permissions and stores."""

    permissions: frozenset[Permission]
    store_ids: frozenset[str]


class AuthorizationPolicy(Protocol):
    """Trusted source of grants, keyed by issuer and subject."""

    def grant_for(self, issuer: str, subject: str) -> Grant | None: ...


class DenyAllPolicy:
    """Runtime default: no principal has any grant."""

    def grant_for(self, issuer: str, subject: str) -> Grant | None:
        return None


def effective_permissions(
    identity: Identity, grant: Grant | None
) -> frozenset[Permission]:
    """Intersection of token-delegated scopes and server-granted permissions."""
    if grant is None:
        return frozenset()
    return frozenset(p for p in grant.permissions if p.value in identity.scopes)


def is_authorized(
    identity: Identity,
    grant: Grant | None,
    permission: Permission,
    store_ids: Collection[str],
) -> bool:
    """True only if the permission is effective and every store is granted.

    An empty store list is denied. Store IDs match exactly (no prefix,
    case-folding or wildcard).
    """
    if grant is None or permission not in effective_permissions(identity, grant):
        return False
    if not store_ids:
        return False
    return all(store_id in grant.store_ids for store_id in store_ids)
