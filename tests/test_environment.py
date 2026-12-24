"""The integration tests go to the Gitea of tests/.env, whatever server the environment names."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from conftest import TESTS_DIR

PROBE = """
import pytest
from gitea_mcp.server import server

@pytest.mark.integration
def test_probe(agent, gitea_instance, gitea_token):
    assert (gitea_instance, gitea_token) == ("http://test.invalid", "test")
    assert (server.get_client().base_url, server.get_client().token) == ("", "")
"""


def _probe(directory: Path) -> subprocess.CompletedProcess[str]:
    """Run an integration test beside a copy of conftest.py, with a live server in the environment."""
    shutil.copy(TESTS_DIR / "conftest.py", directory)
    (directory / "test_probe.py").write_text(PROBE)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "integration", str(directory)],
        cwd=directory,
        env=os.environ | {"GITEA_URL": "http://live.invalid", "GITEA_TOKEN": "live", "PYTHONPATH": str(TESTS_DIR)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_file_wins_over_the_environment(tmp_path) -> None:
    (tmp_path / ".env").write_text("# comment\nGITEA_URL=http://test.invalid\nGITEA_TOKEN=test\n")

    result = _probe(tmp_path)

    assert "1 passed" in result.stdout, result.stdout


def test_the_environment_does_not_replace_the_file(tmp_path) -> None:
    result = _probe(tmp_path)

    assert result.returncode == 4, result.stdout
    assert "['GITEA_URL', 'GITEA_TOKEN'] not set in" in result.stderr
