"""Application test selection and its Git input boundary."""

from __future__ import annotations

import importlib.util
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

_AFF = Path(__file__).resolve().parent.parent / "tools" / "affected.py"
_PYPROJECT = _AFF.parent.parent / "pyproject.toml"


def _mod():
    spec = importlib.util.spec_from_file_location("_affected", _AFF)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _poe_marker_expression(task: str) -> str:
    tasks = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["tool"]["poe"]["tasks"]
    command = tasks[task]
    argv = shlex.split(command["shell"] if isinstance(command, dict) else command)
    return argv[argv.index("-m") + 1]


@pytest.mark.parametrize("task", ["test", "test-ft", "cov"])
def test_ordinary_test_tasks_exclude_live(task: str) -> None:
    assert "live" in _poe_marker_expression(task).replace("(", " ").replace(")", " ").split()


def test_affected_tier_matches_default_test_universe() -> None:
    assert _poe_marker_expression("test") == _mod().TIER


def test_closure_is_reverse_transitive_not_one_hop() -> None:
    a = _mod()
    graph = {
        "src/saitenka/app/dict_meta.py": [
            "src/saitenka/app/scoring.py",
            "tests/test_fsrs.py",
            "tests/conftest.py",
            "tool_tests/test_meta.py",
        ],
        "src/saitenka/app/scoring.py": ["tests/test_coloring.py"],
    }
    # changing fsrs must reach test_coloring THROUGH scoring — the one-hop set would miss it
    assert a.closure_tests({"src/saitenka/app/dict_meta.py"}, graph) == {
        "tests/test_fsrs.py",
        "tests/test_coloring.py",
    }


def test_classify_routes_blindspots_to_full_source_to_graph_docs_ignored() -> None:
    a = _mod()
    full, overlay_py, changed_tests = a.classify(
        [
            "src/saitenka/app/_nonexistent_mod.py",  # source seed (missing file → not dynamic)
            "tests/test_affected.py",  # changed test → itself
            "tests/test_nonexistent.py",  # deleted test → nothing left to run
            "tests/conftest.py",  # fixture injection → full
            "tests/golden/plain.png",  # data golden → full
            "deinflect/src/x.py",  # code dep overlay imports → full
            "README.md",  # docs → ignored (neither full nor a seed)
        ]
    )
    assert any("conftest" in f for f in full)
    assert any("golden" in f for f in full)
    assert any(f.startswith("deinflect/") for f in full)
    assert "src/saitenka/app/_nonexistent_mod.py" in overlay_py
    assert changed_tests == {"tests/test_affected.py"}
    assert all("README" not in f for f in (*full, *overlay_py))


@pytest.mark.parametrize(
    "path",
    [
        "saitenka-dict/src/saitenka_dict/translator.py",
        "ankiconnect-client/src/ankiconnect_client/client.py",
    ],
)
def test_extracted_source_changes_require_the_full_overlay_suite(path: str) -> None:
    full, _, _ = _mod().classify([path])
    assert full == [path]


@pytest.mark.parametrize(
    "data",
    [
        "tests/fixtures/cli_reference.json",
        "tests/fixtures/ass_collapse/cases.json",
        "tests/data/mpv-layout-v3.json",
    ],
)
@pytest.mark.parametrize("other", [[], ["tests/test_affected.py"]])
def test_test_data_cannot_be_hidden_by_an_unrelated_edit(monkeypatch, data, other):
    selector = _mod()
    monkeypatch.setattr(selector, "changed_files", lambda _: [data, *other])
    monkeypatch.setattr(selector, "dependents_graph", dict)
    selected, reason = selector.select("HEAD")
    assert selected is None and data in reason


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_changed_files_preserve_removed_source_and_untracked_unicode(tmp_path, monkeypatch):
    selector = _mod()
    monkeypatch.setattr(selector, "ROOT", tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    old = "package/src/reader.py"
    new = "package/src/読む.py"
    (tmp_path / old).parent.mkdir(parents=True)
    (tmp_path / old).write_text("value = 1", encoding="utf-8")
    subprocess.run(["git", "add", old], cwd=tmp_path, check=True)
    base = subprocess.check_output(["git", "write-tree"], cwd=tmp_path, text=True).strip()
    subprocess.run(["git", "mv", old, "example.py"], cwd=tmp_path, check=True)
    (tmp_path / new).touch()

    assert selector.changed_files(base) == ["example.py", old, new]


@pytest.mark.integration
@pytest.mark.timeout(5)
def test_invalid_diff_base_cannot_report_a_clean_tree() -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _mod().changed_files("HEAD^{")


def test_tooling_is_outside_application_selection() -> None:
    a = _mod()
    full, overlay_py, changed_tests = a.classify(
        [
            "tools/mutate/run.py",
            "tool_tests/test_mutate.py",
            "vibe/session_codemod.py",
            "vibe/src/experiment.py",
            "saitenka-dict/README.md",
        ]
    )
    assert (full, overlay_py, changed_tests) == ([], set(), set())


def test_unrepresented_source_cannot_be_hidden_by_an_unrelated_test(monkeypatch):
    selector = _mod()
    source = "src/saitenka/app/removed.py"
    monkeypatch.setattr(selector, "changed_files", lambda _: [source, "tests/test_affected.py"])
    monkeypatch.setattr(selector, "dependents_graph", dict)
    selected, reason = selector.select("HEAD")
    assert selected is None and source in reason
