"""TEMPORARY: proves CI failure propagation (M1-05). Reverted in the next commit."""


def test_intentional_ci_failure_probe() -> None:
    assert False, "intentional M1-05 failure-propagation probe"
