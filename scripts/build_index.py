#!/usr/bin/env python3
"""Write the PEP 503 index of all released wheels, once the new one is among them.

Usage: build_index.py WHEEL DIRECTORY
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

# `gh release create` returns before the API shows the new release.
ATTEMPTS = 20
PAUSE = 3.0


def released() -> list[str]:
    """The addresses of the files of all releases."""
    releases = f"repos/{os.environ['GITHUB_REPOSITORY']}/releases"
    command = ["gh", "api", releases, "--paginate", "--jq", ".[].assets[].browser_download_url"]
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.split()


def released_with(wheel: str) -> list[str]:
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(PAUSE)
        urls = released()
        if any(url.endswith(f"/{wheel}") for url in urls):
            return urls
    raise SystemExit(f"{wheel} is not among the released files, so there is no new index")


def main(wheel: str, directory: str) -> None:
    links = [f'<a href="{url}">{url.rpartition("/")[2]}</a><br>\n' for url in released_with(Path(wheel).name)]
    index = Path(directory) / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text(f"<!DOCTYPE html><html><body>\n{''.join(links)}</body></html>\n", "utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
