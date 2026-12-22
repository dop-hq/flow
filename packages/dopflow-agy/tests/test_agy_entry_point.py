"""The agy distribution registers its adapter in the `dopflow.harnesses` group."""

from importlib.metadata import entry_points

from dopflow.harnesses import build_harness
from dopflow_agy.harness import AgyHarness


def test_the_distribution_registers_the_agy_harness() -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.harnesses") if ep.name == "agy"]
    assert ep.dist is not None and ep.dist.name == "dopflow-agy"
    assert ep.load() is AgyHarness
    assert isinstance(build_harness("agy"), AgyHarness)
