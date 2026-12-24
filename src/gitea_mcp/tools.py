"""Operations written by hand, for the endpoints that codegen/operations.toml does not have yet."""

import base64
import io
import json
import re
import zipfile
import zlib
from importlib.metadata import version as _pkg_version
from typing import Annotated, Literal

import httpx2
from mcp_plinth import ROOT, APIError, ToolError
from pydantic import AfterValidator, Field

from .client import ResponseTooLarge
from .core import (
    get_client,
    gitea_admin_write,
    gitea_delete,
    gitea_read,
    gitea_write,
    server,
)
from .lookups import label_ids, milestone_exists
from .prepare import build_payload, files_answer, unwrap_response, validate_brief

op = server.op


_PATH_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _call(method: Literal["POST", "PATCH"], path: str, kw: dict, *, rename: dict | None = None):
    """POST or PATCH, deriving the path params and the body from `kw`.

    Placeholders in `path` (e.g. `/repos/{owner}/{repo}`) are interpolated
    from `kw` and left out of the body. `rename` maps Python names to API field
    names. See `prepare.build_payload` for omission semantics.
    """
    placeholders = _PATH_PLACEHOLDER.findall(path)
    formatted = path.format(**{k: kw[k] for k in placeholders})
    body = build_payload(kw, exclude=placeholders, rename=rename)
    client = get_client()
    send = {"POST": client.post, "PATCH": client.patch}[method]
    return unwrap_response(send(formatted, json=body))


# ── Shared parameter annotations ─────────────────────────────────────────────
# One definition per parameter that repeats across create/edit twins, so the
# generated help and schema cannot drift between them.

_HookConfig = Annotated[dict, Field(description="Webhook config (string keys, string values). Required keys depend on hook_type. For 'gitea'/'gogs': {'url': 'https://...', 'content_type': 'json'|'form', 'secret': '...'}. Other hook types use their own URL/token fields.")]
# Gitea skips a name it does not know, and takes an empty list for push. The same names are in codegen/amendments.toml.
_HookEvent = Literal[
    "create", "delete", "fork", "push", "repository", "wiki", "release", "package",
    "status", "workflow_run", "workflow_job", "issues", "issues_only", "issue_assign",
    "issue_label", "issue_milestone", "issue_comment", "pull_request", "pull_request_only",
    "pull_request_assign", "pull_request_label", "pull_request_milestone",
    "pull_request_comment", "pull_request_review", "pull_request_review_request",
    "pull_request_sync",
]
_HookEvents = Annotated[list[_HookEvent], Field(min_length=1, description="Events to subscribe to, at least one. issues and pull_request include all their kinds, issues_only and pull_request_only do not; an answer shows those as issues and pull_request.")]
_HookType = Annotated[Literal["gitea", "gogs", "slack", "discord", "dingtalk", "telegram", "msteams", "feishu", "matrix", "wechatwork", "packagist"], Field(description="Webhook delivery type — determines required keys in `config`.")]

_Labels = Annotated[list[int] | list[str] | None, Field(description=(
    "Label IDs from IssueListLabels or OrgListLabels, or label names; not both kinds in one call. "
    "An unknown label refuses the call."
))]
_Assignees = Annotated[list[str] | None, Field(description="List of USERNAMES to assign (NOT user IDs / NOT display names).")]
_AssigneesPatch = Annotated[list[str] | None, Field(description="Replacement list of assignee USERNAMES (NOT user IDs / NOT display names).")]
_MilestoneId = Annotated[int | None, Field(ge=1, description="Milestone integer ID from IssueGetMilestonesList (NOT the milestone title). An unknown one refuses the call.")]
_MilestonePatch = Annotated[int | None, Field(description="Milestone integer ID from IssueGetMilestonesList (NOT the milestone title). Pass 0 to clear.")]


# ── General ──────────────────────────────────────────────────────────────────


