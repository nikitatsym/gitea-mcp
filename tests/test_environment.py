"""The tests take nothing from the environment: they go to the Gitea of tests/.env, and nobody else gets there."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import ENV_FILE, TEST_GITEA, TESTS_DIR

PROBE = """
import pytest
from gitea_mcp.server import server

@pytest.mark.integration
def test_probe(agent, gitea_instance, gitea_token):
    assert (gitea_instance, gitea_token) == ("http://test.invalid", "test")
    assert (server.get_client().base_url, server.get_client().token) == ("", "")
    assert "body" in agent.schema("gitea_write", "IssueCreateIssue")["required"]
"""


LIVE = {"GITEA_URL": "http://live.invalid", "GITEA_TOKEN": "live", "MCP_GITEA_BRIEF_MAX": "0"}


def _probe(directory: Path) -> subprocess.CompletedProcess[str]:
    """Run an integration test beside a copy of conftest.py, with the settings of a live server in the environment."""
    shutil.copy(TESTS_DIR / "conftest.py", directory)
    (directory / "test_probe.py").write_text(PROBE)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "integration", str(directory)],
        cwd=directory,
        env=os.environ | LIVE | {"PYTHONPATH": str(TESTS_DIR)},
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


@pytest.mark.integration
def test_bootstrap_keeps_a_working_token_and_does_not_print_it() -> None:
    before = ENV_FILE.read_text()

    done = subprocess.run(
        [sys.executable, TESTS_DIR.parent / "scripts" / "bootstrap.py"], capture_output=True, text=True, check=True
    )

    assert ENV_FILE.read_text() == before
    assert TEST_GITEA["GITEA_TOKEN"] not in done.stdout + done.stderr


@pytest.mark.integration
def test_the_test_gitea_is_open_to_this_machine_only() -> None:
    compose = ["docker", "compose", "-f", TESTS_DIR / "docker-compose.yml", "port", "gitea", "3000"]

    assert subprocess.run(compose, capture_output=True, text=True, check=True).stdout.split() == ["127.0.0.1:3000"]
