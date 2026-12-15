"""run-mcp.sh finds a python3 that has drak_ops, not just the first one on PATH (a project
venv puts its own first). The behaviour lives in the hermetic shell test
tests/run-mcp-drak-ops-python.test.sh, shared word for word with the other MCP repos;
this runs it under pytest so CI covers it."""
import subprocess
from pathlib import Path

TEST = Path(__file__).with_name("run-mcp-drak-ops-python.test.sh")


def test_run_mcp_steps_past_a_python3_without_drak_ops():
    result = subprocess.run(["bash", str(TEST)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "failed=0" in result.stdout
