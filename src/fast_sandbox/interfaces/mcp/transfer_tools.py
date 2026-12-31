"""The tools that move files between the user's machine and the sandbox.

The server cannot read or write the user's machine, so each tool returns a shell command for the
agent to run there. The command transfers the content itself, which never passes through the model.
"""

from __future__ import annotations

import posixpath
from shlex import quote
from typing import Any
from urllib.parse import urlencode

from mcp.server.mcpserver import Context, MCPServer

from fast_sandbox.core.errors import InvalidArgument
from fast_sandbox.core.identity import SCOPE_WRITE, Principal
from fast_sandbox.core.paths import join, printable, split
from fast_sandbox.interfaces.bearer import bearer_credential
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.mcp.common import READ, WRITE, call
from fast_sandbox.interfaces.mcp.transfer import TRANSFER
from fast_sandbox.services.tickets import TTL_SECONDS, Transfer

_RUN = (
    "Nothing has been transferred yet. Run this command now with your LOCAL shell tool, on the "
    "user's machine, not with the execute tool of this server. It works once, within "
    f"{TTL_SECONDS // 60} minutes; call the tool again for another try.\n\n```sh\n{{}}\n```"
)


def _local(path: str) -> str:
    """``path`` of the user's machine, quoted for the shell, with ``~`` still expanded."""
    if not path or "\0" in path:
        raise InvalidArgument("give a path of the local machine")
    if path == "~" or path.startswith("~/"):
        return '"$HOME"' + (quote(path[1:]) if path[1:] else "")
    return quote(f"./{path}" if path.startswith("-") else path)


def _name(path: str) -> str:
    name = posixpath.basename(path.rstrip("/"))
    if name in ("", ".", "..", "~"):
        raise InvalidArgument("give a local path that ends with the name of the file or folder")
    return name


def _ticket(
    services: Services,
    ctx: Context[Any, Any],
    who: Principal,
    *,
    action: str,
    path: str,
    name: str = "",
) -> str:
    """A one-time credential for one transfer by the caller of this tool."""
    request = ctx.request_context.request
    assert request is not None  # noqa: S101 - tools are only served over HTTP
    header = request.headers.get("authorization", "")
    credential = None if who.channel == "anonymous" else bearer_credential(header)
    transfer = Transfer(action, who.tenant, who.project, who.project_id, credential, path, name)
    return services.tickets.issue(transfer)


def _curl(services: Services, ticket: str, project: str, **query: str) -> str:
    """``curl`` up to the URL: a POST on the MCP address with the headers of an MCP request."""
    url = f"{services.public_url}/mcp?{urlencode({TRANSFER: query.pop('action'), **query})}"
    # -g: brackets and braces in a file name are not patterns to curl.
    words = ["curl", "-g", "-sS", "-X", "POST"]
    for header in (f"Authorization: Bearer {ticket}", f"X-Project: {project}"):
        words += ["-H", quote(header)]
    return " ".join([*words, quote(url)])


def upload_command(curl_file: str, curl_folder: str, source: str) -> str:
    name = _name(source)
    item = quote("./" + name)
    # A line break ends a name in the list given to zip, which also drops a carriage return.
    newline, carriage = quote("*\n*"), quote("*\r*")
    # A folder is packed completely before anything is sent: it replaces the remote one as a
    # whole, so an archive that misses files must never leave this machine.
    return f"""(
set -eu
unset CDPATH
src={_local(source)}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
if [ -d "$src" ]; then
  command -v zip >/dev/null || {{ echo "zip is not installed" >&2; exit 1; }}
  cd -- "$(dirname -- "$src")"
  [ -z "$(find -H {item} \\( -name {newline} -o -name {carriage} \\))" ] ||
    {{ echo "a name contains a line break; rename it first" >&2; exit 1; }}
  find -H {item} \\( -type d -o -type f \\) -print > "$work/list"
  zip -q -X "$work/upload.zip" -@ < "$work/list" ||
    {{ echo "not everything could be packed; nothing was uploaded" >&2; exit 1; }}
  code=$({curl_folder} -o "$work/answer" -w '%{{http_code}}' \\
    -H 'Content-Type: application/zip' -T "$work/upload.zip")
elif [ -f "$src" ]; then
  code=$({curl_file} -o "$work/answer" -w '%{{http_code}}' \\
    -H 'Content-Type: application/octet-stream' -T "$src")
else
  echo "no such file or folder: $src" >&2
  exit 1
fi
cat "$work/answer"; echo
[ "$code" = 201 ] || {{ echo "upload failed with HTTP $code" >&2; exit 1; }}
)"""


