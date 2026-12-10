from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_policy_migration_extends_existing_single_head() -> None:
    root = Path(__file__).resolve().parents[2]
    config = Config()
    config.set_main_option("script_location", str(root / "migrations"))
    revisions = ScriptDirectory.from_config(config)
    assert revisions.get_heads() == ["0003_policy_documents"]
    assert (
        revisions.get_revision("0003_policy_documents").down_revision
        == "0002_erp_simulator"
    )
