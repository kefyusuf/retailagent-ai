from importlib.metadata import version

import retailagent


def test_version_matches_installed_distribution_metadata() -> None:
    assert retailagent.__version__ == version("retailagent-ai") == "0.1.0"