@op(ROOT)
def gitea_version():
    """Get the Gitea MCP server version and service version."""
    return {"mcp": _pkg_version("gitea-mcp"), "service": get_client().get("/version")}


# ── Users ────────────────────────────────────────────────────────────────────


@op(gitea_write)
def update_user_avatar(
    image: Annotated[str, Field(description="Base64-encoded image bytes (PNG/JPEG). NOT a URL and NOT a file path — read the file and base64-encode its bytes.")],
):
    """Set the current user's avatar.

    Gitea takes the picture as a base64 string in the JSON body
    (UpdateUserAvatarOption), not as a multipart file upload."""
    return unwrap_response(get_client().post("/user/avatar", json={"image": image}))


# ── Access Tokens ────────────────────────────────────────────────────────────


def _basic_auth_request(method: str, path: str, username: str, password: str, json=None):
    """Call Gitea API with HTTP Basic auth.

    /users/{username}/tokens hard-requires basic auth (reqBasicOrRevProxyAuth
    in routers/api/v1/api.go) — the token-auth client cannot reach it.
    """
    r = httpx2.request(
        method,
        f"{get_client().base_url}/api/v1{path}",
        auth=(username, password),
        json=json,
        timeout=30.0,
    )
    if r.status_code >= 300:
        raise APIError(r.status_code, method, path, r.text)
    return r.json() if r.content else None


def _basic_auth_identity(username: str | None, password: str | None, scope: str):
    """Resolve the (user, password) pair the /users/{username}/tokens ops call with.

    Both halves default: the user from `/user`, the password from GITEA_TOKEN.
    Gitea's Basic.Verify accepts a PAT in the password field when the token
    carries `scope` (or `all`), which is why a token works where the endpoint
    asks for a password. `scope` only shapes the error message - it is the
    instance, not this code, that enforces it.
    """
    pwd = password or get_client().token
    user = username
    if not user:
        user = (get_client().get("/user") or {}).get("login")
    if not user or not pwd:
        raise ToolError(
            "username/password unresolved - pass them as args, or ensure "
            f"GITEA_TOKEN is set and has {scope} (or all) scope"
        )
    return user, pwd


@op(gitea_admin_write)
def create_user_access_token(
    name: Annotated[str, Field(description="Human-readable token name (shown in user's token list).")],
    scopes: Annotated[list[str], Field(description=(
        "OAuth-style scope strings. Format: '<verb>:<resource>' or 'all'. "
        "Verbs: read, write. Resources: activitypub, admin, issue, misc, "
        "notification, organization, package, repository, user. "
        "Examples: ['write:repository'], ['read:user', 'read:package'], ['all']."
    ))],
    username: Annotated[str | None, Field(description="Target username. Defaults to the authenticated user (derived from /user).")] = None,
    password: Annotated[str | None, Field(description="Basic-auth password OR an existing PAT with 'write:user' / 'all' scope. Defaults to GITEA_TOKEN.")] = None,
):
    """Create a personal access token for a user.

    Requires HTTP Basic auth. Defaults to self-token-rotation using the
    configured `GITEA_TOKEN` as the Basic password (Gitea's Basic.Verify
    accepts a PAT in the password field if it has `write:user` or `all`
    scope); username is auto-derived from /user. Pass `username` +
    `password` to create a token for a different user.

    The response's `sha1` field is the raw token — Gitea will not show it again.
    """
    user, pwd = _basic_auth_identity(username, password, "write:user")
    return unwrap_response(
        _basic_auth_request(
            "POST",
            f"/users/{user}/tokens",
            user,
            pwd,
            json={"name": name, "scopes": scopes},
        )
    )

