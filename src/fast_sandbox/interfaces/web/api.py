"""JSON API of the web UI and of scripts.

File endpoints accept a Bearer credential or the session cookie. Access token management and
logout accept the session cookie only.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route

from fast_sandbox.core.errors import SandboxError
from fast_sandbox.interfaces.context import Services
from fast_sandbox.interfaces.http import error_response
from fast_sandbox.interfaces.web.files import FileEndpoints
from fast_sandbox.interfaces.web.projects import ProjectEndpoints
from fast_sandbox.interfaces.web.sessions import SessionEndpoints
from fast_sandbox.interfaces.web.tokens import TokenEndpoints

Handler = Callable[[Request], Awaitable[Response]]


def routes(services: Services) -> list[Route]:
    session, files = SessionEndpoints(services), FileEndpoints(services)
    projects, tokens = ProjectEndpoints(services), TokenEndpoints(services)
    project = "/api/v1/projects/{project}"
    table: list[tuple[str, str, Handler]] = [
        ("GET", "/api/v1/me", session.me),
        ("GET", "/api/v1/tokens", tokens.list_tokens),
        ("POST", "/api/v1/tokens", tokens.create_token),
        ("POST", "/api/v1/tokens/{token_id}/revoke", tokens.revoke_token),
        ("POST", "/api/v1/logout", session.logout),
        ("GET", "/api/v1/projects", projects.list_projects),
        ("POST", "/api/v1/projects", projects.create_project),
        ("GET", project, projects.get_project),
        ("PATCH", project, projects.update_project),
        ("DELETE", project, projects.delete_project),
        ("POST", f"{project}/join", projects.join_project),
        ("GET", f"{project}/members", projects.list_members),
        ("PUT", f"{project}/members/{{username}}", projects.set_member),
        ("DELETE", f"{project}/members/{{username}}", projects.remove_member),
        ("GET", f"{project}/list", files.list_directory),
        ("GET", f"{project}/stat", files.stat),
        ("GET", f"{project}/read", files.read),
        ("GET", f"{project}/raw", files.raw),
        ("GET", f"{project}/download", files.download),
        ("GET", f"{project}/content", files.load_content),
        ("PUT", f"{project}/content", files.save_content),
        ("POST", f"{project}/upload", files.upload),
        ("POST", f"{project}/dirs", files.make_directory),
        ("POST", f"{project}/tree", files.upload_tree),
        ("DELETE", f"{project}/tree", files.delete_tree),
        ("GET", f"{project}/shadowed", files.list_shadowed),
        ("DELETE", f"{project}/shadowed", files.delete_shadowed),
        ("GET", "/home/login", session.login),
        ("GET", "/home/callback", session.login_callback),
    ]
    return [Route(path, _wrap(handler), methods=[method]) for method, path, handler in table]


def _wrap(handler: Handler) -> Handler:
    async def endpoint(request: Request) -> Response:
        try:
            response = await handler(request)
        except SandboxError as error:
            response = error_response(error)
        except ClientDisconnect:  # cancelled by the user: nothing to report, or to whom
            response = Response(status_code=400)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    return endpoint
