from .client import GiteaClient
from .config import Settings, set_allow_public
from .server import mcp, server

__all__ = ["GiteaClient", "Settings", "client_var", "main", "mcp"]

client_var = server.client_var


def main() -> None:
    parser = server.parser()
    parser.add_argument(
        "--allow-public",
        action="store_true",
        help="allow creating public repositories and organizations; blocked by default",
    )
    args = parser.parse_args()
    set_allow_public(args.allow_public)
    server.run(args)