@op(gitea_read)
def list_user_access_tokens(
    username: Annotated[str | None, Field(description="Target username. Defaults to the authenticated user (derived from /user).")] = None,
    password: Annotated[str | None, Field(description="Basic-auth password OR an existing PAT with 'read:user' / 'all' scope. Defaults to GITEA_TOKEN.")] = None,
):
    """List a user's personal access tokens (id, name, scopes — never the secret).

    Requires HTTP Basic auth, exactly like create_user_access_token: the
    token-auth client cannot reach /users/{username}/tokens. Defaults to the
    authenticated user with `GITEA_TOKEN` as the Basic password (Gitea's
    Basic.Verify accepts a PAT there if it has `read:user` or `all` scope).

    Use the returned `id` as the `token` argument of
    delete_user_access_token."""
    user, pwd = _basic_auth_identity(username, password, "read:user")
    return get_client().paginate(f"/users/{user}/tokens", auth=(user, pwd))

@op(gitea_admin_write)
def delete_user_access_token(
    token: Annotated[str, Field(description="Token `id` (int64, passed as a string) from list_user_access_tokens; Gitea also accepts the token's `name` when the id is unavailable. NOT the secret token value.")],
    username: Annotated[str | None, Field(description="Target username. Defaults to the authenticated user (derived from /user).")] = None,
    password: Annotated[str | None, Field(description="Basic-auth password OR an existing PAT with 'write:user' / 'all' scope. Defaults to GITEA_TOKEN.")] = None,
):
    """Delete a user's personal access token. Irreversible — the token stops working at once.

    Requires HTTP Basic auth, exactly like create_user_access_token: the
    token-auth client cannot reach /users/{username}/tokens/{token}.
    Defaults to the authenticated user with `GITEA_TOKEN` as the Basic
    password. Deleting the token currently configured as `GITEA_TOKEN`
    locks this MCP server out of the instance."""
    user, pwd = _basic_auth_identity(username, password, "write:user")
    return unwrap_response(_basic_auth_request("DELETE", f"/users/{user}/tokens/{token}", user, pwd))

# ── Repositories ─────────────────────────────────────────────────────────────


@op(gitea_write)
def update_repo_avatar(
    owner: str,
    repo: str,
    image: Annotated[str, Field(description="Base64-encoded image file content (PNG/JPEG/GIF), NOT a URL and NOT a file path. Sent as a JSON body field — this endpoint is not a multipart upload.")],
):
    """Set a repository's avatar from a base64-encoded image."""
    return _call("POST", "/repos/{owner}/{repo}/avatar", locals())


def _hook_body(hook_type: str, config: dict, events: list, active: bool) -> dict:
    return {"type": hook_type, "config": config, "events": events, "active": active}


# ── Webhooks ─────────────────────────────────────────────────────────────────


@op(gitea_admin_write)
def create_repo_webhook(
    owner: str,
    repo: str,
    config: _HookConfig,
    events: _HookEvents,
    hook_type: _HookType = "gitea",
    active: bool = True,
):
    """Create a webhook for a repository."""
    return unwrap_response(get_client().post(
        f"/repos/{owner}/{repo}/hooks", json=_hook_body(hook_type, config, events, active),
    ))


@op(gitea_admin_write)
def create_user_webhook(
    config: _HookConfig,
    events: _HookEvents,
    hook_type: _HookType = "gitea",
    active: bool = True,
):
    """Create a webhook on the authenticated user's account."""
    return unwrap_response(get_client().post(
        "/user/hooks", json=_hook_body(hook_type, config, events, active),
    ))


@op(gitea_admin_write)
def create_org_webhook(
    org: str,
    config: _HookConfig,
    events: _HookEvents,
    hook_type: _HookType = "gitea",
    active: bool = True,
):
    """Create a webhook for an organization."""
    return unwrap_response(get_client().post(
        f"/orgs/{org}/hooks", json=_hook_body(hook_type, config, events, active),
    ))


# ── Deploy Keys ──────────────────────────────────────────────────────────────


