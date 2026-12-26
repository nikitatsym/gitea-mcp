"""Manual code of the generated operations: checks before the request, its login, changes to the result.

Encodings are data, see codegen/amendments.toml.
"""

import base64
import functools
from collections.abc import Callable
from importlib.metadata import version
from typing import Any

from mcp_plinth import ToolError

from .config import allow_public
from .core import get_client, server
from .logs import asked_lines, compile_filter, unpack
from .lookups import (
    filters_exist,
    fork_is_private,
    label_ids,
    milestone_exists,
    settings_have_effect,
    teams_exist,
)
from .prepare import (
    slim_comments,
    slim_commits,
    slim_entries,
    slim_issues,
    slim_job,
    slim_jobs,
    slim_notifications,
    slim_releases,
    slim_repos,
    slim_workflow_run,
    slim_workflow_runs,
)
from .wire import save_file

Values = dict[str, Any]
Before = Callable[[Values], None]
After = Callable[[Any, Values], Any]
Login = Callable[[Values], tuple[str, str]]

BEFORE: dict[str, list[Before]] = {}
AFTER: dict[str, list[After]] = {}
LOGIN: dict[str, Login] = {}
AFTER_ERROR = {
    "IssueEditIssue": (
        400,
        (
            "Gitea may have applied a part of this change before the error, such as the title "
            "or the state. Read the issue again with IssueGetIssue before the next edit."
        ),
    ),
    "RepoCreatePullRequest": (
        500,
        (
            "Gitea may have opened the pull request before the error, without some of the reviewers. Look for "
            "it with RepoListPullRequests before the next try. RepoGetPullRequest shows the users and teams that "
            "are asked for a review, RepoCreatePullReviewRequests adds the others."
        ),
    ),
    "RepoEdit": (
        400,
        (
            "Gitea may have applied a part of this change before the error, such as the name or the "
            "description. Read the repository again with RepoGet before the next edit; if the call renames "
            "it, try the new name too."
        ),
    ),
    "RepoEditPullRequest": (
        400,
        (
            "Gitea may have applied a part of this change before the error, such as the title "
            "or the state. Read the pull request again with RepoGetPullRequest before the next edit."
        ),
    ),
}
"""What to add to an error that Gitea answers the request with, and the lowest HTTP status that needs it."""


def before(*operations: str) -> Callable[[Before], Before]:
    """Call the function with the inputs; it may change them, or raise ToolError to refuse the call."""

    def register(fn: Before) -> Before:
        for name in operations:
            BEFORE.setdefault(name, []).append(fn)
        return fn

    return register


def after(*operations: str) -> Callable[[After], After]:
    """Call the function with the result and the inputs; it returns the new result."""

    def register(fn: After) -> After:
        for name in operations:
            AFTER.setdefault(name, []).append(fn)
        return fn

    return register


def login(*operations: str) -> Callable[[Login], Login]:
    """Call the function with the inputs; it returns the user and the password to send instead of the token."""

    def register(fn: Login) -> Login:
        LOGIN.update(dict.fromkeys(operations, fn))
        return fn

    return register


def _brief(slim: Callable[[Any], Any], *operations: str) -> None:
    """The short view of the result, unless the caller passes brief=false."""
    after(*operations)(lambda result, values: slim(result) if values["brief"] else result)


def _compact(slim: Callable[[Any], Any], *operations: str) -> None:
    after(*operations)(lambda result, values: slim(result))


@before("CreateFork")
def no_public_fork(values: Values) -> None:
    if not allow_public():
        fork_is_private(values["owner"], values["repo"])


@before("IssueCreateIssueAttachment", "IssueCreateIssueCommentAttachment", "RepoCreateReleaseAttachment")
def attachment_keeps_its_name(values: Values) -> None:
    # In the form httpx2 changes a name with " or a line break, in the query it does not.
    values.setdefault("name", values["attachment"].name)


@before("RepoEdit")
def a_way_to_update_pull_requests_is_left(values: Values) -> None:
    """Gitea checks this only after it has saved other fields, and not at all if it turns pull requests off."""
    if values.get("has_pull_requests") is False:
        return
    forbidden = [style for style in ("merge", "rebase") if values.get(f"allow_{style}_update") is False]
    if len(forbidden) == 2:
        raise ToolError(
            "allow_merge_update and allow_rebase_update are both false, and nothing was changed: "
            "Gitea needs one of the two to be allowed"
        )
    if (default := values.get("default_update_style")) in forbidden:
        raise ToolError(
            f"default_update_style is {default!r}, which allow_{default}_update = false forbids, and nothing "
            "was changed. Pass the other style, or allow this one"
        )


@before("RepoEdit")
def nothing_is_skipped(values: Values) -> None:
    mirror = {"mirror_interval", "mirror_username", "mirror_password", "mirror_token", "enable_prune"}
    branch, of_mirror = values.get("default_branch"), values.keys() & mirror
    if branch is not None or of_mirror:
        settings_have_effect(values["owner"], values["repo"], branch, of_mirror)


