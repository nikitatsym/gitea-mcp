"""The server and its groups; the modules that import this register operations in them."""

from mcp_plinth import Server

from .client import GiteaClient
from .config import Settings

_USAGE = """

operation='$help' lists the operations, a line each.
operation='$help', params={'search': 'X'} shows the params of those with X in the name or description.
operation='$schema', params={'op': '<OpName>'} describes one operation in full.
operation='<OpName>', params={...} calls it; unknown and mistyped params are errors."""

server = Server("gitea", settings=Settings, client=GiteaClient)
get_client = server.get_client

# A group is the kind of action, not the HTTP verb. What a call may see and do, Gitea decides by the token.
gitea_read = server.group(
    "gitea_read",
    "Read from Gitea whatever the token of this server can see, private repositories too; changes nothing.\n\n"
    "To wait for CI, call $WorkflowRunsWait with the run or the pushed commit instead of polling."
    + _USAGE,
)
gitea_write = server.group(
    "gitea_write",
    "Create and update things in Gitea: issues, pull requests, files, repositories.\n\n"
    "Access, such as keys, teams, webhooks and branch protection, is managed in gitea_admin_write."
    + _USAGE,
)
gitea_execute = server.group(
    "gitea_execute",
    "Trigger actions in Gitea with effects beyond an edit: merge pull requests, update and overwrite "
    "branches, run and cancel workflows, sync mirrors, test webhooks." + _USAGE,
)
gitea_delete = server.group(
    "gitea_delete", "Delete things in Gitea.\n\nAccess is revoked in gitea_admin_write." + _USAGE
)
gitea_admin_read = server.group(
    "gitea_admin_read",
    "Read about the whole Gitea instance: users, organizations, system webhooks, cron jobs, runners. "
    "Needs the token of an instance admin." + _USAGE,
)
# It also has the actions and the deletions of its field: managing access matters more than how it is done.
gitea_admin_write = server.group(
    "gitea_admin_write",
    "Manage access to Gitea at every level, and administer the instance.\n\n"
    "Access is granted and revoked here: tokens, keys, OAuth2 applications, collaborators, teams, blocked "
    "users, CI runners, branch and tag protection and merging past it, git hooks, webhooks, push mirrors, "
    "transfers of repositories.\n"
    "The instance needs the token of its admin: users, organizations, system webhooks, cron jobs, runners."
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