@op(gitea_admin_write)
def create_deploy_key(
    owner: str,
    repo: str,
    title: str,
    key: Annotated[str, Field(description="OpenSSH public-key text — full line, e.g. 'ssh-ed25519 AAAA... user@host'.")],
    read_only: Annotated[bool, Field(description="True (default) = read-only clone access; False = read+write (push allowed).")] = True,
):
    """Add a deploy key to a repository."""
    body: dict = {"title": title, "key": key, "read_only": read_only}
    return unwrap_response(get_client().post(f"/repos/{owner}/{repo}/keys", json=body))

@op(gitea_admin_write)
def create_deploy_token(
    owner: str,
    repo: str,
    title: Annotated[str, Field(description="Name of the token, unique among the repository's deploy keys and tokens.")],
    read_only: Annotated[bool, Field(description="True (default) = clone/fetch only; False = push allowed too.")] = True,
):
    """Add a deploy token to a repository: a credential for git over HTTPS scoped to this one repository.

    The plaintext secret is in the response's `token` field and is shown only
    once. It is listed and deleted like a deploy key (RepoListKeys,
    RepoDeleteKey)."""
    return _call("POST", "/repos/{owner}/{repo}/keys/tokens", locals())


# ── Files and Content ────────────────────────────────────────────────────────


@op(gitea_read)
def get_files_contents_query(
    owner: str,
    repo: str,
    files: Annotated[list[str], Field(description="Repo-relative file paths to fetch in one round trip, e.g. ['README.md', 'src/main.py'].")],
    ref: Annotated[str | None, Field(description="Branch / tag / commit SHA to read from. Defaults to the repo's default branch.")] = None,
):
    """Same batch read as RepoGetFileContentsPost, with the file list JSON-encoded into the query string instead of the body.

    Prefer RepoGetFileContentsPost; this GET variant exists for callers that
    cannot send a body, and a long path list can overflow the URL. The answer
    is the same: {items, next}, where `next` is the params to get the files
    that did not fit."""

    values = build_payload(locals())
    params = {"body": json.dumps({"files": files})}
    if ref is not None:
        params["ref"] = ref
    found = get_client().get(f"/repos/{owner}/{repo}/file-contents", params=params)
    return files_answer(found, values)


@op(gitea_read)
def get_media_file(
    owner: str,
    repo: str,
    filepath: Annotated[str, Field(description="Path of the file to get, optionally prefixed with a ref as '{ref}/{filepath}'. Slashes are part of the path and are passed through as-is.")],
    ref: Annotated[str | None, Field(description="Branch / tag / commit SHA to read from. Defaults to the repo's default branch.")] = None,
):
    """Get a file, or its LFS object, from a repository.

    This endpoint serves application/octet-stream, so the bytes are returned
    BASE64-ENCODED as a string — an MCP result cannot carry raw bytes. Decode
    before use. For text files prefer RepoGetRawFile, which returns plain text."""
    params = build_payload(locals(), exclude=("owner", "repo", "filepath"))
    data = get_client().download(
        f"/repos/{owner}/{repo}/media/{filepath}", params=params or None
    )
    return base64.b64encode(data).decode()


def _decoded(content: str) -> bytes:
    try:
        return base64.b64decode(content)
    except ValueError as exc:
        raise ToolError(f"content is not Base64: {exc}") from exc


# ── Tags and Releases ───────────────────────────────────────────────────────


@op(gitea_write)
def create_release_attachment(
    owner: str,
    repo: str,
    release_id: int,
    name: Annotated[str, Field(description="Filename the attachment is published under, e.g. 'gitea-mcp-1.0.0.tar.gz'. Gitea may reject extensions its attachment allowlist forbids (400).")],
    content: Annotated[str, Field(description="Base64-encoded file content. An MCP client cannot send raw bytes, so encode the file first; it is decoded here and uploaded as multipart/form-data.")],
):
    """Upload a file as an attachment on a release.

    Sent as multipart/form-data under the `attachment` field, with `name` as
    the published filename. Oversized files are rejected by Gitea with 413."""
    return unwrap_response(
        get_client().upload(
            f"/repos/{owner}/{repo}/releases/{release_id}/assets",
            "attachment",
            name,
            _decoded(content),
            params={"name": name},
        )
    )


