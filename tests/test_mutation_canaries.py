"""Unit and shape tests for scripts/mutation_canaries.py.

These pin the pure parts of the runner (applying a mutation, reading a pytest
JUnit report, judging it), its copy-then-mutate flow against a fake pytest,
and the shape of the CANARIES list against the real source tree. One test
runs a real canary end to end, so the JUnit parsing is checked against what
pytest actually writes. The full canary run is its own CI step
(``python scripts/mutation_canaries.py``).
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("mutation_canaries", ROOT / "scripts" / "mutation_canaries.py")
mc = importlib.util.module_from_spec(_SPEC)
sys.modules["mutation_canaries"] = mc
_SPEC.loader.exec_module(mc)


CANARY = {
    "id": "demo",
    "file": "meta_ads_mcp/core/demo.py",
    "find": '    status = "PAUSED"',
    "replace": '    status = "ACTIVE"',
    "test": "tests/test_demo.py",
    "kills": "test_creates_paused[None-create_demo]",
}

NAMED = "tests/test_demo.py::TestDemo::test_creates_paused[None-create_demo]"
OTHER = "tests/test_demo.py::TestDemo::test_something_else"


def results(*pairs):
    return [{"name": n, "status": s} for n, s in pairs]


class TestApplyMutation:
    def test_replaces_the_one_occurrence(self) -> None:
        src = 'a\n    status = "PAUSED"\nb\n'
        assert mc.apply_mutation(src, CANARY) == 'a\n    status = "ACTIVE"\nb\n'

    def test_refuses_when_find_is_gone_so_a_refactor_cannot_retire_the_canary(self) -> None:
        with pytest.raises(ValueError, match=r"demo.*not found.*meta_ads_mcp/core/demo\.py"):
            mc.apply_mutation('    status = "ACTIVE"\n', CANARY)

    def test_refuses_when_find_matches_more_than_once(self) -> None:
        with pytest.raises(ValueError, match=r"demo.*2 times"):
            mc.apply_mutation('    status = "PAUSED"\n    status = "PAUSED"\n', CANARY)

    def test_replacement_is_literal_not_a_regex_template(self) -> None:
        canary = {**CANARY, "replace": r"    status = \1"}
        assert mc.apply_mutation('    status = "PAUSED"', canary) == r"    status = \1"


JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="1" skipped="1" tests="4">
<testcase classname="tests.test_demo.TestDemo" name="test_creates_paused[None-create_demo]" time="0.01">
  <failure message="AssertionError">assert 'ACTIVE' == 'PAUSED'</failure>
</testcase>
<testcase classname="tests.test_demo.TestDemo" name="test_something_else" time="0.01" />
<testcase classname="tests.test_demo" name="test_module_level" time="0.01"><skipped message="x" /></testcase>
<testcase classname="tests.test_demo" name="test_setup_broke" time="0.01"><error message="fixture" /></testcase>
</testsuite></testsuites>
"""

COLLECTION_ERROR = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="0" skipped="0" tests="1">
<testcase classname="" name="tests.test_demo" time="0.000">
  <error message="collection failure">SyntaxError: invalid syntax</error>
