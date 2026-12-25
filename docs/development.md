# Development

Part of [gitea-mcp](../README.md). It needs uv, Docker and, for the npm scripts, npm.

## Checks

`./dev.py check` is what CI runs: `lint` (ruff, mypy, tackbox) and `test` (the unit tests and those on a
real Gitea). `./dev.py hook` makes it the pre-commit hook of the clone.

| | |
|---|---|
| `npm test` | the unit tests alone, without Docker |
| `npm run gitea:up` | start the test Gitea and write its address and credentials to `tests/.env` |
| `npm run test:integration` | all tests marked `integration`, on the running Gitea |
| `npm run gitea:down` | remove the container and its data |
| `npm run test:integration:full` | the last three in a row |

`./dev.py check` starts Gitea itself and leaves it running for the next time. To test on a fresh one, run
`npm run gitea:down` before.

The integration tests create and delete data, so they take the address and the token only from `tests/.env`
and ignore `GITEA_URL` and `GITEA_TOKEN` in the environment.

## Generated operations

`./dev.py generate` builds the operations in `src/gitea_mcp/generated/` from three files in `codegen/`:

- `swagger.v1.json` - the spec of the pinned Gitea image;
- `amendments.toml` - where the spec is wrong or silent: required inputs, closed lists, rules between
  inputs, with the reasons;
- `operations.toml` - which operations exist, their groups, and the inputs and endpoints that are closed,
  with the reasons. Every endpoint needs an entry.

A form of the spec that the generator does not know stops it with the name of the place. The tests read the
spec with code of their own, `tests/spec.py`, and stop in the same way.

Code of single operations is in `hooks.py`, the checks that ask Gitea first in `lookups.py`, the work on CI
logs in `logs.py`. Only `WorkflowRunsWait` is written by hand, in `waits.py`: it has no endpoint of its own.
In the tests every request that the server sends to the API has to be one that the spec declares.

To move to another Gitea release, change the image in `tests/docker-compose.yml` and run `./dev.py spec`: it
copies the spec from the image and generates again.

## Releases

A push to `main` that passes the checks is released at once: CI raises the last number of the version, makes
the GitHub release and publishes the package index and the setup page.