# ── Issues ───────────────────────────────────────────────────────────────────


@op(gitea_write)
def create_issue(
    owner: str,
    repo: str,
    title: str,
    body: Annotated[str | None, Field(description="Issue body as markdown. MUST include a <brief>short summary</brief> tag (enforced) for list views.")] = None,
    assignees: _Assignees = None,
    milestone_id: _MilestoneId = None,
    labels: _Labels = None,
):
    """Create an issue in a repository. Body must include <brief>summary</brief> tag."""
    validate_brief(body)
    if labels:
        labels = label_ids(owner, repo, labels)
    if milestone_id is not None:
        milestone_exists(owner, repo, milestone_id)
    return _call("POST", "/repos/{owner}/{repo}/issues", locals(), rename={"milestone_id": "milestone"})

@op(gitea_write)
def edit_issue(
    owner: str,
    repo: str,
    index: int,
    title: Annotated[str | None, Field(min_length=1, description="Omit it to keep the title.")] = None,
    body: Annotated[str | None, Field(description="New issue body as markdown. If provided, MUST include a <brief>short summary</brief> tag (enforced).")] = None,
    state: Annotated[Literal["open", "closed"] | None, Field(description="Change issue state.")] = None,
    assignees: _AssigneesPatch = None,
    milestone: _MilestonePatch = None,
    due_date: Annotated[str | None, Field(description="ISO-8601 timestamp, e.g. '2026-05-20T00:00:00Z'.")] = None,
):
    """Edit an issue. State can be 'open' or 'closed'. Body must include <brief>summary</brief> tag.

    Labels cannot be changed on this endpoint; use IssueReplaceLabels or
    IssueAddLabel."""
    if body is not None:
        validate_brief(body)
    return _call("PATCH", "/repos/{owner}/{repo}/issues/{index}", locals())


# ── Issue Extended ───────────────────────────────────────────────────────────


@op(gitea_write)
def add_issue_dependency(
    owner: str,
    repo: str,
    index: int,
    depends_on_id: Annotated[int, Field(description=(
        "Issue index of the dependency in the SAME repo (the per-repo "
        "issue number, NOT a global issue ID). The issue at `index` will "
        "depend on issue #depends_on_id."
    ))],
):
    """Add a dependency to an issue. depends_on_id is the index of the dependency issue."""
    # Body is Gitea's IssueMeta {index, owner, repo}; owner/repo must match the
    # URL repo or Gitea resolves the body pair as a cross-repo dependency.
    return unwrap_response(
        get_client().post(
            f"/repos/{owner}/{repo}/issues/{index}/dependencies",
            json={"index": depends_on_id, "owner": owner, "repo": repo},
        )
    )

@op(gitea_delete)
def remove_issue_dependency(
    owner: str,
    repo: str,
    index: int,
    depends_on_id: Annotated[int, Field(description=(
        "Issue index of the dependency in the SAME repo (per-repo issue "
        "number, NOT a global issue ID). Removes the dependency edge from "
        "issue #index to issue #depends_on_id."
    ))],
):
    """Remove a dependency from an issue."""
    return unwrap_response(
        get_client()._json(
            "DELETE",
            f"/repos/{owner}/{repo}/issues/{index}/dependencies",
            json={"index": depends_on_id, "owner": owner, "repo": repo},
        )
    )