@before("RepoChangeFiles")
def no_file_is_deleted(values: Values) -> None:
    if deleted := [file.path for file in values["files"] if file.operation == "delete"]:
        raise ToolError(
            f"RepoChangeFiles does not delete files, and nothing was changed: {', '.join(deleted)}. "
            "RepoChangeAndDeleteFiles in gitea_delete takes the same params and deletes too"
        )


@before("RepoForcePushFiles")
def another_branch_is_overwritten(values: Values) -> None:
    if values["new_branch"] == values["branch"]:
        raise ToolError(
            f"new_branch and branch are both {values['branch']!r}: Gitea would add the commit to it and "
            "overwrite nothing. RepoChangeAndDeleteFiles in gitea_delete adds such a commit"
        )


@before("IssueAddLabel", "IssueCreateIssue", "IssueReplaceLabels", "RepoCreatePullRequest", "RepoEditPullRequest")
def labels_exist(values: Values) -> None:
    if labels := values.get("labels"):
        values["labels"] = label_ids(values["owner"], values["repo"], labels)


@before("IssueCreateIssue", "IssueEditIssue", "RepoEditPullRequest")
def the_milestone_exists(values: Values) -> None:
    if milestone := values.get("milestone"):
        milestone_exists(values["owner"], values["repo"], milestone)


@before("RepoCreatePullRequest", "RepoCreatePullReviewRequests")
def the_repository_has_teams(values: Values) -> None:
    if values.get("team_reviewers"):
        teams_exist(values["owner"], values["repo"])


@before(
    "IssueCreateIssueBlocking",
    "IssueCreateIssueDependencies",
    "IssueRemoveIssueBlocking",
    "IssueRemoveIssueDependencies",
)
def the_other_issue_is_in_the_same_repository(values: Values) -> None:
    # Without them Gitea looks for a repository without a name.
    values.setdefault("body_owner", values["owner"])
    values.setdefault("body_repo", values["repo"])


@before("DownloadActionsRunJobLogs", "GetWorkflowRunLogs")
def the_filter_is_a_regex(values: Values) -> None:
    if "filter" in values:
        compile_filter(values["filter"])


@before("RepoGetContentsExt")
def the_content_is_not_asked_for(values: Values) -> None:
    if "file_content" in values.get("includes", "").split(","):
        raise ToolError(
            "includes: file_content is not taken, a file of any size would go through the context of the "
            "agent. RepoGetRawFileOrLFS gives it as a file"
        )


@login("UserCreateToken", "UserDeleteAccessToken", "UserGetTokens")
def user_and_password(values: Values) -> tuple[str, str]:
    """Gitea takes no token here, but it takes one in the place of the password."""
    client = get_client()
    if "username" not in values:
        values["username"] = client.get("/user")["login"]
    return values["username"], values.get("password", client.token)


@before("IssueListIssues")
def list_filters_exist(values: Values) -> None:
    filters_exist(values["owner"], values["repo"], values.get("labels"), values.get("milestones"))


# Registered before the short view, which leaves the milestone out.
@after("IssueSearchIssues")
def search_filters_have_worked(result: Any, values: Values) -> Any:
    """Gitea drops a filter if it knows none of the names, and no API lists those of all repositories."""
    names_of = {
        "labels": lambda issue: [label["name"] for label in issue["labels"] or ()],
        "milestones": lambda issue: [issue["milestone"]["title"]] if issue["milestone"] else [],
    }
    for name in names_of.keys() & values.keys():
        found = {text.casefold() for issue in result for text in names_of[name](issue)}
        if result and found.isdisjoint(values[name].casefold().split(",")):
            shown = "IssueListLabels and OrgListLabels" if name == "labels" else "IssueGetMilestonesList"
            raise ToolError(
                f"{name}: Gitea knows none of {values[name]!r} and has answered as if there were no "
                f"such filter. The names in a repository: {shown}"
            )
    return result


_brief(
    slim_repos,
    "ListForks",
    "OrgListRepos",
    "RepoSearch",
    "UserCurrentListRepos",
    "UserCurrentListStarred",
    "UserCurrentListSubscriptions",
    "UserListRepos",
    "UserListStarred",
    "UserListSubscriptions",
)
_brief(
    slim_issues,
    "IssueListIssues",
    "RepoListPinnedIssues",
    "RepoListPinnedPullRequests",
    "RepoListPullRequests",
)
_brief(slim_comments, "IssueGetComments", "IssueGetRepoComments")
_brief(slim_releases, "RepoListReleases")
_brief(slim_notifications, "NotifyGetList", "NotifyGetRepoList")
_brief(slim_jobs, "ListWorkflowJobs", "ListWorkflowRunAttemptJobs")
_brief(slim_workflow_runs, "ActionsListWorkflowRuns", "GetWorkflowRuns")

