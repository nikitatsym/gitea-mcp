"""The complete server: importing `waits` registers its operations, `build` adds the generated ones."""

import functools
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_plinth import ROOT

from . import waits
from .core import groups, server
from .operations import load

__all__ = ["build", "server", "waits"]


@functools.cache
def build() -> MCPServer[Any]:
    """The schemas say whether something public can be made, so `set_allow_public` comes first."""
    for operation in load(groups | {ROOT.name: ROOT}):
        server.add(operation)
    return server.build()
