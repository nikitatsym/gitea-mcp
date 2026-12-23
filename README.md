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
- **Waiting for CI** - `WorkflowRunsWait` holds one call until the runs of a commit, or one run, end (up to 9 minutes, then call it again), and returns the jobs and the log tails of the failed ones; for a commit that starts no run within a minute it says so
- Organizations, teams, and user management
- Webhooks, deploy keys, notifications, wiki, packages
- Admin endpoints for instance-level operations
- **Risk-graded meta-tools** (`gitea_read` / `gitea_write` / `gitea_execute` / `gitea_delete` / `gitea_admin_read` / `gitea_admin_write`) — agents pick a tool surface by the kind of side effect, not the HTTP verb
- Per-param help with `operation='help' params={'search': 'foo'}` for substring filtering and cross-group hints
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

`gitea-mcp --http` serves streamable HTTP at `http://127.0.0.1:8000/mcp` (`--host`, `--port`) instead of stdio, same environment variables. No authentication: put a gateway in front.

The package can also be imported: `mcp`, `Settings`, the client class, and `client_var` (a `ContextVar` the host sets per request) let one process serve several instances.

## Configuration

| Variable | Required | Description |
|---|---|---|
| `GITEA_URL` | Yes | Base URL of your Gitea instance (e.g. `https://gitea.example.com`) |
| `GITEA_TOKEN` | Yes | Personal access token with appropriate permissions. For `CreateUserAccessToken` self-rotation, must include `write:user` (or `all`) scope. |
| `MCP_GITEA_BRIEF_MAX` | No | Max character length for the `<brief>summary</brief>` tag enforced on issue/PR bodies (default: `100`; `0` disables the requirement) |

By default, creating public repos and orgs is blocked — agents must pass `private=true` explicitly. To allow public repos, add `--allow-public` to the command args:

```json
"args": ["--refresh", "--extra-index-url", "https://nikitatsym.github.io/gitea-mcp/simple", "gitea-mcp", "--allow-public"]
```

## Tool Groups

Operations are exposed through risk-graded meta-tools — one tool surface per scope, dispatched via `operation` + `params`.

| Meta-tool | Scope | Examples |
|---|---|---|
| `gitea_read` | GET, safe / read-only | `RepoSearch`, `GetIssue`, `IssueListIssues` |
| `gitea_write` | Create + update (POST/PUT/PATCH) | `CreateRepo`, `EditIssue`, `RepoCreatePullRequest` |
| `gitea_execute` | Action triggers with real-world side effects | `MergePullRequest`, `DispatchWorkflow` |
| `gitea_delete` | Destructive DELETE | `DeleteRepo`, `DeleteBranch` |
| `gitea_admin_read` | Admin-scope GET | `AdminSearchUsers`, `AdminListRepos` |
| `gitea_admin_write` | Admin-scope writes + admin actions | `AdminCreateUser`, `AdminRunCronJob` |

Each meta-tool takes `operation` (PascalCase op name, or `help` / `schema`) plus `params` (dict):

```
gitea_read(operation="help")                                                # list every op in this group
gitea_read(operation="help", params={"search": "merge"})                    # filter by substring; surfaces cross-group hits
gitea_read(operation="schema", params={"op": "GetRepo"})                    # full JSON Schema for one op
gitea_read(operation="GetRepo", params={"owner": "alice", "repo": "x"})     # invoke

gitea_write(operation="CreateIssue", params={"owner": "alice", "repo": "x", "title": "Bug", "body": "<brief>repro</brief>"})
gitea_execute(operation="MergePullRequest", params={"owner": "alice", "repo": "x", "index": 7, "merge_type": "squash"})
```

Params are validated strictly: unknown keys, wrong types (`"5"` is not `5`) and
missing required fields fail the call with field-level detail.

A list operation with `page` and `limit` returns every page, or only the given `page`.
`IssueListIssues` and `GetWorkflowRuns` always return one page, by default the first 20 items.

## Creating a Gitea API Token

1. Log in to your Gitea instance.
2. Go to **Settings** > **Applications**.
3. Under *Manage Access Tokens*, enter a token name (e.g. `mcp-server`).
4. Select the permissions your agent needs (read/write on repos, issues, etc.).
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
- `amendments.toml` - where the spec is wrong or silent, with the reasons;
- `operations.toml` - which operations exist, their groups and closed inputs.

Code of single operations is in `hooks.py`. An endpoint without an entry in
`operations.toml` is served by a function in `tools.py`.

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
