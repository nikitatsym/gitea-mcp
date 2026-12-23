"""The complete server: importing `tools` and `waits` registers their operations."""

from . import tools, waits
from .core import groups, server
from .operations import load

__all__ = ["mcp", "server", "tools", "waits"]

for operation in load(groups):
    server.add(operation)

mcp = server.build()
