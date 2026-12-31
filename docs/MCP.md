# MCP interface

## Connecting

- Endpoint: `<public_url>/mcp`, Streamable HTTP, stateless.
- Every request needs `Authorization: Bearer <token>`: an access token (`fsb_...`) or a JWT
  signed by the configured agent platform. A missing or invalid credential returns HTTP 401.
- Every request needs `X-Project: <project>`. Without it the request returns HTTP 400; a project
  that does not exist or that you may not use returns 404. In a project with `auto_join`, the first
  request makes you a member.
- The user comes from the credential and the project from the header. No tool takes a user or
  project argument.
- A development server with `auth.disabled = true` needs no `Authorization` header; `X-Project` is
  still required.

### Client setup

The web UI shows these with your address and token filled in right after you create a token.
Replace `https://sandbox.example.com/mcp`, `fsb_...` and the project name `demo` below. Files that contain the token are
secrets: keep them in your user directory, not in a repository.

**Claude Code**

```sh
claude mcp add --transport http sandbox https://sandbox.example.com/mcp \
    --header "Authorization: Bearer fsb_..." --header "X-Project: demo"
```

**Codex**, in `~/.codex/config.toml`:

```toml
[mcp_servers.sandbox]
url = "https://sandbox.example.com/mcp"
http_headers = { Authorization = "Bearer fsb_...", X-Project = "demo" }
```

**OpenCode** (the header is written `KEY=VALUE`, with `=`):

```sh
opencode mcp add sandbox --url https://sandbox.example.com/mcp \
    --header "Authorization=Bearer fsb_..." --header "X-Project=demo"
```

Or in `~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "sandbox": {
      "type": "remote",
      "url": "https://sandbox.example.com/mcp",
      "oauth": false,
      "headers": {"Authorization": "Bearer fsb_...", "X-Project": "demo"}
    }
  }
}
```

**Trae CLI**

```sh
trae-cli mcp add-json sandbox '{"type":"http","url":"https://sandbox.example.com/mcp","headers":{"Authorization":"Bearer fsb_...","X-Project":"demo"}}'
```

### Platform tokens

A platform JWT needs `iss` = `auth.platform_issuer`, `aud` = `<public_url>/mcp` (an array is fine),
a user claim named by `auth.platform_user_claim` (default `sub`), and an RS256 or ES256 signature.
`exp` may be at most `auth.platform_max_lifetime` seconds ahead (default 300). `scope` is read from
the token, or `auth.platform_default_scopes` is used when it is absent. The calling agent is
read for the audit log from `auth.platform_actor_claim` (default `act`, RFC 8693). When a platform is configured, `/mcp` publishes protected resource metadata
(RFC 9728) and names it in the `WWW-Authenticate` header of a 401.

For a platform whose tokens last a day, carry no `scope` and name the person in `sender_sub`:

```toml
[auth]
platform_issuer = "https://idp.example.com"
platform_jwks = "https://idp.example.com/.well-known/jwks"   # jwks_uri of the issuer
platform_user_claim = ["sender_sub", "sub"]   # the person; unattended agents only have sub
platform_actor_claim = "sub"                  # the agent, kept in the audit log
platform_max_lifetime = 86400
platform_default_scopes = ["sandbox:files.read", "sandbox:files.write", "sandbox:execute"]
```

## Priority over local tools

The server instructions and every tool description ask the agent to use these tools instead of
its built-in ones. This is a request to the model, not a guarantee. To make sure the sandbox is
used, disable the built-in tools of your client. In Claude Code, add to the project's `.claude/settings.json`:

```json
{"permissions": {"deny": ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]}}
```

With deepagents, turn off its filesystem tools; the names are the same.

An agent following these descriptions works on the sandbox's files, not on local ones. Do not
install the server in an agent that should edit a local project.

## Scopes

| Scope | Tools |
|---|---|
| `sandbox:files.read` | `ls`, `read_file`, `glob`, `grep`, `download` |
| `sandbox:files.write` | `write_file`, `edit_file`, `delete`, `upload` |
| `sandbox:execute` | `execute` |

## Paths

Paths have at most 128 levels and names at most 255 bytes.

All paths are rooted at your own tree in the project; `execute` sees the same tree as `/`. Your HOME
is the same in all your projects. `..` and symbolic
links are rejected by the file tools. `/shared`, shared skills and shared HOME entries are
read-only to every tool; administrators change them on the web page or with the
[HTTP API](API.md).
System directories are visible inside `execute` only.

## Tools

