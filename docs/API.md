# HTTP API

For the web UI and for scripts. The agent tools are on [`/mcp`](MCP.md).

## Authentication

File endpoints accept either credential:

- `Authorization: Bearer <token>`: an access token or platform JWT. Its scopes apply, and no
  CSRF token is needed.
- The browser session cookie `fs_session`.

Access token management (`/api/v1/tokens...`) and `logout` accept the session cookie only.

A session is created by the configured login:

- `login = "oidc"`: open `/home/login`; the provider redirects to `/home/callback`. Register
  `<public_url>/home/callback` as the redirect URI.
- `login = "proxy-jwt"` or a plugin: `GET /api/v1/me` creates the session from the proxy header.

With a session cookie, every `POST` and `DELETE` also needs:

- `Origin`: the scheme and host of `server.public_url`
- `X-CSRF-Token`: `csrf_token` from `GET /api/v1/me`

Sessions last one hour.

With `auth.disabled = true` no session, `Origin` or CSRF token is needed (see
[Deployment](DEPLOYMENT.md#running-without-authentication)).

## Paths

Paths are virtual and rooted at the tenant root, for example `/project/a.txt`. `..` is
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

```json
{"username": "alice", "tenant": "alice", "admin": false, "home": "/home/fast-sandbox",
 "csrf_token": "...",
 "upload_max_bytes": 104857600, "read_max_bytes": 10485760, "mcp_url": "https://sandbox.example.com/mcp", "token_never_allowed": false}
```

### `POST /api/v1/logout`

Ends the session. Returns `{}`.

## Files

### `GET /api/v1/list?path=/`

```json
{"entries": [{"name": "a.txt", "path": "/a.txt", "type": "file", "size": 12,
              "modified_at": 1790000000, "read_only": false, "problem": null}]}
```

`type` is `file`, `dir`, `symlink` or `other`. For `path=/skills`, `problem` says why a skill
is not usable.

### `GET /api/v1/stat?path=/a.txt`

Returns `path`, `type`, `size`, `modified_at` and `read_only`.

### `GET /api/v1/read?path=/a.txt&offset=0&limit=2000`

`offset` is the number of lines to skip; `limit` is at least 1.

```json
{"text": "line 1\nline 2", "first_line": 1, "total_lines": 2, "binary": false, "size": 14}
```

Files larger than `limits.read_mb` return `TOO_LARGE`; use download.

### `GET /api/v1/content?path=/a.txt`

The exact text of a UTF-8 file up to `limits.read_mb`, for editing.

```json
{"text": "line 1\r\nline 2\n", "version": "<sha256 of the file>"}
```

### `PUT /api/v1/content?path=/a.txt&version=<version>`

Replaces an existing text file with the request body (UTF-8, at most `limits.read_mb`, with a
`Content-Length` header). Returns `size` and the new `version`. If the file was changed or
removed since it was read, it returns `409 CONFLICT` and writes nothing. A command running in a
sandbox at the same moment is not covered by this check.

### `GET /api/v1/raw?path=/a.png`

Image bytes for inline display (`png`, `jpg`, `jpeg`, `gif`, `webp` only).

### `GET /api/v1/download?path=/a.txt`

The file as an attachment.

### `POST /api/v1/upload?path=/dir&overwrite=false`

`multipart/form-data` with one file in the field `file`. A `Content-Length` header is
required. The file name is taken from the part. Returns `201` with `path` and `size`. An
existing file returns `409` unless `overwrite=true`. Maximum size: `limits.upload_mb`.

### `POST /api/v1/dirs`

Body `{"path": "/a/b", "parents": false}`. Returns `201`.

## Folders

### `POST /api/v1/tree?scope=personal&path=/dir`

Uploads a folder as `Content-Type: application/zip`, with a `Content-Length` header. The zip
holds exactly one folder, which becomes a subfolder of `path`.

```sh
(cd repo/tools && zip -r ../../skill.zip my-skill)
curl -X POST "$URL/api/v1/tree?path=/skills" -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/zip" --data-binary @skill.zip     # -> /skills/my-skill/
```

- An existing folder of that name is replaced as a whole, atomically. On any error it is left
  unchanged. Missing parents are created.
- `.git/`, `__MACOSX/` and `.DS_Store` are skipped. Symbolic links, absolute paths and `..`
  are refused.
- The archive and the unpacked content are each limited to `limits.upload_mb`, with at most
  2000 entries.
- Below `/skills` the Agent Skills rules apply; `scripts/` files become executable.

Returns `201` with `path`, `files` and `size`.

`scope=shared` writes content that every user sees and needs an administrator
(`auth.admins`; platform JWTs never qualify):

| `path` | Writes to |
|---|---|
| `/shared/...` | the shared directory |
| `/skills`, `/skills/<name>/...` | shared skills |
| HOME (`home` from `/api/v1/me`) or below | shared HOME entries |

Into HOME itself the zip may also hold a single file, such as `.npmrc`. A deeper path needs an
existing entry. Shared HOME content is stored readable by the service user only.

### `DELETE /api/v1/tree?path=/a`

Deletes a file, or a folder with its contents. What the path shows decides: your own content,
or shared content, which only an administrator can delete (others get `403 READ_ONLY`).
Returns `{"path": "/a", "removed": "personal"}` or `"shared"`. `/`, `/skills`, `/tmp`,
`/shared`, HOME and its parents are `PROTECTED`.

## Access tokens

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
20 active tokens per user. Returns `201` with the token fields and `secret`, which is shown
only once.

### `POST /api/v1/tokens/{id}/revoke`

Returns `{}`. Another user's token returns `404`.

## Other

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Returns `ok`. No authentication. |
| `GET /home` | Web UI. |

With `ui.enabled = false` only `/mcp` and `/healthz` exist.