_compact(slim_job, "GetWorkflowJob", "RerunWorkflowJob")
_compact(slim_jobs, "ListWorkflowRunJobs")
_compact(
    slim_workflow_run,
    "ApproveWorkflowRun",
    "CancelWorkflowRun",
    "ForceCancelWorkflowRun",
    "GetWorkflowRun",
    "GetWorkflowRunAttempt",
    "RerunWorkflowRun",
)


# A list that covers several repositories: without the repository, a number or an id leads nowhere.
_brief(
    functools.partial(slim_issues, repo=True),
    "IssueListBlocks",
    "IssueListIssueDependencies",
    "IssueSearchIssues",
)
# The operations on project columns take the id of an issue, not its number.
_brief(
    functools.partial(slim_issues, repo=True, global_id=True),
    "OrgListProjectColumnIssues",
    "RepoListProjectColumnIssues",
    "UserCurrentListProjectColumnIssues",
)
_brief(functools.partial(slim_jobs, repo=True), "ListAdminWorkflowJobs")
_brief(
    functools.partial(slim_workflow_runs, repo=True),
    "GetOrgWorkflowRuns",
    "GetUserWorkflowRuns",
    "ListAdminWorkflowRuns",
)
_compact(functools.partial(slim_jobs, repo=True), "GetOrgWorkflowJobs", "GetUserWorkflowJobs")


@after("RepoGetAllCommits")
def short_commits(result: Any, values: Values) -> Any:
    if not values["brief"]:
        return result
    asked = {name for name in ("stat", "files", "verification") if values.get(name)}
    return slim_commits(result, asked)


@before("RepoGetAllCommits")
def a_page_of_a_path_has_50_commits(values: Values) -> None:
    # Gitea serves 50 whatever `limit` says, and with another one the place of the page is wrong.
    if values.get("path"):
        values["limit"] = 50


@after("RepoGetCombinedStatusByRef")
def sum_up_all_statuses(result: Any, values: Values) -> Any:
    """Gitea's own sum covers one page only; the rule is that of modules/commitstatus."""
    states = {status["status"] for status in result["statuses"]}
    if states & {"error", "failure", "warning"}:
        state = "failure"
    else:
        state = "success" if states and states <= {"success", "skipped"} else "pending"
    return result | {"state": state, "total_count": len(result["statuses"])}


@after("DownloadActionsRunJobLogs")
def log_of_a_job(result: Any, values: Values) -> Any:
    return asked_lines(result, values)


@after("GetWorkflowRunLogs")
def logs_of_a_run(result: Any, values: Values) -> Any:
    where = f"run {values['run']} of {values['owner']}/{values['repo']}"
    return [{"file": name, "log": asked_lines(log, values)} for name, log in unpack(result, where)]


@after("gitea_version")
def both_versions(result: Any, values: Values) -> Any:
    return {"mcp": version("gitea-mcp"), "service": result}


@after("IssueDownloadIssueAttachment", "IssueDownloadIssueCommentAttachment", "RepoDownloadReleaseAttachment")
def attached_file(result: Any, values: Values) -> Any:
    # Gitea names the host of its ROOT_URL here, and the token is only for that of GITEA_URL.
    client = get_client()
    _, _, file = result["browser_download_url"].rpartition("/attachments/")
    return save_file(client, "GET", f"{client.base_url}/attachments/{file}", follow_redirects=True)


@after("GetBlob")
def blob(result: Any, values: Values) -> Any:
    if result["content"] is None:
        raise ToolError(
            f"the blob has {result['size']} bytes, more than Gitea gives out by the SHA. "
            "RepoGetRawFileOrLFS gets a file of any size by its path"
        )
    return server.save_file(result["sha"], [base64.b64decode(result["content"])])


_compact(
    slim_entries,
    "RepoApplyDiffPatch",
    "RepoChangeAndDeleteFiles",
    "RepoChangeFiles",
    "RepoCreateFile",
    "RepoForcePushFiles",
    "RepoGetContents",
    "RepoGetContentsExt",
    "RepoGetContentsList",
    "RepoGetDirContents",
    "RepoUpdateFile",
)


@after("RepoGetContents")
def one_entry(result: Any, values: Values) -> Any:
    is_directory = isinstance(result, list)
    if is_directory:
        raise ToolError(f"{values['filepath']} is a directory; list it with RepoGetDirContents")
    return result


@after("RepoGetDirContents")
def directory(result: Any, values: Values) -> Any:
    is_directory = isinstance(result, list)
    if not is_directory:
        raise ToolError(
            f"{values['filepath']} is not a directory; RepoGetContentsExt tells what it is, "
            "RepoGetRawFileOrLFS gets the content of a file"
        )
    return result