</testcase>
</testsuite></testsuites>
"""


class TestParseJunit:
    def test_reads_each_testcase_as_a_node_id_and_status(self) -> None:
        parsed = [{"name": r["name"], "status": r["status"]} for r in mc.parse_junit(JUNIT)]
        assert parsed == results(
            ("tests/test_demo.py::TestDemo::test_creates_paused[None-create_demo]", "failed"),
            ("tests/test_demo.py::TestDemo::test_something_else", "passed"),
            ("tests/test_demo.py::test_module_level", "skipped"),
            ("tests/test_demo.py::test_setup_broke", "error"),
        )

    def test_a_collection_failure_is_an_error_with_a_message(self) -> None:
        [r] = mc.parse_junit(COLLECTION_ERROR)
        assert r["status"] == "error"
        assert "collection failure" in r["message"]


class TestJudge:
    def test_killed_when_the_named_test_failed_under_the_mutant(self) -> None:
        r = results((NAMED, "failed"), (OTHER, "passed"))
        assert mc.judge(CANARY, r, "mutant") == {"ok": True, "verdict": "killed"}

    def test_survived_when_the_named_test_stayed_green(self) -> None:
        r = results((NAMED, "passed"))
        assert mc.judge(CANARY, r, "mutant")["verdict"] == "survived"
        assert mc.judge(CANARY, r, "mutant")["ok"] is False

    def test_survived_even_when_an_unrelated_test_failed(self) -> None:
        r = results((NAMED, "passed"), (OTHER, "failed"))
        assert mc.judge(CANARY, r, "mutant")["verdict"] == "survived"

    def test_a_setup_error_on_the_named_test_is_broken_not_killed(self) -> None:
        r = results((NAMED, "error"))
        assert mc.judge(CANARY, r, "mutant") == {
            "ok": False,
            "verdict": "broken",
            "detail": f"{NAMED} errored instead of failing",
        }

    def test_a_skipped_named_test_is_not_killed(self) -> None:
        r = results((NAMED, "skipped"))
        assert mc.judge(CANARY, r, "mutant")["ok"] is False

    def test_broken_when_the_file_failed_to_collect(self) -> None:
        r = mc.parse_junit(COLLECTION_ERROR)
        verdict = mc.judge(CANARY, r, "mutant")
        assert verdict["verdict"] == "broken"
        assert verdict["ok"] is False

    def test_missing_when_no_test_carries_the_name(self) -> None:
        r = results(("tests/test_demo.py::test_renamed", "failed"))
        assert mc.judge(CANARY, r, "mutant")["verdict"] == "missing"

    def test_missing_when_the_report_is_empty(self) -> None:
        assert mc.judge(CANARY, [], "baseline")["verdict"] == "missing"

    def test_the_name_must_end_the_node_id_so_a_longer_parametrization_does_not_match(self) -> None:
        r = results((NAMED.replace("create_demo]", "create_demo_two]"), "failed"))
        assert mc.judge(CANARY, r, "mutant")["verdict"] == "missing"

    def test_baseline_passes_only_when_every_named_test_passed(self) -> None:
        assert mc.judge(CANARY, results((NAMED, "passed")), "baseline") == {"ok": True, "verdict": "baseline-green"}
        assert mc.judge(CANARY, results((NAMED, "failed")), "baseline")["verdict"] == "baseline-red"
        assert mc.judge(CANARY, results((NAMED, "skipped")), "baseline")["verdict"] == "baseline-red"


class TestRunCanaryWithFakePytest:
    def _fake_root(self, tmp_path: Path) -> Path:
        root = tmp_path / "root"
        (root / "meta_ads_mcp" / "core").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "meta_ads_mcp" / "core" / "demo.py").write_text('x\n    status = "PAUSED"\ny\n')
        (root / "pyproject.toml").write_text("")
        return root

    def test_stops_at_a_red_baseline_and_never_runs_the_mutant(self, tmp_path) -> None:
        root = self._fake_root(tmp_path)
        seen = []

        def run(copy_dir, test_file):
            seen.append((Path(copy_dir) / CANARY["file"]).read_text())
            return results((NAMED, "failed"))

        r = mc.run_canary(CANARY, root=root, run=run)
        assert r["verdict"] == "baseline-red"
        assert r["id"] == "demo"
        assert seen == ['x\n    status = "PAUSED"\ny\n']

    def test_runs_the_mutant_on_a_copy_and_leaves_the_source_untouched(self, tmp_path) -> None:
        root = self._fake_root(tmp_path)
        seen = []

        def run(copy_dir, test_file):
            src = (Path(copy_dir) / CANARY["file"]).read_text()
            seen.append((src, test_file, Path(copy_dir) != root))
            return results((NAMED, "failed" if "ACTIVE" in src else "passed"))

        r = mc.run_canary(CANARY, root=root, run=run)
        assert r == {"id": "demo", "ok": True, "verdict": "killed"}
        assert seen == [
            ('x\n    status = "PAUSED"\ny\n', "tests/test_demo.py", True),
            ('x\n    status = "ACTIVE"\ny\n', "tests/test_demo.py", True),
        ]
        assert (root / CANARY["file"]).read_text() == 'x\n    status = "PAUSED"\ny\n'

    def test_a_vanished_mutation_site_is_an_error_before_any_run(self, tmp_path) -> None:
        root = self._fake_root(tmp_path)
        (root / CANARY["file"]).write_text("refactored\n")
        calls = []
        r = mc.run_canary(CANARY, root=root, run=lambda *a: calls.append(a) or [])
        assert r["verdict"] == "error"
        assert "not found" in r["detail"]
        assert calls == []


class TestChildEnvironment:
    def test_carries_path_and_a_throwaway_home_and_nothing_else(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setenv("META_ADS_MCP_WRITE", "true")
        monkeypatch.setenv("META_ACCESS_TOKEN", "FAKE_not_a_token")
        env = mc.child_env(tmp_path)
        assert set(env) <= {"PATH", "HOME", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "SYSTEMROOT"}
        assert env["HOME"].startswith(str(tmp_path))
        assert env["PYTHONPATH"] == str(tmp_path)


class TestCanariesShape:
    def test_every_entry_has_the_six_fields(self) -> None:
        assert len(mc.CANARIES) >= 10
        for c in mc.CANARIES:
            for k in ("id", "file", "find", "replace", "test", "kills"):
                assert isinstance(c[k], str), (c.get("id"), k)
                if k != "replace":
                    assert c[k], (c.get("id"), k)
            assert c["replace"] != c["find"], c["id"]

    def test_ids_are_unique(self) -> None:
        ids = [c["id"] for c in mc.CANARIES]
        assert len(set(ids)) == len(ids)

    def test_covers_both_install_sites_and_each_create_paths_two_paused_guards(self) -> None:
        ids = {c["id"] for c in mc.CANARIES}
        assert {"write-gate-install-stdio", "write-gate-install-http"} <= ids
        for tool in ("campaign", "adset", "ad"):
            assert f"paused-refusal-create-{tool}" in ids
            assert f"paused-forced-create-{tool}" in ids

    @pytest.mark.parametrize("canary", mc.CANARIES, ids=lambda c: c["id"])
    def test_find_occurs_exactly_once_in_its_file_today(self, canary) -> None:
        src = (ROOT / canary["file"]).read_text()
        mc.apply_mutation(src, canary)

    @pytest.mark.parametrize("canary", mc.CANARIES, ids=lambda c: c["id"])
    def test_its_test_file_defines_the_test_it_kills(self, canary) -> None:
        test_path = ROOT / canary["test"]
        assert test_path.exists(), canary["test"]
        func = canary["kills"].split("[")[0].split("::")[-1]
        assert re.search(rf"^\s*def {re.escape(func)}\(", test_path.read_text(), re.M), func


class TestControls:
    def test_are_a_survivor_and_a_broken_mutant_of_a_real_canary_site(self) -> None:
        assert sorted(c["expect"] for c in mc.CONTROLS) == ["broken", "survived"]
        for c in mc.CONTROLS:
            mc.apply_mutation((ROOT / c["file"]).read_text(), c)
            assert any(k["file"] == c["file"] and k["find"] == c["find"] for k in mc.CANARIES), c["id"]

    def test_a_control_passes_only_with_its_expected_verdict(self) -> None:
        survivor = next(c for c in mc.CONTROLS if c["expect"] == "survived")
        assert mc.check_control(survivor, {"ok": False, "verdict": "survived"}) is True
        assert mc.check_control(survivor, {"ok": True, "verdict": "killed"}) is False


class TestRealRun:
    def test_one_canary_end_to_end_is_killed(self) -> None:
        # Real child pytest on a throwaway copy: checks parse_junit against
        # the report pytest actually writes, and that the copy (not the
        # installed tree) is what the child imports.
        canary = next(c for c in mc.CANARIES if c["id"] == "paused-forced-create-campaign")
        assert mc.run_canary(canary) == {"id": canary["id"], "ok": True, "verdict": "killed"}


class TestCiWiring:
    def test_the_test_job_runs_the_canaries_as_their_own_step_after_pytest(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "test.yml").read_text()
        tests_at = wf.find("run: python -m pytest -q")
        canaries_at = wf.find("run: python scripts/mutation_canaries.py")
        assert tests_at > -1
        assert canaries_at > tests_at
