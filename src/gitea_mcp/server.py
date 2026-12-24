"""The complete server: importing `tools` and `waits` registers their operations."""

import functools
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import tools, waits
from .core import groups, server
from .operations import load

__all__ = ["build", "server", "tools", "waits"]


@functools.cache
def build() -> MCPServer[Any]:
    """The schemas say whether something public can be made, so `set_allow_public` comes first."""
    for operation in load(groups):
        server.add(operation)
    return server.build()
