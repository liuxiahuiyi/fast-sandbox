# Deployment

## Requirements

- Python 3.12 or later.
- `bubblewrap` for `execute`. Without it the server starts and only the file tools work.
- `passt` (for `pasta`), `iproute2` and `/dev/net/tun` for the filtered network.
- A writable cgroup (v2 delegation or v1) for resource limits.

Run `fast-sandbox check-env --config ...` to see what the host provides.

The server refuses to start when the host lacks a protection, unless the configuration lists
it in `[sandbox] allow_degraded`:

| Value | What is lost |
|---|---|
| `proc` | Tenants see other processes and their command lines. |
| `network` | The sandbox reaches host ports and cloud metadata addresses. |
| `limits` | Limits apply per process only; as root the process count is unlimited. |

## Service user

Create an unprivileged user with a home directory. The sandbox uses the same HOME path:

```sh
useradd --system --create-home --home-dir /home/fast-sandbox fast-sandbox
```

A unit file is in `deploy/systemd/`. Ubuntu 23.10 and later restrict unprivileged user
namespaces; add an AppArmor profile for `bwrap`.

## Containers

For full isolation a container needs `--security-opt systempaths=unconfined` and
`--device /dev/net/tun`. Some hosts also need `--security-opt seccomp=unconfined` and
`apparmor=unconfined`. Do not use `--privileged`. Cap the container itself with `--memory` and
`--pids-limit`.

## Reverse proxy

- Terminate TLS in front of the server and set `public_url` to the external address.
- Set the request body limit to at least `limits.upload_mb`.
- A proxy that redirects to a login page must let `/mcp`, `/healthz` and `/.well-known/oauth-protected-resource/mcp` through unchanged,
  including the `Authorization` header. Keep the login on `/home` and `/api/v1/*`.

## Administrators and shared content

`[auth] admins = ["name", ...]` lists the users who may upload and delete shared content through
the [folder API](API.md#folders) or the web UI. The shared directories must then be writable by
the service user.

Shared skills edited directly on the host are re-checked within 5 seconds.

At most 4 `glob`/`grep` searches run at once (2 per tenant) and 2 folder uploads are unpacked at
once; further requests wait.

Treat an administrator's access token like a root password. Shared HOME entries are read by
every user's commands, and a tool configuration placed there can decide what those commands
run. Deleting a shared credential does not revoke it.

## OpenID Connect providers

`ui.login = "oidc"` follows OpenID Connect: the authorization code flow with PKCE, and the user
is read from the verified `id_token`. Client authentication is `client_secret_basic`, or
`client_secret_post` if the provider lists only that.

Some providers answer the token request without an `id_token`. Set
`ui.oidc_user_source = "userinfo"` for them; the user is then read from the provider's userinfo
endpoint. `auth.user_claim` names the field in either case.

## Running without authentication

For development, `[auth] disabled = true` removes every check of identity: no token and no
login, and every request acts as `auth.disabled_user` (default `dev`). Anyone who can reach the
port can read the files and run commands.

The server then accepts only local listen addresses unless `auth.disabled_allow_remote = true`,
and refuses requests whose `Host` is not local or `server.public_url`, or whose `Origin`
differs from `Host`. These checks stop web pages in a browser, not other machines or programs.

## Security notes

- A static `tenant` gives every authenticated user the same files.
- Everything in `shared_home` is readable by every tenant, including credentials.
- The storage quota is checked before writes and after commands. One command can exceed it,
  so put the data directory on its own partition.
- Access tokens stay valid until they expire or are revoked. Revoke them when a user leaves.
