"""The server and its groups; the modules that import this register operations in them."""

from mcp_plinth import Server

from .client import GiteaClient
from .config import Settings

_USAGE = """

operation='$help' lists the operations; params={'search': 'X'} narrows the list by name or description.
operation='$schema', params={'op': '<OpName>'} describes one operation in full.
operation='<OpName>', params={...} calls it; unknown and mistyped params are errors."""

server = Server("gitea", settings=Settings, client=GiteaClient)
get_client = server.get_client

# A group is a kind of effect, not an HTTP verb, so that access can be granted by group.
gitea_read = server.group(
    "gitea_read",
    "Read from Gitea; changes nothing.\n\n"
    "To wait for CI, call $WorkflowRunsWait with the run or the pushed commit instead of polling."
    + _USAGE,
)
gitea_write = server.group(
    "gitea_write", "Create and update things in Gitea: issues, pull requests, files, repositories." + _USAGE
)
gitea_execute = server.group(
    "gitea_execute",
    "Trigger actions in Gitea with effects beyond an edit: merge pull requests, run and cancel workflows, sync mirrors."
    + _USAGE,
)
gitea_delete = server.group("gitea_delete", "Delete things in Gitea." + _USAGE)
gitea_admin_read = server.group(
    "gitea_admin_read", "Read what only an instance admin sees in Gitea." + _USAGE
)
# Admin actions stay here rather than in gitea_execute: the admin boundary matters more.
gitea_admin_write = server.group(
    "gitea_admin_write",
    "Change what only an instance admin may in Gitea: users, organizations, cron jobs, runners; includes deletion."
    + _USAGE,
)

groups = {
    group.name: group
    for group in (
        gitea_read,
        gitea_write,
        gitea_execute,
        gitea_delete,
        gitea_admin_read,
        gitea_admin_write,
    )
}
