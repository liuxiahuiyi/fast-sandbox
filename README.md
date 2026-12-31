# fast-sandbox

A lightweight, process-isolated agent sandbox and remote file management MCP server built on
[bubblewrap](https://github.com/containers/bubblewrap).

**Status: pre-alpha.** The file tools, authentication and web UI are covered by tests. The
sandbox itself has not yet been exercised end to end on Linux.

## Features

- MCP over Streamable HTTP: `ls`, `read_file`, `write_file`, `edit_file`, `delete`, `glob`,
  `grep`, `execute`, and `upload`/`download` between your machine and the sandbox. Disable the built-in file tools of your agent framework to use them.
- Projects: one file tree per user and project; `execute` sees it as `/`. A user's HOME is the
  same in all projects.
- Each project has a read-only shared directory and shared
  [Agent Skills](https://agentskills.io); shared HOME entries are seen by everyone.
- Access tokens for personal agents, short-lived signed JWTs for agent platforms.
- Web UI and HTTP API to browse, upload files or folders, download (folders as zip) and delete; create and join
  projects; project administrators manage members and shared content; users manage access tokens.

## Quick start

Requires Linux for `execute` (bubblewrap), and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
cp deploy/config.example.toml config.toml   # data goes to /tmp/fast-sandbox; change for real use
uv run fast-sandbox check-env --config config.toml
uv run fast-sandbox project create --config config.toml demo --user alice
uv run fast-sandbox token --config config.toml --user alice --scope sandbox:files.read \
    --scope sandbox:files.write --scope sandbox:execute
uv run fast-sandbox serve --config config.toml
```

```sh
claude mcp add --transport http sandbox http://127.0.0.1:8443/mcp \
    --header "Authorization: Bearer fsb_..." --header "X-Project: demo"
```

Setup for Codex, OpenCode and Trae CLI is in
[MCP interface](docs/MCP.md#client-setup); the web UI shows it with your token and project filled in.

## Documentation

- [MCP interface](docs/MCP.md) and [HTTP API](docs/API.md)
- [Deployment](docs/DEPLOYMENT.md)
- [Design](docs/DESIGN.md) (Chinese)
- [Contributing](CONTRIBUTING.md) and [security policy](SECURITY.md)
