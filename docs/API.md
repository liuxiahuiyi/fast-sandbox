# HTTP API

For the web UI and for scripts. The agent tools are on [`/mcp`](MCP.md).

## Authentication

File endpoints accept either credential:

- `Authorization: Bearer <token>`: an access token or platform JWT. Its scopes apply, and no
  CSRF token is needed.
- The browser session cookie `fs_session`.

Access token management (`/api/v1/tokens...`), project and member management, shadowed content and
`logout` accept the session cookie only.

A session is created by the configured login:

- `login = "oidc"`: open `/home/login`; the provider redirects to `/home/callback`. Register
  `<public_url>/home/callback` as the redirect URI.
- `login = "proxy-jwt"` or a plugin: `GET /api/v1/me` creates the session from the proxy header.

With a session cookie, every `POST`, `PUT`, `PATCH` and `DELETE` also needs:

- `Origin`: the scheme and host of `server.public_url`
- `X-CSRF-Token`: `csrf_token` from `GET /api/v1/me`

Sessions last one hour. When the proxy header names another user than the session, `GET /api/v1/me`
replaces the session. `/home/login` redirects to `/home` when the login is not redirect-based.

With `auth.disabled = true` no session, `Origin` or CSRF token is needed (see
[Deployment](DEPLOYMENT.md#running-without-authentication)).

## Projects and paths

Files belong to a project. File and folder endpoints are below `/api/v1/projects/{project}`; in
the sections that follow, `...` stands for that prefix. A project that does not exist and one you
may not use both return `404 NOT_FOUND`.

Paths are virtual and rooted at your root in the project, for example `/work/a.txt`. `..` is
rejected. A path has at most 128 levels. System directories (`/usr`, `/etc`, ...) do not exist in this API. `/shared`, shared
skills and shared HOME entries are read-only. URL-encode query parameters.

## Errors

```json
{"error": "NOT_FOUND", "message": "no such file or directory"}
```

| Status | `error` |
|---|---|
| 400 | `PATH_ESCAPE`, `INVALID_NAME`, `INVALID_ARGUMENT`, `IS_DIRECTORY`, `NOT_DIRECTORY`, `EDIT_AMBIGUOUS`, `EDIT_NOT_FOUND`, `SKILL_INVALID`, `SKILL_LAYOUT` |
| 401 | `UNAUTHENTICATED` |
| 403 | `FORBIDDEN`, `READ_ONLY`, `PROTECTED` |
| 404 | `NOT_FOUND` |
| 409 | `ALREADY_EXISTS`, `CONFLICT` |
| 413 | `TOO_LARGE` |
| 507 | `QUOTA_EXCEEDED` |

Body limits apply to the bytes received, whatever `Content-Length` says. JSON bodies are limited
to 64 KiB (`413 TOO_LARGE`). A directory that cannot be read makes writes fail with
`507 QUOTA_EXCEEDED` because storage use is unknown; delete it or restore its permissions.

## Session

### `GET /api/v1/me`

`system_admin` is true for users in `auth.admins`.

```json
{"username": "alice", "tenant": "alice", "system_admin": false, "home": "/home/fast-sandbox",
 "csrf_token": "...",
 "upload_max_bytes": 104857600, "read_max_bytes": 10485760, "mcp_url": "https://sandbox.example.com/mcp", "token_never_allowed": false}
```

### `POST /api/v1/logout`

Ends the session. Returns `{}`.

## Projects

| Endpoint | Who | Purpose |
|---|---|---|
| `GET /api/v1/projects` | session or Bearer | Projects you have a role in; system administrators see all |
| `POST /api/v1/projects` | system admin, session | Create. Body `{"name": "demo", "auto_join": true}` |
| `GET /api/v1/projects/{project}` | member | The project and your role |
| `POST /api/v1/projects/{project}/join` | session | Join a project with `auto_join` |
| `PATCH /api/v1/projects/{project}` | project admin | Body `{"auto_join": false}` |
| `DELETE /api/v1/projects/{project}` | project admin | Delete with all files; `409` while the project is in use |
| `GET /api/v1/projects/{project}/members` | project admin | `{"members": [{"username": "bob", "role": "member"}]}` |
| `PUT /api/v1/projects/{project}/members/{username}` | project admin | Body `{"role": "admin"}`: `admin` or `member` |
| `DELETE /api/v1/projects/{project}/members/{username}` | project admin | Remove a member |

```json
{"projects": [{"name": "demo", "role": "admin", "auto_join": true}]}
```

- Names match `^[a-z][a-z0-9_-]{0,62}$` and cannot be changed. An existing name returns `409`.
  Only system administrators (`auth.admins`) may create projects; others get `403`. Each may
  create `limits.projects_per_user`.
- The creator is a project administrator. System administrators may do everything a project
  administrator may, in every project.
- With `auto_join`, a user without a role becomes a member on first use of the project through
  the API or MCP, including one who was removed: turn `auto_join` off to keep them out.
- The last project administrator cannot be demoted or removed (`409`).
- Deleting removes every file of the project and cannot be undone. The name can be used again and
  starts empty. If the server still holds files of an unrecorded project of that name, creating it
  returns `409` until the operator removes them.

## Files

### `GET .../list?path=/`

```json
{"entries": [{"name": "a.txt", "path": "/a.txt", "type": "file", "size": 12,
              "modified_at": 1790000000, "read_only": false, "problem": null}]}
```

`type` is `file`, `dir`, `symlink` or `other`. For `path=/skills`, `problem` says why a skill
is not usable.

At most 5000 entries are returned; `truncated` is `true` when there are more.

### `GET .../stat?path=/a.txt`

Returns `path`, `type`, `size`, `modified_at` and `read_only`.

### `GET .../read?path=/a.txt&offset=0&limit=2000`

`offset` is the number of lines to skip; `limit` is at least 1.

```json
{"text": "line 1\nline 2", "first_line": 1, "total_lines": 2, "binary": false, "size": 14}
```

Files larger than `limits.read_mb` return `TOO_LARGE`; use download.

### `GET .../content?path=/a.txt`

The exact text of a UTF-8 file up to `limits.read_mb`, for editing.

```json
{"text": "line 1\r\nline 2\n", "version": "<sha256 of the file>"}
```

### `PUT .../content?path=/a.txt&version=<version>&scope=personal`

Replaces an existing text file with the request body (UTF-8, at most `limits.read_mb`, with a
`Content-Length` header). Returns `size` and the new `version`. If the file was changed or
removed since it was read, it returns `409 CONFLICT` and writes nothing. A command running in a
sandbox at the same moment is not covered by this check.

`scope=shared` saves a shared file: `/shared` or `/skills` for a project or system administrator,
the shared HOME for a system administrator. `SKILL.md` is validated and the file counts towards
`limits.shared_mb`.

### `GET .../raw?path=/a.png`

Image bytes for inline display (`png`, `jpg`, `jpeg`, `gif`, `webp` only).

### `GET .../download?path=/a.txt`

The file as an attachment.

For a folder the answer is a zip archive with the folder at its top, holding what you would
see in it. Symbolic links and special files are left out. The files may be at most
`limits.upload_mb` before compression (`413`), with at most 10,000 files and folders. At most two
of your folder downloads can be unfinished at a time (`507`). The download is refused (`403`) if
a folder in it cannot be read, and with `409` if it is replaced while being packed and a retry
still misses files. Files added or removed meanwhile may or may not be included.

### `POST .../upload?path=/dir&overwrite=false&scope=personal`

`multipart/form-data` with one file in the field `file`. A `Content-Length` header is
required. The file name is taken from the part. Returns `201` with `path` and `size`. An
existing file returns `409` unless `overwrite=true`. Maximum size: `limits.upload_mb`.

`scope=shared` puts the file into shared content instead of your own tree: `/shared` or `/skills`
for a project or system administrator, the shared HOME for a system administrator. The skill rules
are those of your own skills, so a file directly in `/skills` or in a skill folder (other than
`SKILL.md`) is refused, and files can be added to a skill only once it has a `SKILL.md`. It counts
towards `limits.shared_mb`.

### `POST .../dirs`

Body `{"path": "/a/b", "parents": false, "scope": "personal"}`. Returns `201`. `scope=shared` creates
the folder in shared content, with the rights of a shared upload. In `/skills`, only
`scripts/`, `references/`, `assets/` and folders below them, in a skill that has its `SKILL.md`.

## Folders

### `POST .../tree?scope=personal&path=/dir`

Uploads a folder as `Content-Type: application/zip`, with a `Content-Length` header. The zip
holds exactly one folder, which becomes a subfolder of `path`.

```sh
(cd repo/tools && zip -r ../../skill.zip my-skill)
curl -X POST "$URL/api/v1/projects/demo/tree?path=/skills" -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/zip" --data-binary @skill.zip     # -> /skills/my-skill/
```

- An existing folder of that name is replaced as a whole, atomically. On any error it is left
  unchanged. Missing parents are created.
- If a running command creates the name again while the folder is being replaced, the upload returns
  `409` and the previous folder is kept as `<name>.original-<id>`.
- `__MACOSX/` and `.DS_Store` are skipped; `.git/` is kept, so that replacing a repository does not
  lose its history. Symbolic links, absolute paths and `..`
  are refused.
- The archive and the unpacked content are each limited to `limits.upload_mb`, with at most
  20,000 entries. Entries must be stored or deflated; other compression methods are refused.
- Every upload, of a file or a folder, is given up when nothing arrives for 60 seconds, or when
  after the first 60 seconds it averages less than 16 KiB/s. At most four of your uploads run at a
  time; more wait up to 60 seconds.
- Below `/skills` the Agent Skills rules apply; `scripts/` files become executable.

Returns `201` with `path`, `files` and `size`.

`scope=shared` writes content that other users see. A project's shared directory and skills need
a project or system administrator; the shared HOME needs a system administrator (`auth.admins`).
Platform JWTs never qualify.

| `path` | Writes to |
|---|---|
| `/shared/...` | the project's shared directory |
| `/skills`, `/skills/<name>/...` | the project's shared skills |
| HOME (`home` from `/api/v1/me`) or below | shared HOME entries, **seen in every project** |

Into HOME itself the zip may also hold a single file, such as `.npmrc`. A deeper path needs an
existing entry. Shared HOME content is stored readable by the service user only. A project's shared
directory and skills together are limited to `limits.shared_mb` (`507 QUOTA_EXCEEDED`).

### `DELETE .../tree?path=/a`

Deletes a file, or a folder with its contents. What the path shows decides: your own content,
or shared content, which only the administrators named above can delete (others get `403 READ_ONLY`).
Returns `{"path": "/a", "removed": "personal"}` or `"shared"`. `/`, `/skills`, `/tmp`,
`/shared`, HOME and its parents are `PROTECTED`.

## Shadowed content

Personal content with the same name as shared content (`/skills/<name>` or a HOME entry) is not
visible anywhere else. Creating such a name while the shared one exists returns `403 READ_ONLY`;
this happens only when an administrator publishes the name later. Session cookie only.

### `GET .../shadowed`

```json
{"entries": [{"path": "/skills/review", "type": "dir", "size": 4096, "modified_at": 1790000000}]}
```

### `DELETE .../shadowed?path=/skills/review`

Deletes your own copy only. Returns `409` while one of your commands is running.

## Access tokens

Tokens belong to you, not to a project.

### `GET /api/v1/tokens`

```json
{"tokens": [{"id": "...", "name": "laptop", "scopes": ["sandbox:files.read"],
             "created_at": 1790000000, "expires_at": 1797776000,
             "revoked_at": null, "last_used_at": null}]}
```

### `POST /api/v1/tokens`

Body `{"name": "laptop", "scopes": ["sandbox:files.read"], "expires_days": 90}`. Scopes:
`sandbox:files.read`, `sandbox:files.write`, `sandbox:execute`. Expiry: 1 to 365 days, or `null`
for a token that never expires (`never_expires` is then `true`), which is refused unless
`auth.pat_allow_never` is set. At most
20 active tokens per user. Revoked and expired tokens stay listed for 30 days, at most 100 of them;
older ones are deleted when a token is created. Returns `201` with the token fields and `secret`, which is shown
only once.

### `POST /api/v1/tokens/{id}/revoke`

Returns `{}`. Another user's token returns `404`.

## Other

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Returns `ok`. No authentication. |
| `GET /home` | Web UI. |

With `ui.enabled = false` only `/mcp` and `/healthz` exist.
