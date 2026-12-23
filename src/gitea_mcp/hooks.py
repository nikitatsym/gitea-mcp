"""Manual code of the generated operations: checks before the request, changes to the result.

Encodings are data, see codegen/amendments.toml.
"""

from collections.abc import Callable
from typing import Any

from .config import allow_public
from .prepare import slim_issues, slim_repos, slim_workflow_runs

Values = dict[str, Any]
Before = Callable[[Values], None]
After = Callable[[Any, Values], Any]

BEFORE: dict[str, list[Before]] = {}
AFTER: dict[str, list[After]] = {}


def before(*operations: str) -> Callable[[Before], Before]:
    """Call the function with the inputs; it raises ValueError to refuse the call."""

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


@before("RepoEdit")
def keep_private(values: Values) -> None:
    if values.get("private") is False and not allow_public():
        raise ValueError("Public repos are not allowed: this server cannot make one public.")


@after("RepoSearch")
def brief_repos(result: Any, values: Values) -> Any:
    return slim_repos(result) if values["brief"] else result


@after("IssueListIssues", "RepoListPullRequests")
def brief_issues(result: Any, values: Values) -> Any:
    return slim_issues(result) if values["brief"] else result


@after("GetWorkflowRuns")
def brief_runs(result: Any, values: Values) -> Any:
    return slim_workflow_runs(result) if values["brief"] else result


@after("RepoGetContents")
def one_entry(result: Any, values: Values) -> Any:
    is_directory = isinstance(result, list)
    if is_directory:
        raise ValueError(f"{values['filepath']} is a directory; list it with RepoGetDirContents")
    return result


@after("RepoGetDirContents")
def directory(result: Any, values: Values) -> Any:
    is_directory = isinstance(result, list)
    if not is_directory:
        raise ValueError(f"{values['filepath']} is not a directory; read it with RepoGetContents")
    return result