@op(gitea_write)
def add_issue_block(
    owner: str,
    repo: str,
    index: int,
    blocked_index: Annotated[int, Field(description=(
        "Issue index of the issue to BLOCK (the per-repo issue number, NOT a "
        "global issue ID). Issue #blocked_index will not be closable until "
        "issue #index closes."
    ))],
    blocked_owner: Annotated[str | None, Field(description="Owner of the blocked issue's repo, for a cross-repo block. Defaults to `owner`; cross-repo needs the instance's cross-repository-dependencies setting enabled.")] = None,
    blocked_repo: Annotated[str | None, Field(description="Repo NAME of the blocked issue, for a cross-repo block. Defaults to `repo`.")] = None,
):
    """Make this issue block another one, so the other cannot close first."""
    # Body is Gitea's IssueMeta {index, owner, repo} naming the BLOCKED issue.
    return unwrap_response(
        get_client().post(
            f"/repos/{owner}/{repo}/issues/{index}/blocks",
            json={
                "index": blocked_index,
                "owner": blocked_owner or owner,
                "repo": blocked_repo or repo,
            },
        )
    )

@op(gitea_delete)
def remove_issue_block(
    owner: str,
    repo: str,
    index: int,
    blocked_index: Annotated[int, Field(description=(
        "Issue index of the issue to UNBLOCK (per-repo issue number, NOT a "
        "global issue ID). Removes the block edge from issue #index to "
        "issue #blocked_index."
    ))],
    blocked_owner: Annotated[str | None, Field(description="Owner of the blocked issue's repo, for a cross-repo block. Defaults to `owner`.")] = None,
    blocked_repo: Annotated[str | None, Field(description="Repo NAME of the blocked issue, for a cross-repo block. Defaults to `repo`.")] = None,
):
    """Stop this issue from blocking another one."""
    # Gitea reads the IssueMeta body on this DELETE, which the client's
    # `delete()` (query-params only) cannot carry.
    return unwrap_response(
        get_client()._json(
            "DELETE",
            f"/repos/{owner}/{repo}/issues/{index}/blocks",
            json={
                "index": blocked_index,
                "owner": blocked_owner or owner,
                "repo": blocked_repo or repo,
            },
        )
    )


# Issue and issue-comment attachments take the same multipart trio; Gitea's two
# endpoints differ only in what the file hangs off.
_AttachmentFilename = Annotated[str, Field(description="Filename to send in the multipart part, e.g. 'trace.log'. Used as the display name when `name` is omitted.")]
_AttachmentContent = Annotated[str, Field(description="Base64-encoded file content. An MCP client cannot send raw bytes, so encode first; the op decodes before upload.")]
_AttachmentName = Annotated[str | None, Field(description="Display name to store the attachment under, overriding `filename`. Sent as a QUERY param, per Gitea's spec.")]

@op(gitea_write)
def create_issue_attachment(
    owner: str,
    repo: str,
    index: int,
    filename: _AttachmentFilename,
    content: _AttachmentContent,
    name: _AttachmentName = None,
):
    """Attach a file to an issue. Content is sent base64-encoded and decoded here."""
    # build_payload omits an absent query name; the file stays in the multipart part.
    return unwrap_response(
        get_client().upload(
            f"/repos/{owner}/{repo}/issues/{index}/assets",
            "attachment",
            filename,
            _decoded(content),
            params=build_payload(locals(), exclude=("owner", "repo", "index", "filename", "content")),
        )
    )


@op(gitea_write)
def create_issue_comment_attachment(
    owner: str,
    repo: str,
    comment_id: Annotated[int, Field(description="Comment ID (int64) from IssueGetComments — NOT the issue index.")],
    filename: _AttachmentFilename,
    content: _AttachmentContent,
    name: _AttachmentName = None,
):
    """Attach a file to an issue comment. Content is sent base64-encoded and decoded here."""
    # build_payload omits an absent query name; the file stays in the multipart part.
    return unwrap_response(
        get_client().upload(
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}/assets",
            "attachment",
            filename,
            _decoded(content),
            params=build_payload(locals(), exclude=("owner", "repo", "comment_id", "filename", "content")),
        )
    )


# ── Actions / CI ─────────────────────────────────────────────────────────────


