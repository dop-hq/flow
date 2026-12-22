from pathlib import Path


def test_runner_adapter_and_subprocess_helper_names() -> None:
    from dopflow import protocols
    from dopflow.harnesses import base as harness_base

    assert hasattr(protocols, "RunnerAdapter")
    assert not hasattr(protocols, "HarnessAdapter")

    assert hasattr(harness_base, "ProcessSpawner")
    assert hasattr(harness_base, "default_process_spawner")
    assert not hasattr(harness_base, "ProcessRunner")
    assert not hasattr(harness_base, "default_process_runner")

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "HarnessAdapter" not in readme
