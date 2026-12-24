from typing import Any

from .client import GiteaClient
from .config import Settings, set_allow_public
from .server import build, server

__all__ = ["GiteaClient", "Settings", "client_var", "main", "mcp"]

client_var = server.client_var


def __getattr__(name: str) -> Any:
    """`mcp` is built on first use, so that `main` can read --allow-public before."""
    if name == "mcp":
        return build()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    parser = server.parser()
    parser.add_argument(
        "--allow-public",
        action="store_true",
        help="allow creating public repositories and organizations; blocked by default",
    )
    args = parser.parse_args()
    set_allow_public(args.allow_public)
    build()
    server.run(args)
