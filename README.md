# gitea-mcp

MCP server for Gitea, built for autonomous AI agents.

It is built for the Gitea release pinned in `tests/docker-compose.yml`. The gate
checks the operations against every endpoint of that release's Swagger spec.

## Features

- Repositories, issues, pull requests, releases, labels, milestones
- File content management (create, read, update, delete)
- Branches, tags, commits, and status checks
- Actions / CI workflows and artifacts; job logs come back as text, one job or a whole run at a time
- Projects (boards): columns and issue placement for repository, organization and user projects
- [Files](#files) go in and out as files, not as text: attachments, avatars, repository files and LFS objects, archives, artifacts
- **Waiting for CI** - `WorkflowRunsWait` holds one call until the runs of a commit, or one run, end (up to 9 minutes, then call it again), and returns the jobs and the log tails of the failed ones; for a commit that starts no run within a minute it says so
- Organizations, teams, and user management
- Webhooks, deploy keys, notifications, wiki, packages
- Admin endpoints for instance-level operations
- **Meta-tools by kind of action** (`gitea_read` / `gitea_write` / `gitea_execute` / `gitea_delete` / `gitea_admin_read` / `gitea_admin_write`) — agents pick a tool surface by what an operation does, not by the HTTP verb
- `help` lists the operations in a line each; with `params={'search': 'foo'}` it shows the parameters of those that match and names the matches in other groups
- Zero-config install via `uvx`

## Quick Start

Add the following to your MCP client configuration (Claude Desktop, Cursor, Claude Code, etc.).
For Claude Code global config on macOS: `~/.claude.json` → `"mcpServers"`.

```json
{
  "mcpServers": {
    "gitea": {
      "command": "uvx",
      "args": ["--refresh", "--extra-index-url", "https://nikitatsym.github.io/gitea-mcp/simple", "gitea-mcp"],
      "env": {
        "GITEA_URL": "https://gitea.example.com",
        "GITEA_TOKEN": "your-api-token"
      }
    }
  }
}
```

Or use the interactive **[Setup Page](https://nikitatsym.github.io/gitea-mcp/)** to generate the config.

### HTTP

`gitea-mcp --http` serves streamable HTTP at `http://127.0.0.1:8000/mcp` (`--host`, `--port`) instead of stdio, same environment variables. Only programs on this machine can use it, unless `MCP_BEARER_TOKEN` is set: then every request needs `Authorization: Bearer <token>`, and `--host` may be any address. For access from another machine use HTTPS, for example from a reverse proxy. The operations with [files](#files) do not work in this mode, so the files of a repository cannot be read in it.

The package can also be imported: `mcp`, `Settings`, the client class, and `client_var` (a `ContextVar` the host sets per request) let one process serve several instances. Importing it does not turn on [crash reports](#errors): the host calls `mcp_plinth.report_crashes()` itself, once in each process.

## Configuration

| Variable | Required | Description |
|---|---|---|
| `GITEA_URL` | Yes | Base URL of your Gitea instance (e.g. `https://gitea.example.com`) |
| `GITEA_TOKEN` | Yes | Personal access token with appropriate permissions. For `UserCreateToken` self-rotation, must include `write:user` (or `all`) scope. |
| `MCP_GITEA_BRIEF_MAX` | No | Max character length for the `<brief>summary</brief>` tag enforced on issue/PR bodies (default: `100`; `0` disables the requirement) |
| `SENTRY_DSN` or `GLITCHTIP_DSN` | No | DSN of the Sentry or GlitchTip project that gets the [crashes](#errors) of the server. Without it they are only logged |

By default, creating public repos and orgs is blocked — agents must pass `private=true` (a repo) or `visibility="private"` (an org) explicitly, and an edit cannot open one up. `help` with a `search` and `schema` say so. A public repo cannot be forked either, because Gitea makes a fork as public as its source. To allow public repos, add `--allow-public` to the command args:

```json
"args": ["--refresh", "--extra-index-url", "https://nikitatsym.github.io/gitea-mcp/simple", "gitea-mcp", "--allow-public"]
```

## Tool Groups

Operations are exposed through meta-tools, one for each kind of action, dispatched via `operation` + `params`.

| Meta-tool | What its operations do | Examples |
|---|---|---|
| `gitea_read` | Read whatever the token can see, private repositories too; change nothing | `RepoSearch`, `IssueGetIssue`, `RenderMarkdown` |
| `gitea_write` | Create and update | `CreateCurrentUserRepo`, `IssueEditIssue`, `RepoCreatePullRequest` |
| `gitea_execute` | Trigger actions with effects beyond an edit | `RepoMergePullRequest`, `ActionsDispatchWorkflow`, `RepoForcePushFiles` |
| `gitea_delete` | Delete, except for access | `RepoDelete`, `RepoDeleteBranch`, `RepoChangeAndDeleteFiles` |
| `gitea_admin_read` | Read about the whole instance, with an admin's token | `AdminSearchUsers`, `AdminListRepos` |
| `gitea_admin_write` | Manage access at every level, granting and revoking it: tokens, keys, OAuth2 applications, collaborators, teams, blocked users, CI runners, branch and tag protection, git hooks, webhooks, push mirrors, transfers. Administer the instance, with an admin's token | `RepoAddCollaborator`, `RepoCreateHook`, `RepoDeleteKey`, `AdminCreateUser` |

The groups sort operations; they do not confine an agent. What a call may see and change, Gitea decides
by the token, and with `gitea_write` alone an agent can change a CI workflow and so run code of its own.
An agent that has to be limited needs a Gitea user of its own.

Three inputs turn an operation into an action of another kind, so they have operations of their own.
The ordinary operations refuse them and name the other one:

| Input | Operation | Group |
|---|---|---|
| `delete` as the `operation` of a file in a commit | `RepoChangeAndDeleteFiles` | `gitea_delete` |
| `force_push` of files, deletions included | `RepoForcePushFiles` | `gitea_execute` |
| `force_merge` | `RepoForceMergePullRequest` | `gitea_admin_write` |

Each meta-tool takes `operation` (PascalCase op name, or `help` / `schema`) plus `params` (dict):

```
gitea_read(operation="help")                                                # list every op in this group, a line each
gitea_read(operation="help", params={"search": "merge"})                    # show the params of the ops that match; surfaces cross-group hits
gitea_read(operation="schema", params={"op": "RepoGet"})                    # full JSON Schema for one op
gitea_read(operation="RepoGet", params={"owner": "alice", "repo": "x"})     # invoke

gitea_write(operation="IssueCreateIssue", params={"owner": "alice", "repo": "x", "title": "Bug", "body": "<brief>repro</brief>"})
gitea_execute(operation="RepoMergePullRequest", params={"owner": "alice", "repo": "x", "index": 7, "do": "squash"})
```

Params are validated strictly: unknown keys, wrong types (`"5"` is not `5`) and
missing required fields fail the call with field-level detail. If Gitea has an input that the
operation does not take, the error gives the reason.

Gitea answers some calls with success although it has skipped a part of them or erased what they do
not mention. Such a call is refused, and the error says what to pass:

- an input whose omission erases a value is required; `""` or `[]` erases it on purpose. In the same
  way `units_map` of `OrgEditTeam` needs every unit, with `none` for no access;
- a value outside a closed list, such as a webhook event or a unit of a team, is an error;
- so is an empty value that Gitea ignores, and an input that has no effect beside the others, such as
  `internal_tracker` without `has_issues` in `RepoEdit`, or `enable_push_whitelist` without `enable_push`
  in `RepoEditBranchProtection`, even if the rule has `enable_push` on already.

Some omissions the server fills in, where Gitea would do what a caller hardly means: a new webhook is active,
a new deploy key or token may only read.

`help` with a `search` and `schema` show all this. The inputs that only Gitea can judge cost a few
reads before the request:

| Operation | Input | Refused if |
|---|---|---|
| `IssueAddLabel`, `IssueReplaceLabels`, `IssueCreateIssue`, `RepoCreatePullRequest`, `RepoEditPullRequest` | `labels` | the repository and its organization have no such label, or two of them exclude each other |
| `IssueCreateIssue`, `IssueEditIssue`, `RepoEditPullRequest` | `milestone` | the repository has no such milestone |
| `RepoCreatePullRequest` | `reviewers` | the user of the token is among them, or the token may not tell its user: that takes the scope `read:user` |
| `RepoCreatePullRequest`, `RepoCreatePullReviewRequests` | `team_reviewers` | the repository belongs to a user, who has no teams |
| `CreateFork` | `owner`, `repo` | the repository is public, unless the server runs with `--allow-public` |
| `IssueListIssues` | `labels`, `milestones` | the repository has no such label or milestone |
| `RepoEdit` | `default_branch` | there is no such branch, unless the repository is empty |
| `RepoEdit` | `mirror_*`, `enable_prune` | the repository is not a pull mirror |

The operations with access tokens of users, such as `UserCreateToken`, need a password in Gitea. Without
`password` they send `GITEA_TOKEN` in its place, without `username` they ask Gitea whose token it is.

`IssueSearchIssues` searches all repositories, so it looks at the answer instead: if no issue found
has any of the labels or milestones asked for, Gitea has dropped the filter, and the call fails. An
empty answer does not tell whether Gitea knows them.

A list comes back whole, as a plain list; an empty one is `[]`. With `page`, it is that page and the
way to go on:

```
gitea_read(operation="IssueListLabels", params={"owner": "alice", "repo": "x", "page": 1, "limit": 2})
# {"items": [{...}, {...}], "next": {"owner": "alice", "repo": "x", "page": 2, "limit": 2}}
```

`next` is the params that continue the request, filters included. Without it the list has ended.

- Long lists (issues, commits, Actions runs, jobs, tasks and artifacts) always come in pages, by
  default of 20 items.
- An answer that says more than its list, such as that of `GetTree`, keeps its fields and gets `next`
  beside them. `RepoGetCombinedStatusByRef` takes no `page`: its `state` covers all statuses.
- Gitea does not tell for certain where the timeline of an issue and the lists of starred
  repositories end. The descriptions of these operations say what may be missing.
- Lists of repositories, issues, commits, runs and the like have short rows; `brief` = false returns
  full ones. A short row leads to the next call: a commit has its whole SHA, as `WorkflowRunsWait` takes
  it, and in a list of several repositories a row tells its own. `stat`, `files` and `verification` of
  `RepoGetAllCommits` add to the short rows what they ask for.

A redirect is an error that names the new place, for example after a repository was renamed: Gitea
does not carry out a request that it redirects. Only the operations whose endpoint redirects by design
follow it: those that return a [file](#files), and `OrgIsMember`.

An operation is named after Gitea's `operationId`, and its inputs after Gitea's own names, except where
such a name misleads: `UserListOAuth2Applications`, and `content` of a wiki page, which is plain text. An
input of the body that has the name of one in the path starts with `body_`: `IssueCreateIssueBlocking` with
`index` = 1 and `body_index` = 2 makes issue 1 block issue 2. The tool `gitea_version`, outside the groups,
tells the versions of the server and of Gitea.

### Files

The content of these files does not pass through the context of the agent:

| File | Send | Get |
|---|---|---|
| Attachment of an issue | `IssueCreateIssueAttachment` | `IssueDownloadIssueAttachment` |
| Attachment of a comment | `IssueCreateIssueCommentAttachment` | `IssueDownloadIssueCommentAttachment` |
| Attachment of a release | `RepoCreateReleaseAttachment` | `RepoDownloadReleaseAttachment` |
| Avatar, at most 1 MiB | `UserUpdateAvatar`, `OrgUpdateAvatar`, `RepoUpdateAvatar` | |
| File in git or LFS | | `RepoGetRawFileOrLFS` |
| Blob of git, by its SHA alone | | `GetBlob` |
| Archive of a repository | | `RepoGetArchive` |
| Artifact of a workflow run | | `DownloadArtifact` |

Over stdio a file is a `file://` URI on the machine of the server:

```
gitea_write(operation="IssueCreateIssueAttachment", params={"owner": "alice", "repo": "x", "index": 7, "attachment": {"file": "file:///home/alice/trace.log"}})
gitea_read(operation="RepoGetRawFileOrLFS", params={"owner": "alice", "repo": "x", "filepath": "logo.png"})
# {"file": "file:///var/tmp/mcp-k3v9/logo.png", "name": "logo.png", "bytes": 5120, "sha256": "..."}
```

A host behind a gateway passes files by links, if it [says where they are](https://github.com/nikitatsym/mcp-plinth#hosting-files).
`help` with a `search` and `schema` tell what to pass in either case.

- What the other operations answer about files of a repository, after a commit too, is without their
  content. The `sha` is there: a change of a file needs it.
- The files of the table are streamed, so their size does not matter for the memory of the server. An
  avatar and a blob are the exceptions, which Gitea passes only as base64 inside JSON; it gives out a
  blob of at most 10 MiB by default.
- In the same way Gitea sends the content of files with the answers of `RepoGetContents` and of the
  operations that commit files, even if a commit only renames them. The server holds such an answer in
  memory until it has dropped the content: by default at most 10 MiB of each file, of 30 files and about
  100 MiB in all. `RepoGetContentsExt` has the same metadata without the content.
- The token goes only to `GITEA_URL`. A storage that Gitea redirects to gets the request without it,
  and an attachment is fetched from `GITEA_URL` even if its `browser_download_url` names another host.
- If Gitea or its storage refuses, answers with a page or breaks off, the call fails and leaves no file.

### Errors

A call that fails is refused or crashes:

- A refusal is a message that says what is wrong: with the params, or an HTTP error of Gitea, or that
  Gitea does not answer. After an HTTP error `IssueEditIssue`, `RepoEditPullRequest` or `RepoEdit` may
  have made a part of the change already, and `RepoCreatePullRequest` may have opened the pull request;
  the message says so.
- A crash is a bug, a wrong setup or an answer of Gitea that the server cannot read. The agent gets
  the traceback, without credentials. The log has it too, and so has GlitchTip or Sentry if a DSN is
  set: at most one event a minute for each operation and type of error.

If the server cannot start, it only prints the traceback.

## Creating a Gitea API Token

1. Log in to your Gitea instance.
2. Go to **Settings** > **Applications**.
3. Under *Manage Access Tokens*, enter a token name (e.g. `mcp-server`).
4. Select the permissions your agent needs (read/write on repos, issues, etc.): the server shows and changes whatever the token allows.
5. Click **Generate Token** and copy the value immediately -- it is shown only once.

## Development

`dev.py` is the single gate entry point (dev-script contract): `lint`
(ruff + mypy + tackbox), `e2e` (boots the dockerized Gitea, runs the integration
suite), `test` (unit + e2e), `check` (lint + test). Pre-commit and CI both
run `./dev.py check` — install the hook once per clone with
`python dev.py hook`, which points `core.hooksPath` at the tracked
`.githooks/`.

### Generated operations

`./dev.py generate` builds the operations in `src/gitea_mcp/generated/` from
three files in `codegen/`:

- `swagger.v1.json` - the spec of the pinned Gitea image;
- `amendments.toml` - where the spec is wrong or silent: required inputs, closed lists, rules between
  inputs, with the reasons;
- `operations.toml` - which operations exist, their groups, and the inputs and endpoints that are closed,
  with the reasons.

A form of the spec that the generator does not know stops it with the name of the place. The tests read
the spec with code of their own, `tests/spec.py`, and stop in the same way. Every endpoint needs an entry in
`operations.toml`.

Code of single operations is in `hooks.py`, the checks that ask Gitea first in `lookups.py`, the work on CI logs in
`logs.py`. Only `WorkflowRunsWait` is written by hand, in `waits.py`: it has no endpoint of its own. In the tests every
request that the server sends to the API, those of this code too, has to be one that the spec declares.

To move to another Gitea release, change the image in `tests/docker-compose.yml`
and run `./dev.py spec`: it copies the spec from the image and generates again.

### Docker

npm scripts cover the docker lifecycle around the gate:

```bash
# unit tests (no docker, fast)
npm test

# bring up Gitea container + bootstrap admin user + write tests/.env
npm run gitea:up

# run integration tests against the live container
npm run test:integration

# tear down
npm run gitea:down

# one-shot: up + integration + down (exits with the pytest status code)
npm run test:integration:full
```

`npm run gitea:bootstrap` is idempotent — re-running against an already-bootstrapped instance no-ops if `tests/.env` carries a still-valid token, otherwise deletes the named token and creates a fresh one. The bootstrap script (`scripts/bootstrap.py`) is also runnable directly via `uv run python scripts/bootstrap.py`.

`tests/.env` schema:

```
GITEA_URL=http://localhost:3000
GITEA_TOKEN=<sha1>
GITEA_ADMIN_USER=testadmin
GITEA_ADMIN_PASSWORD=testadmin1234
```

Integration tests use `@pytest.mark.integration` and are deselected by `npm test`.
They create and delete data, so they take the address and the token only from
`tests/.env` and ignore `GITEA_URL` and `GITEA_TOKEN` in the environment. Without
the file the run fails rather than silently skipping them.

## License

[MIT](LICENSE)
