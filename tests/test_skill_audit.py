"""`dop skill-audit`: skill audit rows summed per skill and category since the last check."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.schema import AuditSpec
from dopflow.skill_audit import (
    SkillAuditError,
    evaluate_metrics,
    files_read,
    parse_csv,
    render,
    skill_audit,
)

runner = CliRunner()
HEAD = "date,skill,skill_version,model,category,task,ktokens,minutes,fixed_in\n"
SPEC = AuditSpec(renames={"ms-variants": "ms-spike-look"}, exempt_categories=["review.*", "keep"])


def csv(name: str, rows: list[str]) -> tuple[str, str]:
    return name, HEAD + "\n".join(rows) + "\n"


def test_parse_csv_reads_empty_cost_cells_as_zero_and_keeps_fixed_in() -> None:
    rows = parse_csv(
        HEAD
        + "2026-10-20,ms-rework,v,opus,review.walk,,,95,\n2026-10-20,ms-impl,v,opus,skill.gap,TASK-1,40,10,2026-10-21.abc\n",
        "a.csv",
        AuditSpec(),
    )
    assert (rows[0].ktokens, rows[0].minutes) == (0, 95)
    assert rows[1].fixed_in == "2026-10-21.abc"
    assert rows[1].file == "a.csv"


def test_parse_csv_counts_a_renamed_skill_under_its_new_name() -> None:
    (row,) = parse_csv(HEAD + "2026-10-01,ms-variants,v,opus,skill.gap,T,10,5,\n", "a.csv", SPEC)
    assert row.skill == "ms-spike-look"


def test_parse_csv_without_the_schema_columns_is_an_error() -> None:
    with pytest.raises(SkillAuditError, match="a.csv.*category"):
        parse_csv("date,skill\n2026-10-01,x\n", "a.csv", AuditSpec())


def test_files_read_takes_every_csv_a_check_file_names() -> None:
    read = files_read(["Read: 2026-10-19-ms-impl-m-12.csv, 2026-10-20-ms-rework-m-12.csv\n"])
    assert read == {"2026-10-19-ms-impl-m-12.csv", "2026-10-20-ms-rework-m-12.csv"}


def test_sums_only_rows_since_the_last_check_and_keeps_open_clusters_of_older_rows() -> None:
    files = [
        csv(
            "2026-10-05-ms-impl-m-11.csv",
            [
                "2026-10-05,ms-impl,v,sonnet,build.regression,TASK-1,80,30,",
                "2026-10-06,ms-impl,v,sonnet,skill.gap,TASK-2,40,10,2026-10-10.aa11bb2",
            ],
        ),
        csv(
            "2026-10-19-ms-impl-m-12.csv",
            [
                "2026-10-19,ms-impl,v,sonnet,build.regression,TASK-3,90,40,",
                "2026-10-19,ms-impl,v,sonnet,build.regression,TASK-4,70,30,",
            ],
        ),
        csv("2026-10-20-ms-rework-m-12.csv", ["2026-10-20,ms-rework,v,opus,review.walk,,,95,"]),
    ]
    result = skill_audit(files, ["Read: 2026-10-05-ms-impl-m-11.csv\n"], SPEC)
    assert result["files"]["fresh"] == [
        "2026-10-19-ms-impl-m-12.csv",
        "2026-10-20-ms-rework-m-12.csv",
    ]
    assert (result["rows"], result["ktokens"], result["minutes"]) == (3, 160, 165)
    assert result["sums"][0] == {
        "key": "ms-impl · build.regression",
        "skill": "ms-impl",
        "category": "build.regression",
        "rows": 2,
        "ktokens": 160,
        "minutes": 70,
    }
    # the m-11 regression joins a cluster of three; the fixed skill.gap does not
    assert [c["key"] for c in result["clusters"]] == ["ms-impl · build.regression"]
    assert result["clusters"][0]["rows"] == 1


def test_exempt_categories_never_form_a_cluster() -> None:
    older = csv("2026-10-01-a.csv", ["2026-10-01,ms-rework,v,opus,review.finding,T,0,0,"])
    fresh = csv("2026-10-02-b.csv", ["2026-10-02,ms-rework,v,opus,review.finding,T,0,0,"] * 3)
    assert skill_audit([older, fresh], ["2026-10-01-a.csv"], SPEC)["clusters"] == []
    assert len(skill_audit([older, fresh], ["2026-10-01-a.csv"], AuditSpec())["clusters"]) == 1


def test_render_names_the_files_read_so_the_next_check_skips_them() -> None:
    result = skill_audit(
        [csv("2026-10-19-a.csv", ["2026-10-19,ms-impl,v,sonnet,skill.gap,T,3,60,"])],
        [],
        AuditSpec(),
    )
    text = render(result, title="Audit m-13")
    assert "1 rows, 3k tokens, 1.0 h" in text
    assert "Read: 2026-10-19-a.csv" in text
    assert files_read([text]) == {"2026-10-19-a.csv"}


def test_metrics_call_the_plugin_registered_under_dopflow_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class EP:
        name = "finding-commits"

        def load(self) -> object:
            return lambda repo, arg: 7.0

    monkeypatch.setattr("dopflow.skill_audit.entry_points", lambda group: [EP()])
    assert evaluate_metrics(Path("."), ["finding-commits=origin/x"]) == {"finding-commits": 7.0}
    with pytest.raises(SkillAuditError, match="unknown metric 'nope'"):
        evaluate_metrics(Path("."), ["nope=1"])
    with pytest.raises(SkillAuditError, match="NAME=ARG"):
        evaluate_metrics(Path("."), ["finding-commits"])


def project(tmp_path: Path) -> tuple[Path, Path]:
    audit = tmp_path / "audit"
    (audit / "checks").mkdir(parents=True)
    (audit / "2026-10-19-a.csv").write_text(
        HEAD + "2026-10-19,ms-variants,v,sonnet,skill.gap,T,3,60,\n", encoding="utf-8"
    )
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        yaml.safe_dump(
            {
                "paths": {"audit": str(audit), "audit_checks": str(audit / "checks")},
                "audit": {"renames": {"ms-variants": "ms-spike-look"}},
            }
        ),
        encoding="utf-8",
    )
    return audit, policy


def test_command_prints_json_and_record_writes_the_check_file_once(tmp_path: Path) -> None:
    audit, policy = project(tmp_path)
    args = ["skill-audit", "--policy", str(policy), "--repo", str(tmp_path)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["sums"][0]["skill"] == "ms-spike-look"

    result = runner.invoke(app, [*args, "--record", "m-13"])
    assert result.exit_code == 0, result.output
    (check,) = (audit / "checks").glob("*-m-13.md")
    assert "Read: 2026-10-19-a.csv" in check.read_text(encoding="utf-8")

    # the recorded check marks the file read: the next run sums nothing and a second record is refused
    assert json.loads(runner.invoke(app, [*args, "--json"]).output)["rows"] == 0
    again = runner.invoke(app, [*args, "--record", "m-13"])
    assert again.exit_code == 1
    assert "exists" in again.output


def test_command_without_an_audit_directory_is_an_error(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        yaml.safe_dump({"paths": {"audit": str(tmp_path / "none")}}), encoding="utf-8"
    )
    result = runner.invoke(app, ["skill-audit", "--policy", str(policy), "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "no audit directory" in result.output
