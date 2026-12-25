"""The index that a release publishes: complete, or none at all."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import build_index
import pytest

FILES = "https://github.com/me/proj/releases/download"
OLD, NEW = (f"{FILES}/v1.0.{n}/gitea_mcp-1.0.{n}-py3-none-any.whl" for n in (9, 10))


@pytest.fixture
def publish(tmp_path: Path, monkeypatch) -> Callable[..., Path]:
    """Build the index for NEW, with a `gh` that gives these answers in turn and then fails."""

    def run(*answers: list[str]) -> Path:
        for number, urls in enumerate(answers, 1):
            (tmp_path / str(number)).write_text("".join(f"{url}\n" for url in urls))
        gh = tmp_path / "gh"
        gh.write_text(f'#!/bin/sh\ncd {tmp_path}\necho >> calls\nexec cat "$(($(wc -l < calls)))"\n')
        gh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("GITHUB_REPOSITORY", "me/proj")
        monkeypatch.setattr(build_index, "PAUSE", 0)
        monkeypatch.setattr(build_index, "ATTEMPTS", 2)
        build_index.main(f"dist/{NEW.rpartition('/')[2]}", str(tmp_path / "simple"))
        return tmp_path / "simple" / "index.html"

    return run


def test_the_index_waits_for_the_new_wheel_and_has_the_old_ones(publish) -> None:
    index = publish([OLD], [NEW, OLD]).read_text()

    assert re.findall(r'<a href="(.+?)">(.+?)</a>', index) == [(url, url.rpartition("/")[2]) for url in (NEW, OLD)]


def test_without_the_new_wheel_there_is_no_index(publish, tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"gitea_mcp-1\.0\.10-py3-none-any\.whl is not among the released files"):
        publish([OLD], [OLD])
    assert not (tmp_path / "simple").exists()


def test_a_failed_request_is_not_an_empty_index(publish, tmp_path: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        publish([OLD])
    assert not (tmp_path / "simple").exists()
