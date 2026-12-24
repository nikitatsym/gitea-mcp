"""What a host behind a gateway does: `file_host.py mcp|files DIRECTORY FILES_URL PORT`."""

import sys
from pathlib import Path

import uvicorn
from mcp_plinth import FileLinks, use_files

from gitea_mcp import mcp


def main() -> None:
    role, directory, base_url, port = sys.argv[1:]
    files = FileLinks(Path(directory), base_url)
    if role == "mcp":
        use_files(files)
        app = mcp.streamable_http_app(stateless_http=True)
    else:
        app = files.app()
    uvicorn.run(app, port=int(port), log_level="warning")


main()
