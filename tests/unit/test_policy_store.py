import asyncio
from datetime import date
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from retailagent.security.authorization import Grant, Permission
from retailagent.security.identity import Identity


@pytest.mark.parametrize("missing", ["scope", "permission", "grant", "location"])
def test_policy_read_denies_before_database_access(missing: str) -> None:
    from retailagent.infrastructure.db.policy_store import (
        PolicyAccessDenied,
        PolicyStore,
    )

    engine = Mock(spec=AsyncEngine)
    identity = Identity(
        issuer="https://issuer.test.invalid/",
        subject="reader",
        client_id="test",
        scopes=frozenset() if missing == "scope" else frozenset({"policy:read"}),
    )
    grant = Grant(
        permissions=frozenset()
        if missing == "permission"
        else frozenset({Permission("policy:read")}),
        store_ids=frozenset({"region-b"})
        if missing == "location"
        else frozenset({"region-a"}),
    )
    with pytest.raises(PolicyAccessDenied):
        asyncio.run(
            PolicyStore(engine).current_policy_chunks(
                identity,
                None if missing == "grant" else grant,
                "region-a",
                date(2026, 1, 1),
                "en",
            )
        )
    assert engine.mock_calls == []
