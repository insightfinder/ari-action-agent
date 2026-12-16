"""scripts/generate_feature_gates.py: how the website's feature-gate pages become configs/k8s/feature_gates.json."""

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("generate_feature_gates", ROOT / "scripts" / "generate_feature_gates.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen = _script()


def _page(*stages: dict) -> str:
    lines = ["---", "title: Gate", "stages:"]
    for stage in stages:
        first = True
        for key, value in stage.items():
            lines.append(f"  {'-' if first else ' '} {key}: {json.dumps(value)}")
            first = False
    lines.append("---")
    lines.append("Body text.")
    return "\n".join(lines)


def test_versions_are_read_with_or_without_a_patch_and_anything_else_is_refused():
    assert gen.version("1.33") == (1, 33, 0)
    assert gen.version(" 1.34.2 ") == (1, 34, 2)
    assert gen.version(1.3) == (1, 3, 0)
    for bad in ("v1.33", "1", "1.x", ""):
        with pytest.raises(ValueError, match="unreadable version"):
            gen.version(bad)


def test_front_matter_is_the_yaml_between_the_first_two_rules_and_nothing_else_is_accepted():
    assert gen.front_matter("---\ntitle: A\nstages: []\n---\nbody --- more") == {"title": "A", "stages": []}
    assert gen.front_matter("---\n---\nbody") == {}
    with pytest.raises(ValueError, match="no front matter"):
        gen.front_matter("no front matter here")
    with pytest.raises(ValueError, match="no front matter"):
        gen.front_matter("text before\n---\ntitle: A\n---\n")


def test_stage_rows_are_named_ordered_and_a_row_without_a_start_continues_the_one_before():
    doc = {"stages": [
        {"stage": "Beta", "defaultValue": True, "fromVersion": "1.31", "toVersion": "1.32"},
        {"stage": "stable", "defaultValue": True, "toVersion": "1.35"},
        {"stage": "alpha", "defaultValue": False, "fromVersion": "1.28", "toVersion": "1.30"},
    ]}
    rows = gen.rows(doc)
    assert [(r["stage"], r["from"]) for r in rows] == [("alpha", (1, 28, 0)), ("beta", (1, 31, 0)), ("ga", (1, 32, 1))]
    assert rows[1]["default"] is True and rows[2]["to"] == (1, 35, 0)


def test_an_unknown_stage_or_a_first_row_with_no_start_is_an_error():
    with pytest.raises(ValueError, match="unknown stage"):
        gen.rows({"stages": [{"stage": "preview", "fromVersion": "1.30"}]})
    with pytest.raises(ValueError, match="no fromVersion"):
        gen.rows({"stages": [{"stage": "alpha", "defaultValue": False}]})


def test_a_minor_reads_the_last_stage_that_had_started_and_a_gate_after_its_last_version_is_removed():
    ga_then_gone = gen.rows({"stages": [
        {"stage": "beta", "defaultValue": True, "fromVersion": "1.30", "toVersion": "1.32"},
        {"stage": "stable", "defaultValue": True, "fromVersion": "1.33", "toVersion": "1.35"},
    ]})
    assert gen.stage_in(ga_then_gone, (1, 29)) is None  # before the gate exists
    assert gen.stage_in(ga_then_gone, (1, 31)) == ["beta", True]
    assert gen.stage_in(ga_then_gone, (1, 35)) == ["ga", True]
    assert gen.stage_in(ga_then_gone, (1, 36)) == ["removed", True]  # went away as GA: the feature is on for good
    alpha_gone = gen.rows({"stages": [{"stage": "alpha", "defaultValue": False, "fromVersion": "1.30", "toVersion": "1.31"}]})
    assert gen.stage_in(alpha_gone, (1, 32)) == ["removed", False]


def test_a_stage_changed_by_a_patch_release_is_the_minors_final_state():
    rows = gen.rows({"stages": [
        {"stage": "alpha", "defaultValue": False, "fromVersion": "1.31.0"},
        {"stage": "beta", "defaultValue": True, "fromVersion": "1.31.2"},
    ]})
    assert gen.stage_in(rows, (1, 31)) == ["beta", True]


def test_build_records_each_minor_and_drops_a_gate_that_ended_before_the_first_one_and_a_page_it_cannot_read(capsys):
    files = {
        "Alive": _page({"stage": "alpha", "defaultValue": False, "fromVersion": "1.30"}, {"stage": "beta", "defaultValue": True, "fromVersion": "1.32"}),
        "LongGone": _page({"stage": "alpha", "defaultValue": False, "fromVersion": "1.20", "toVersion": "1.25"}),
        "Broken": "not a feature gate page",
        "Odd": _page({"stage": "preview", "fromVersion": "1.30"}),
    }
    table = gen.build(files, (1, 30), (1, 33))
    assert table["minors"] == ["1.30", "1.31", "1.32", "1.33"]
    assert table["gates"] == {"Alive": {"1.30": ["alpha", False], "1.31": ["alpha", False], "1.32": ["beta", True], "1.33": ["beta", True]}}
    err = capsys.readouterr().err
    assert "skipped Broken: no front matter" in err and "skipped Odd: unknown stage" in err


def test_the_newest_minor_is_the_newest_any_gate_starts_in_unless_the_caller_says_so():
    files = {"A": _page({"stage": "alpha", "defaultValue": False, "fromVersion": "1.31"}), "B": _page({"stage": "alpha", "defaultValue": False, "fromVersion": "1.33"})}
    assert gen.build(files, (1, 30), None)["minors"] == ["1.30", "1.31", "1.32", "1.33"]
    assert gen.build(files, (1, 30), (1, 31))["minors"] == ["1.30", "1.31"]


def test_a_local_source_is_read_without_the_network_and_written_in_the_committed_layout(tmp_path, monkeypatch):
    source = tmp_path / "feature-gates"
    source.mkdir()
    (source / "_index.md").write_text("---\ntitle: Index\n---\n")
    (source / "Alpha.md").write_text(_page({"stage": "alpha", "defaultValue": False, "fromVersion": "1.30"}))
    (source / "Beta.md").write_text(_page({"stage": "beta", "defaultValue": True, "fromVersion": "1.31"}))
    monkeypatch.setattr(gen.urllib.request, "urlopen", lambda *a, **k: pytest.fail("a local source must not touch the network"))
    output = tmp_path / "out.json"
    monkeypatch.setattr("sys.argv", ["generate_feature_gates.py", "--source", str(source), "--output", str(output), "--first", "1.30"])
    assert gen.main() == 0
    document = json.loads(output.read_text())
    assert document["source"]["local_checkout"] is True and document["source"]["generator"] == "scripts/generate_feature_gates.py"
    assert document["minors"] == ["1.30", "1.31"]
    assert list(document["gates"]) == ["Alpha", "Beta"]
    assert document["gates"]["Beta"] == {"1.31": ["beta", True]}


def test_an_empty_source_writes_nothing_and_fails(tmp_path, monkeypatch, capsys):
    source = tmp_path / "empty"
    source.mkdir()
    output = tmp_path / "out.json"
    monkeypatch.setattr("sys.argv", ["generate_feature_gates.py", "--source", str(source), "--output", str(output)])
    assert gen.main() == 1
    assert not output.exists() and "no feature gate files found" in capsys.readouterr().err


def test_the_committed_table_has_the_shape_the_runtime_reads():
    table = json.loads((ROOT / "configs" / "k8s" / "feature_gates.json").read_text())
    assert table["minors"][0] == "1.30" and table["source"]["generator"] == "scripts/generate_feature_gates.py"
    for name, by_minor in table["gates"].items():
        assert set(by_minor) <= set(table["minors"]), name
        assert all(stage in ("alpha", "beta", "ga", "deprecated", "removed") and isinstance(default, bool) for stage, default in by_minor.values()), name