def _compiles(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.PatternError as exc:
        raise ValueError(f"not a regular expression: {exc}") from exc
    return pattern


_Regex = Annotated[str, AfterValidator(_compiles)]


def _grep_tail(text: str, filter: str | None, tail: int | None) -> str:
    """Keep the lines matching `filter` (case-insensitive regex), then the last `tail` of them."""
    lines = text.splitlines()
    if filter:
        pat = re.compile(filter, re.IGNORECASE)
        lines = [line for line in lines if pat.search(line)]
    if tail and tail > 0:
        lines = lines[-tail:]
    return "\n".join(lines)

@op(gitea_read)
def get_workflow_job_logs(
    owner: str,
    repo: str,
    job_id: int,
    tail: Annotated[int | None, Field(description="Return only the last N lines of log output. Set to 0 (or null) for the full log.")] = 200,
    filter: Annotated[_Regex | None, Field(description="Case-insensitive Python regex; only matching log lines are kept (e.g. 'error|fail|fatal'). Applied before `tail`.")] = None,
):
    """Get logs for a workflow job.

    tail (default 200): return only the last N lines. Set to 0 for full log.
    filter: regex pattern to grep log lines (e.g. 'error|fail|fatal').
    When both are set, filter is applied first, then tail."""
    text = get_client().get_text(
        f"/repos/{owner}/{repo}/actions/jobs/{job_id}/logs"
    )
    return _grep_tail(text, filter, tail)


_RUN_LOGS_MAX_BYTES = 20 * 2**20


def _too_large(where: str, what: str) -> ToolError:
    return ToolError(
        f"{where}: {what} exceeds the {_RUN_LOGS_MAX_BYTES // 2**20} MiB cap; "
        "read the jobs one by one with GetWorkflowJobLogs"
    )


def _read_run_log_files(archive: bytes, where: str) -> list[tuple[str, str]]:
    """Every file of a run's log archive as (name, text), in archive order.

    Files are read one by one, not by name: Gitea can pack two under the same name.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{where}: the log archive is not a readable zip: {exc}") from exc
    files: list[tuple[str, str]] = []
    unpacked = 0
    with zf:
        for info in zf.infolist():
            chunks: list[bytes] = []
            try:
                with zf.open(info) as f:
                    while chunk := f.read(2**16):
                        unpacked += len(chunk)
                        if unpacked > _RUN_LOGS_MAX_BYTES:
                            raise _too_large(where, "the unpacked log text")
                        chunks.append(chunk)
                text = b"".join(chunks).decode("utf-8")
            except (zipfile.BadZipFile, zlib.error, EOFError, UnicodeDecodeError) as exc:
                raise ValueError(f"{where}: log file {info.filename!r}: {exc}") from exc
            files.append((info.filename, text))
    return files


@op(gitea_read)
def get_workflow_run_logs(
    owner: str,
    repo: str,
    run_id: Annotated[int, Field(description="Internal run ID from GetWorkflowRuns (NOT run_number).")],
    tail: Annotated[int | None, Field(description="Per log file: return only the last N lines. Set to 0 (or null) for whole logs.")] = 100,
    filter: Annotated[_Regex | None, Field(description="Case-insensitive Python regex; per log file, only matching lines are kept (e.g. 'error|fail|fatal'). Applied before `tail`.")] = None,
):
    """Get the logs of a workflow run's latest attempt as text, one item per job log Gitea packs.

    Returns [{file, log}] in archive order. `file` is Gitea's name for the log,
    `{workflow}-{job name}-{task id}.log` with `.`, `-` and characters unsafe in
    file names replaced by `_` and very long names cut, so it does not identify
    the job: read one job's log by its id with GetWorkflowJobLogs. A job
    without a log (never run, or expired) is missing, and so is one whose log
    Gitea fails to open; Gitea answers 404 when no job has a log. The archive
    and the unpacked log text are capped at 20 MiB each; past either cap the
    call fails."""
    where = f"run {run_id} of {owner}/{repo}"
    try:
        archive = get_client().get_bytes_capped(
            f"/repos/{owner}/{repo}/actions/runs/{run_id}/logs", max_bytes=_RUN_LOGS_MAX_BYTES
        )
    except ResponseTooLarge as exc:
        raise _too_large(where, "the log archive") from exc
    return [
        {"file": name, "log": _grep_tail(text, filter, tail)}
        for name, text in _read_run_log_files(archive, where)
    ]


@op(gitea_read)
def download_action_artifact(
    owner: str,
    repo: str,
    artifact_id: Annotated[int, Field(description="Artifact ID from GetArtifacts / GetArtifactsOfRun (NOT the artifact name).")],
):
    """Download an artifact's zip, returned base64-encoded under `zip_base64`.

    Gitea answers this endpoint with a 302 to a short-lived signed URL, which
    may live on a different host (object storage) than the API; the redirect is
    followed and the signature in that URL is what authenticates the second
    hop. An expired artifact still has metadata but no content."""
    data = get_client().download(
        f"/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip"
    )
    return {
        "artifact_id": artifact_id,
        "size_in_bytes": len(data),
        "zip_base64": base64.b64encode(data).decode(),
    }


# ── Organizations ────────────────────────────────────────────────────────────


@op(gitea_write)
def update_org_avatar(
    org: str,
    image: Annotated[str, Field(description="Base64-encoded image file content (PNG/JPEG/GIF) — the bytes of the file, base64-encoded into a string. NOT a URL and NOT a file path; Gitea decodes it server-side.")],
):
    """Set an organization's avatar from a base64-encoded image.

    The image travels as a base64 string inside the JSON body, not as a
    multipart file upload. Returns no body on success."""
    return _call("POST", "/orgs/{org}/avatar", locals())


# ── Admin ────────────────────────────────────────────────────────────────────


@op(gitea_admin_write)
def admin_create_hook(
    config: _HookConfig,
    events: _HookEvents,
    hook_type: _HookType = "gitea",
    active: bool = True,
    name: Annotated[str | None, Field(description="Human-readable label for the hook, shown in site administration. Free text; Gitea generates one when omitted.")] = None,
    branch_filter: Annotated[str | None, Field(description="Glob matched against the pushed branch name — only matching branches deliver (e.g. 'main', 'release/*', '*'). Omitted = every branch.")] = None,
    authorization_header: Annotated[str | None, Field(description="Verbatim value Gitea sends as the request's Authorization header (e.g. 'Bearer abc123'). Omit unless the receiver requires one.")] = None,
):
    """Create a system webhook that fires for every repository (admin only)."""
    return _call("POST", "/admin/hooks", locals(), rename={"hook_type": "type"})


# ── Misc ─────────────────────────────────────────────────────────────────────


@op(gitea_read)
def get_repo_archive(
    owner: str,
    repo: str,
    archive: Annotated[str, Field(description="Archive ref + format, e.g. 'main.tar.gz', 'main.zip', 'v1.2.0.tar.gz', '<commit-sha>.zip'. Extension chooses the format.")],
):
    """Get an archive of a repository. archive should be like 'main.tar.gz' or 'main.zip'."""
    return get_client().get_text(
        f"/repos/{owner}/{repo}/archive/{archive}", follow_redirects=True
    )

@op(gitea_read)
def list_repo_refs(
    owner: str,
    repo: str,
    ref_type: Annotated[Literal["", "heads", "tags"], Field(description="Filter: '' (default) lists all refs, 'heads' lists branches, 'tags' lists tags.")] = "",
):
    """List git references in a repository. ref_type can be empty, 'heads', or 'tags'.

    If there is no such reference, Gitea answers with a 404 error, not with an empty list."""
    client = get_client()
    if ref_type:
        return unwrap_response(client.get(f"/repos/{owner}/{repo}/git/refs/{ref_type}"))
    return unwrap_response(client.get(f"/repos/{owner}/{repo}/git/refs"))