def download_command(curl: str, name: str, destination: str, *, folder: bool) -> str:
    check = (
        'command -v unzip >/dev/null || { echo "unzip is not installed" >&2; exit 1; }\n'
        if folder
        else ""
    )
    # Unpacked aside and moved into place, so a failure leaves nothing half there.
    # Checked again just before moving: something may have appeared during the transfer.
    taken = (
        '[ ! -e "$target" ] || { echo "$target exists already; move it away first" >&2; exit 1; }'
    )
    # Info-ZIP drops tabs and other control characters from names unless told not to (-^).
    unpack = (
        "opts=-q\n"
        "if unzip -hh 2>/dev/null | grep -q -e '-^'; then opts='-q -^'; fi\n"
        'unzip $opts "$work/answer" -d "$work/unpacked"'
    )
    finish = (
        f'{unpack}\n{taken}\nmv "$work/unpacked/"{quote(name)} "$target"'
        if folder
        else f'chmod 644 "$work/answer"\n{taken}\nmv "$work/answer" "$target"'
    )
    return f"""(
set -eu
dest={_local(destination)}
target="$dest"/{quote(name)}
[ ! -e "$target" ] || {{ echo "$target exists already; move it away first" >&2; exit 1; }}
{check}mkdir -p -- "$dest"
work=$(mktemp -d "$dest/.download.XXXXXX")
trap 'rm -rf "$work"' EXIT
code=$({curl} -o "$work/answer" -w '%{{http_code}}')
[ "$code" = 200 ] ||
  {{ cat "$work/answer" >&2; echo; echo "download failed: HTTP $code" >&2; exit 1; }}
{finish}
echo "downloaded to $target"
)"""


def register(server: MCPServer[Any], services: Services) -> None:
    @server.tool(
        annotations=WRITE,
        structured_output=False,
        description="Upload a file or a folder from the user's local machine into a directory of "
        "the sandbox, keeping its name. Use it for binary or large files and for whole folders; "
        "for text you write yourself use write_file. A file of the same name is overwritten, a "
        "folder of the same name is replaced as a whole. Shared content is read-only. Returns a "
        "command you must run in the local shell.",
    )
    async def upload(source: str, destination: str, ctx: Context[Any, Any]) -> str:
        args = {"source": source, "destination": destination}
        async with call(services, ctx, "upload_command", args) as (who, _):
            who.require(SCOPE_WRITE)
            directory = join(split(destination))
            name = _name(source)
            ticket = _ticket(services, ctx, who, action="upload", path=directory, name=name)
            file = _curl(services, ticket, who.project, action="upload", kind="file")
            folder = _curl(services, ticket, who.project, action="upload", kind="folder")
            return _RUN.format(upload_command(file, folder, source))

    @server.tool(
        annotations=READ,
        structured_output=False,
        description="Download a file or a folder of the sandbox into a directory of the user's "
        "local machine, keeping its name. Nothing that exists locally is overwritten. Returns a "
        "command you must run in the local shell.",
    )
    async def download(source: str, destination: str, ctx: Context[Any, Any]) -> str:
        args = {"source": source, "destination": destination}
        async with call(services, ctx, "download_command", args) as (who, _):
            item = await services.files.stat(who, source)
            parts = split(source)
            name = printable(parts[-1] if parts else who.project)
            ticket = _ticket(services, ctx, who, action="download", path=join(parts))
            curl = _curl(services, ticket, who.project, action="download")
            folder = item.entry.kind == "dir"
            return _RUN.format(download_command(curl, name, destination, folder=folder))
