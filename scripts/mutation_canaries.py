#!/usr/bin/env python3
"""Per-call-site mutation canaries for the write guards.

The 2026-11-14 test-suite review found guards whose removal left every test
green. Call-site tests now pin each guard here: the write gate's install in
``main()`` (stdio and streamable-http), its refusal in ``call_tool`` and its
filter in ``list_tools``, and for each create tool that takes a status
(``create_campaign``, ``create_adset``, ``create_ad``) both the refusal of a
non-PAUSED status and the forced ``status = "PAUSED"``. This server has no
audit-label or confirm guard to pin.

A canary proves a pin still holds: it applies that exact mutation to a
throwaway copy of the source, runs the named call-site test file, and passes
only if the named test goes red. It fails when:

* the mutation text no longer matches exactly once (the guard moved or was
  refactored; update the canary along with it),
* the named test is missing, or not green on the unmutated copy,
* the mutant broke the file instead of the behaviour (collection or setup
  error, no named test failed),
* the named test stays green under the mutant (the guard is unpinned).

Two controls run with them and must get their verdicts (a comment-only mutant
survives, a syntax-breaking one reads as broken), so a runner that called every
mutant killed, or a child that imported the installed tree instead of the
copy, cannot pass.

CI runs it on every run as its own step after ``python -m pytest -q``.

Containment: each mutant runs a call-site test file whose fixtures
(``tests/_fake_graph.py``) replace the Graph API transport with a recording
fake, block real sockets and supply a fake token; ``tests/conftest.py`` strips
every Meta env var. The child also gets a scrubbed environment (PATH, a
throwaway HOME, PYTHONPATH pointing at the copy, nothing else).

Usage: python scripts/mutation_canaries.py [canary-id ...]
(naming canaries skips the controls)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List

ROOT = Path(__file__).resolve().parent.parent

GATE_TEST = "tests/test_write_gate_call_site.py"
PAUSED_TEST = "tests/test_write_tool_requests.py"


def _paused_canaries(tool: str, module: str, update_tool: str) -> List[Dict[str, str]]:
    check = f'    status_error = paused_only_create_error("create_{tool}", status, "{update_tool}")\n'
    return [
        {
            "id": f"paused-refusal-create-{tool}",
            "file": f"meta_ads_mcp/core/{module}",
            "find": check + "    if status_error:",
            "replace": check + "    if False:",
            "test": PAUSED_TEST,
            "kills": f"test_non_paused_status_is_refused_before_any_request[ACTIVE-create_{tool}]",
        },
        {
            "id": f"paused-forced-create-{tool}",
            "file": f"meta_ads_mcp/core/{module}",
            "find": '        return json.dumps({"error": status_error}, indent=2)\n    status = "PAUSED"',
            "replace": '        return json.dumps({"error": status_error}, indent=2)\n    status = "ACTIVE"',
            "test": PAUSED_TEST,
            "kills": f"test_creates_paused[None-create_{tool}]",
        },
    ]


# Each canary: the guard's source line(s) (``find``, matched exactly once),
# the mutant (``replace``), the call-site test file that pins it (``test``),
# and the test's name, ending its node id (``kills``), which must go red.
CANARIES: List[Dict[str, str]] = [
    {
        "id": "write-gate-install-http",
        "file": "meta_ads_mcp/core/server.py",
        "find": "        # decorators). See write_gate.install_write_gate for details.\n"
        "        install_write_gate(mcp_server, logger)\n",
        "replace": "        # decorators). See write_gate.install_write_gate for details.\n",
        "test": GATE_TEST,
        "kills": "test_main_refuses_every_write_tool_before_any_graph_request[streamable-http]",
    },
    {
        "id": "write-gate-install-stdio",
        "file": "meta_ads_mcp/core/server.py",
        "find": "        # been registered via @mcp_server.tool() decorators on module import.\n"
        "        install_write_gate(mcp_server, logger)\n",
        "replace": "        # been registered via @mcp_server.tool() decorators on module import.\n",
        "test": GATE_TEST,
        "kills": "test_main_refuses_every_write_tool_before_any_graph_request[stdio]",
    },
    {
        "id": "write-gate-call-tool-refusal",
        "file": "meta_ads_mcp/core/write_gate.py",
        "find": "        assert_write_allowed(name)\n        return await original_call_tool(name, arguments)",
        "replace": "        return await original_call_tool(name, arguments)",
        "test": GATE_TEST,
        "kills": "test_main_refuses_every_write_tool_before_any_graph_request[stdio]",
    },
    {
        "id": "write-gate-list-tools-filter",
        "file": "meta_ads_mcp/core/write_gate.py",
        "find": "        return filter_tools(tools)",
        "replace": "        return list(tools)",
        "test": GATE_TEST,
        "kills": "test_main_hides_every_write_tool_from_list_tools[stdio]",
    },
    *_paused_canaries("campaign", "campaigns.py", "update_campaign"),
    *_paused_canaries("adset", "adsets.py", "update_adset"),
    *_paused_canaries("ad", "ads.py", "update_ad"),
]

_FORCED = next(c for c in CANARIES if c["id"] == "paused-forced-create-campaign")

# Controls on one canary's site: a comment-only mutant the test cannot see
# (must survive) and a syntax-breaking one (must read as broken, not killed).
CONTROLS: List[Dict[str, str]] = [
    {**_FORCED, "id": "control-survivor", "replace": _FORCED["find"] + "  # control", "expect": "survived"},
    {**_FORCED, "id": "control-broken", "replace": _FORCED["find"] + " = (((", "expect": "broken"},
]


def check_control(control: Dict[str, str], result: Dict[str, Any]) -> bool:
    """A control passes only when it got exactly its expected verdict."""
    return result.get("verdict") == control["expect"]


def apply_mutation(source: str, canary: Dict[str, str]) -> str:
    """Apply ``canary`` to ``source``; raise unless ``find`` occurs exactly once."""
    count = source.count(canary["find"])
    if count == 0:
        raise ValueError(
            f"canary {canary['id']}: mutation text not found in {canary['file']}; "
            "the guard moved or changed, so update the canary with it"
        )
    if count > 1:
        raise ValueError(
            f"canary {canary['id']}: mutation text matches {count} times in {canary['file']}; widen it to one site"
        )
    return source.replace(canary["find"], canary["replace"], 1)


def parse_junit(xml_text: str) -> List[Dict[str, str]]:
    """Read a pytest JUnit report as ``[{name: node id, status, message?}]``.

    A collection failure comes back as one entry with status ``error`` whose
    name is the module, not a test.
    """
    out = []
    for case in ET.fromstring(xml_text).iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        parts = classname.split(".") if classname else []
        module = [p for p in parts if not p[:1].isupper()]
        classes = [p for p in parts if p[:1].isupper()]
        node = "/".join(module) + ".py::" + "::".join(classes + [name]) if module else name
        if case.find("failure") is not None:
            status = "failed"
        elif case.find("error") is not None:
            status = "error"
        elif case.find("skipped") is not None:
            status = "skipped"
        else:
            status = "passed"
        entry = {"name": node, "status": status}
        problem = case.find("error") if case.find("error") is not None else case.find("failure")
        if problem is not None:
            entry["message"] = problem.get("message") or ""
        out.append(entry)
    return out


def judge(canary: Dict[str, str], results: List[Dict[str, str]], phase: str) -> Dict[str, Any]:
    """Judge one run. ``phase`` "baseline" passes when every named test passed;
    "mutant" passes when a named test failed (an error is broken, not killed)."""
    named = [r for r in results if r["name"].endswith("::" + canary["kills"])]
    if not named:
        errors = [r for r in results if r["status"] == "error"]
        if errors:
            return {
                "ok": False,
                "verdict": "broken",
                "detail": f"{errors[0]['name']} errored: {errors[0].get('message', '')}",
            }
        return {"ok": False, "verdict": "missing", "detail": f"no test in {canary['test']} named {canary['kills']}"}
    if phase == "baseline":
        not_passed = [r for r in named if r["status"] != "passed"]
        if not_passed:
            return {"ok": False, "verdict": "baseline-red", "detail": f"{not_passed[0]['name']} not green unmutated"}
        return {"ok": True, "verdict": "baseline-green"}
    if any(r["status"] == "failed" for r in named):
        return {"ok": True, "verdict": "killed"}
    errored = [r for r in named if r["status"] == "error"]
    if errored:
        return {"ok": False, "verdict": "broken", "detail": f"{errored[0]['name']} errored instead of failing"}
    return {
        "ok": False,
        "verdict": "survived",
        "detail": f"{canary['kills']} stayed green with the guard mutated: it no longer pins the guard",
    }


def child_env(copy_dir: Path) -> Dict[str, str]:
    """PATH, a throwaway HOME and the copy on PYTHONPATH; nothing from the caller."""
    home = Path(copy_dir) / ".home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": str(copy_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def make_copy(root: Path) -> Path:
    """A throwaway copy of what the call-site tests import."""
    copy_dir = Path(tempfile.mkdtemp(prefix="meta-canary-"))
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for entry in ("meta_ads_mcp", "tests"):
        shutil.copytree(Path(root) / entry, copy_dir / entry, ignore=ignore)
    shutil.copy2(Path(root) / "pyproject.toml", copy_dir / "pyproject.toml")
    return copy_dir


def run_pytest(copy_dir: Path, test_file: str) -> List[Dict[str, str]]:
    report = Path(copy_dir) / f".report-{time.monotonic_ns()}.xml"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_file, "-q", "-p", "no:cacheprovider", f"--junitxml={report}"],
        cwd=copy_dir,
        env=child_env(copy_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=600,
    )
    if not report.exists():
        raise RuntimeError(f"pytest wrote no report for {test_file} (exit {proc.returncode}): {proc.stdout[-2000:]}")
    return parse_junit(report.read_text())


def run_canary(
    canary: Dict[str, str],
    root: Path = ROOT,
    run: Callable[[Path, str], List[Dict[str, str]]] = run_pytest,
) -> Dict[str, Any]:
    """Run one canary end to end in its own copy."""
    copy_dir = None
    try:
        copy_dir = make_copy(root)
        target = copy_dir / canary["file"]
        mutated = apply_mutation(target.read_text(), canary)

        baseline = judge(canary, run(copy_dir, canary["test"]), "baseline")
        if not baseline["ok"]:
            return {"id": canary["id"], **baseline}

        target.write_text(mutated)
        return {"id": canary["id"], **judge(canary, run(copy_dir, canary["test"]), "mutant")}
    except Exception as e:  # noqa: BLE001  (any failure is the canary's verdict)
        return {"id": canary["id"], "ok": False, "verdict": "error", "detail": str(e)}
    finally:
        if copy_dir is not None:
            shutil.rmtree(copy_dir, ignore_errors=True)


def run_all(canaries: List[Dict[str, str]], concurrency: int = 4) -> List[Dict[str, Any]]:
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(run_canary, canaries))


def main(argv: List[str]) -> int:
    wanted = argv[1:]
    selected = [c for c in CANARIES if c["id"] in wanted] if wanted else list(CANARIES)
    unknown = set(wanted) - {c["id"] for c in CANARIES}
    if unknown:
        print(f"unknown canary id(s): {', '.join(sorted(unknown))}")
        return 2
    controls = [] if wanted else CONTROLS
    results = run_all(selected + controls)
    failed = 0
    for i, r in enumerate(results):
        control = controls[i - len(selected)] if i >= len(selected) else None
        passed = check_control(control, r) if control else r["ok"]
        failed += not passed
        want = f" (control, must be {control['expect']})" if control else ""
        detail = f" ({r['detail']})" if r.get("detail") and not passed else ""
        print(f"{'ok  ' if passed else 'FAIL'} {r['id']}: {r['verdict']}{want}{detail}")
    print(f"{len(results) - failed} of {len(results)} canaries and controls as expected")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
