"""Checks that ask Gitea first: it would skip what it does not find, and answer with success."""

from collections.abc import Collection
from typing import Any

from mcp_plinth import APIError, ToolError

from .config import NOT_PUBLIC
from .core import get_client
from .wire import segment

_SHOWN = 50


def _repo_path(owner: str, repo: str) -> str:
    return f"/repos/{segment('owner', owner)}/{segment('repo', repo)}"


def _list(names: Collection[str]) -> str:
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return f"{', '.join(sorted(names)[:_SHOWN])}{more}" if names else "none"


def _in_organization(owner: str, repo: str) -> bool:
    return get_client().get(_repo_path(owner, repo))["owner"]["type"] == "Organization"


def _org_labels(owner: str, repo: str) -> list[dict[str, Any]]:
    """The labels of the organization that owns the repository; a user has none."""
    if not _in_organization(owner, repo):
        return []
    return get_client().paginate(f"/orgs/{segment('owner', owner)}/labels")


def label_ids(owner: str, repo: str, labels: list[int] | list[str]) -> list[int]:
    """The IDs of labels that an issue of the repository can have; ToolError if one is unknown."""
    key = "name" if isinstance(labels[0], str) else "id"
    known: dict[int | str, list[dict[str, Any]]] = {}
    for label in get_client().paginate(f"{_repo_path(owner, repo)}/labels"):
        known.setdefault(label[key], []).append(label)
    asked: dict[int | str, None] = dict.fromkeys(labels)
    if not known.keys() >= asked.keys():
        # By name, a label of the repository hides that of its organization.
        known = {label[key]: [label] for label in _org_labels(owner, repo)} | known
    if unknown := [label for label in asked if label not in known]:
        shown = _list([f"{label['name']!r} ({label['id']})" for same in known.values() for label in same])
        raise ToolError(
            f"labels: {owner}/{repo} has no {', '.join(map(repr, unknown))}, and nothing was changed. "
            f"IssueListLabels and OrgListLabels show its labels: {shown}"
        )
    scopes: dict[str, str] = {}
    for name in asked:
        label, *others = known[name]
        if others:
            ids = [same["id"] for same in known[name]]
            raise ToolError(f"labels: {name!r} is the name of several labels, pass one of the IDs {ids}")
        scope, _, rest = label["name"].rpartition("/")
        if label["exclusive"] and scope and rest:
            if scope in scopes:
                pair = f"{scopes[scope]!r} and {label['name']!r}"
                raise ToolError(f"labels: {pair} exclude each other, pass one of them")
            scopes[scope] = label["name"]
    return [known[label][0]["id"] for label in labels]


def filters_exist(owner: str, repo: str, labels: str | None, milestones: str | None) -> None:
    """Refuse a filter by a label or a milestone that the repository does not have."""
    client, path = get_client(), _repo_path(owner, repo)
    if labels is not None:
        known = {label["name"] for label in client.paginate(f"{path}/labels")}
        if unknown := [name for name in labels.split(",") if name not in known]:
            raise ToolError(
                f"labels: {owner}/{repo} has no label {', '.join(map(repr, unknown))}, and Gitea would "
                f"leave it out of the filter. The repository has: {_list(known)}. For a label of its "
                "organization call IssueSearchIssues"
            )
    if milestones is not None:
        found = client.paginate(f"{path}/milestones", {"state": "all"})
        titles = {milestone["title"] for milestone in found}
        known = titles | {str(milestone["id"]) for milestone in found}
        if unknown := [name for name in milestones.split(",") if name not in known]:
            raise ToolError(
                f"milestones: {owner}/{repo} has no milestone {', '.join(map(repr, unknown))}, and Gitea "
                f"would leave it out of the filter. The repository has: {_list(titles)}"
            )


def milestone_exists(owner: str, repo: str, milestone_id: int) -> None:
    refusal = ToolError(
        f"milestone: {owner}/{repo} has no milestone {milestone_id}, and nothing was changed. "
        "IssueGetMilestonesList with state = all shows the IDs"
    )
    try:
        found = get_client().get(f"{_repo_path(owner, repo)}/milestones/{milestone_id}")
    except APIError as exc:
        if exc.status != 404:
            raise
        raise refusal from exc
    # Gitea falls back to a milestone whose name is this number.
    if found["id"] != milestone_id:
        raise refusal


def teams_exist(owner: str, repo: str) -> None:
    """Refuse teams as reviewers in the repository of a user: Gitea leaves them out."""
    if not _in_organization(owner, repo):
        raise ToolError(
            f"team_reviewers: {owner}/{repo} belongs to a user, who has no teams, and nothing was changed. "
            "Pass reviewers instead"
        )


def author_is_no_reviewer(reviewers: list[str]) -> None:
    """Refuse the user of the token as a reviewer: Gitea opens the pull request first and then fails."""
    try:
        user = get_client().get("/user")
    except APIError as exc:
        if exc.status != 403:
            raise
        raise ToolError(
            "reviewers: the token has no scope read:user, so the server cannot tell whether one of them is its "
            "user, who cannot review. Nothing was changed. Open the pull request without reviewers, then add "
            "them with RepoCreatePullReviewRequests"
        ) from exc
    names = {user["login"].casefold(), user["email"].casefold()}
    if own := [name for name in reviewers if name.casefold() in names]:
        raise ToolError(
            f"reviewers: {', '.join(own)} is the user of the token, who opens the pull request and cannot "
            "review it. Nothing was changed"
        )


def fork_is_private(owner: str, repo: str) -> None:
    """Refuse a fork that others could see: Gitea makes it as private as its source."""
    found = get_client().get(_repo_path(owner, repo))
    if not (found["private"] or found["internal"]):
        raise ToolError(
            f"{owner}/{repo} is public, its fork would be too, and {NOT_PUBLIC}. Nothing was created. "
            "RepoMigrate with private = true makes a private copy"
        )


def settings_have_effect(
    owner: str, repo: str, default_branch: str | None, of_mirror: Collection[str]
) -> None:
    """Refuse a default branch that does not exist, and the settings of a mirror for another repository."""
    client, path = get_client(), _repo_path(owner, repo)
    found = client.get(path)
    if of_mirror and not found["mirror"]:
        raise ToolError(
            f"{owner}/{repo} is not a pull mirror, so it does not take {_list(of_mirror)}, and nothing was "
            "changed. RepoMigrate with mirror = true makes one, RepoAddPushMirror adds a push mirror"
        )
    if default_branch is None or found["empty"]:
        return
    try:
        client.get(f"{path}/branches/{segment('default_branch', default_branch)}")
    except APIError as exc:
        if exc.status != 404:
            raise
        raise ToolError(
            f"default_branch: {owner}/{repo} has no branch {default_branch!r}, and nothing was changed. "
            "RepoListBranches shows the branches"
        ) from exc
