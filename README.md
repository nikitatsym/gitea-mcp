# gitea-mcp

An MCP server for Gitea: repositories and files, issues and pull requests,
releases, wikis, projects, CI, organizations and the administration of the
instance. It works with a personal access token and has the permissions of that
token. By default it refuses to make public repositories and organizations.

It is tested with the Gitea release in `tests/docker-compose.yml`, not with others.

## Install

1. In Gitea, open **Settings** > **Applications** and generate a token with only
   the permissions that the agent needs. Gitea shows it once.
2. Install [uv](https://docs.astral.sh/uv/).
3. Add the server to the configuration of your MCP client. The
   [setup page](https://nikitatsym.github.io/gitea-mcp/) makes this entry and says
   where the clients keep it:

```json
{
  "mcpServers": {
    "gitea": {
      "command": "uvx",
      "args": ["--python", "3.14", "--refresh", "--extra-index-url", "https://nikitatsym.github.io/gitea-mcp/simple", "gitea-mcp"],
      "env": {
        "GITEA_URL": "https://gitea.example.com",
        "GITEA_TOKEN": "YOUR_API_TOKEN"
      }
    }
  }
}
```

With `--refresh` every start takes the latest release. Keep `--python 3.14`: with an older Python uv
installs an old release and does not say so.

## Configure

| Variable | |
|---|---|
| `GITEA_URL` | Needed. The address of Gitea |
| `GITEA_TOKEN` | Needed. The access token |
| `MCP_BRIEF_MAX` | Lists of issues and pull requests show the `<brief>summary</brief>` of a text in the place of the text, so a new text needs one. This is its limit in characters, 100 by default; with 0 no text needs one |
| `SENTRY_DSN` or `GLITCHTIP_DSN` | Where [crashes](#errors) are reported. Without it they are only logged |

`--allow-public` after `gitea-mcp` in `args` lets the agent make public repositories and
organizations, open existing ones to others, and fork a public repository, because Gitea makes a fork
as public as its source.

`gitea-mcp --http` serves streamable HTTP at `http://127.0.0.1:8000/mcp` (`--host`, `--port`) instead of
stdio. Only programs on this machine can use it, unless `MCP_BEARER_TOKEN` is set: then every request
needs `Authorization: Bearer <token>`, and `--host` may be any address. For access from another machine
use HTTPS, for example from a reverse proxy. The operations with [files](#files) do not work in this mode.

The package has what a [host](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/hosting.md) needs
to serve several instances from one process: `mcp`, `Settings`, `GiteaClient` and `client_var`.

## Use

The operations are in six tools, by the kind of action:

| Tool | What its operations do | Examples |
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

Three inputs turn an operation into an action of another kind, so they have operations of their own:

| Input | Operation | Tool |
|---|---|---|
| `delete` as the `operation` of a file in a commit | `RepoChangeAndDeleteFiles` | `gitea_delete` |
| `force_push` of files, deletions included | `RepoForcePushFiles` | `gitea_execute` |
| `force_merge` | `RepoForceMergePullRequest` | `gitea_admin_write` |

A seventh tool, `gitea_version`, tells the versions of the server and of Gitea.

### Calls

```
gitea_read(operation="help")                                               # the operations, a line each
gitea_read(operation="help", params={"search": "merge"})                   # those that match, with their params
gitea_read(operation="schema", params={"op": "RepoGet"})                   # one operation in full
gitea_read(operation="RepoGet", params={"owner": "alice", "repo": "x"})
gitea_write(operation="IssueCreateIssue", params={"owner": "alice", "repo": "x", "title": "Bug", "body": "<brief>repro</brief>"})
```

Operations and params have Gitea's own names, except where those mislead. An unknown param or a value of a
wrong type is an error.

The server also refuses some calls that Gitea would carry out only in part, and the error says what to pass.
It does not refuse all of them, and Gitea may still answer with success, so read back a change that matters.

To wait for CI, `WorkflowRunsWait` takes a run or a pushed commit. It holds the call until the runs end, for
up to 9 minutes, and returns their jobs with the last lines of the failed logs.

### Lists

A list comes back whole. With `page` it is that page, and `next` has the params of the following one:

```
gitea_read(operation="IssueListLabels", params={"owner": "alice", "repo": "x", "page": 1, "limit": 2})
# {"items": [{...}, {...}], "next": {"owner": "alice", "repo": "x", "page": 2, "limit": 2}}
```

Without `next` the list has ended. Long lists, such as those of issues, commits and CI runs, always come in
pages. Many lists have short rows; `brief` = false returns full ones.

Of a few lists Gitea does not tell the end for certain, and their `schema` says more:
`IssueGetCommentsAndTimeline` can stop early, and with `page` it has a `next` even after the end;
`UserListStarred` and `UserCurrentListStarred` can miss the last repositories.

### Files

Attachments, avatars, files of a repository, archives and artifacts do not pass through the context of the
agent. Over stdio a file is a `file://` URI on the machine of the server:

```
gitea_write(operation="IssueCreateIssueAttachment", params={"owner": "alice", "repo": "x", "index": 7, "attachment": {"file": "file:///home/alice/trace.log"}})
gitea_read(operation="RepoGetRawFileOrLFS", params={"owner": "alice", "repo": "x", "filepath": "logo.png"})
# {"file": "file:///var/tmp/mcp-k3v9/logo.png", "name": "logo.png", "bytes": 5120, "sha256": "..."}
```

A host can pass files [by links](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/files.md) instead.

- These files are streamed, except for avatars and the blobs of `GetBlob`, which Gitea passes as base64
  inside JSON.
- The text of a file in a commit, such as `content` of `RepoCreateFile`, is a plain param.
- The answers of `RepoGetContents` and of the operations that commit files have no content, but Gitea sends
  it, even for a file that is only renamed. The server holds the whole answer in memory, and what it parses
  from it besides. With Gitea's default limits an answer has at most 30 files of 10 MiB each and about
  100 MiB of base64 in all. `RepoGetContentsExt` gets the metadata alone.
- The token goes only to `GITEA_URL`, not to a storage that Gitea redirects to.

### Errors

A refusal says what is wrong: with the params, or an HTTP error of Gitea, or that Gitea does not answer. An
HTTP error of `IssueEditIssue`, `RepoEdit`, `RepoEditPullRequest` or `RepoCreatePullRequest` also says if a
part of the change may have been made. A broken connection does not tell that: read back what you changed.

A crash is a bug, a wrong setup or an answer that the server cannot read. The agent gets the traceback, with
what looks like a credential masked; [more on reports](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/errors.md).

## Development

[docs/development.md](docs/development.md) tells how to check, test and release a change.

### Generated operations

The operations are generated from Gitea's spec:
[how to change one](docs/development.md#generated-operations).

## License

[MIT](LICENSE)