| Tool | Arguments (default) | Result |
|---|---|---|
| `ls` | `path` | JSON array of `{path, type, size, modified_at, read_only}`. Directory paths end with `/`. At most 5000 entries, with a note when cut. |
| `read_file` | `file_path`, `offset` (0), `limit` (1000) | Lines with line numbers. Binary and empty files return a short notice. Lines over 2000 characters and output over 100,000 characters are truncated, with a note. |
| `write_file` | `file_path`, `content` | Creates or overwrites; creates missing parent directories. At most `limits.read_mb`. |
| `edit_file` | `file_path`, `old_string`, `new_string`, `replace_all` (false) | Exact replacement. `old_string` must be unique unless `replace_all`. |
| `delete` | `file_path` | Deletes a file, or a directory with its contents. |
| `glob` | `pattern`, `path` (`/`) | JSON array of paths. `*` stays in one directory, `**` spans them, `{a,b}` works. At most 5000 results, 10 seconds. |
| `grep` | `pattern`, `path`, `glob`, `output_mode` (`files_with_matches`), `ignore_case` (false) | Literal string search. `output_mode`: `files_with_matches`, `content`, `count`. At most 1000 matches, 10 seconds. |
| `execute` | `command`, `timeout` (server setting, max 600), `cwd` (`/`) | `{exit_code, stdout, stderr, truncated, timed_out, duration_ms}` |
| `upload` | `source` (local), `destination` (sandbox directory) | A shell command to run locally. |
| `download` | `source` (sandbox), `destination` (local directory) | A shell command to run locally. |

`execute` runs `/bin/sh -c` in a new sandbox for every call; only files persist. `stdout` and
`stderr` are each cut at 1 MiB. A timeout gives `exit_code` 124. Without bubblewrap on the
server it fails with `EXEC_FAILED`. A command is
cancelled when its client disconnects. `glob` and `grep` skip directories that cannot be read and
report the result as truncated. `grep` does not search files larger than `limits.read_mb`: the
result is then marked truncated, and naming such a file gives `TOO_LARGE`; use `execute`.

## Moving files

The server cannot reach your machine, so `upload` and `download` transfer nothing themselves. Each
returns a shell command that the agent runs with its local shell tool; the content goes directly
between that command and the server, never through the model. The item keeps its name in the
destination directory, and may be a file or a folder.

- The command posts to the MCP address (`<public_url>/mcp?transfer=...`) with a Bearer credential
  and `X-Project`, like an MCP request, so a gateway that lets MCP through lets it through, as long
  as the gateway does not check the credential itself.
- The credential is made for that one command: it works once, within 5 minutes, for that operation
  only. Your access token is not in the command. It is checked again when the command runs, so
  revoking it or losing a role stops the transfer.
- It needs `sh` and `curl` (macOS or Linux), and `zip` or `unzip` for folders.
- `upload` writes your own tree and HOME only. Shared content (`/shared`, shared skills, shared
  HOME entries) is read-only to every tool, also for administrators: an agent acting wrongly must
  not affect other users. Change it on the web page or with the [HTTP API](API.md).
- A file of the same name is overwritten, and a folder of the same name is replaced as a whole:
  what it held before and you did not upload is gone. Symbolic links in an uploaded folder are left
  out; `__MACOSX/` and `.DS_Store` are skipped by the server, `.git/` is kept. If any file cannot be read,
  nothing is uploaded.
- Downloading never overwrites: an existing local file or folder of that name makes it fail.
- Uploads are limited to `limits.upload_mb`, folders to 20,000 entries. At most four of your uploads
  are received at a time (more wait up to 60 seconds), and one that stops arriving for 60 seconds is
  given up. Folder downloads have the limits of the [HTTP download](API.md).

## Skills

Create a skill by writing `/skills/<name>/SKILL.md` first; its frontmatter needs `name`
(equal to the directory) and `description`. Then add files under `scripts/`, `references/` or
`assets/`. Files in `scripts/` become executable. `/skills` is read-only inside `execute`.

## Errors

A failed tool call has `isError: true`. The text contains JSON after a prefix:

```
Error executing tool read_file: {"error": "NOT_FOUND", "message": "no such file or directory"}
```

Codes: `NOT_FOUND`, `PATH_ESCAPE`, `IS_DIRECTORY`, `NOT_DIRECTORY`, `ALREADY_EXISTS`,
`TOO_LARGE`, `EDIT_AMBIGUOUS`, `EDIT_NOT_FOUND`, `READ_ONLY`, `PROTECTED`, `INVALID_NAME`,
`INVALID_ARGUMENT`, `SKILL_INVALID`, `SKILL_LAYOUT`, `QUOTA_EXCEEDED`, `EXEC_FAILED`,
`FORBIDDEN`. Invalid argument types are reported by the MCP library without this JSON.

A request holds at most 100,000 JSON values, and only `write_file` and `edit_file` may exceed 1 MiB.
Such large requests are limited to two at a time per user and four being processed in all; one that
waits more than 10 seconds gets `QUOTA_EXCEEDED`. The body must arrive within 60 seconds of passing
1 MiB.
