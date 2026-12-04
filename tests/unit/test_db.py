from sqlalchemy.ext.asyncio import AsyncEngine

from retailagent.infrastructure.db import create_engine

URL = "postgresql+psycopg://user:s3cret-pw@127.0.0.1:1/nodb"


def test_engine_has_bounded_pool_and_hides_password() -> None:
    engine: AsyncEngine = create_engine(URL)
    pool = engine.sync_engine.pool
    assert pool.size() == 5  # type: ignore[attr-defined]
    assert pool._max_overflow == 5  # type: ignore[attr-defined]
    assert pool._timeout == 2  # type: ignore[attr-defined]
    assert pool._pre_ping is True
    assert "s3cret" not in repr(engine)
    assert engine.dialect.driver == "psycopg"
