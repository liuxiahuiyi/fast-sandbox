"""The web page when the session ends or changes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Error, Locator, Page, Route, expect

from tests.conftest import add_project, free_port, make_config, serve, write
from tests.support.server import gateway
from tests.support.ui import Ui
from tests.support.ui_pages import Start, notice, ready, start

__all__ = ["start"]
pytestmark = pytest.mark.browser


def refuse(route: Route, status: int, message: str) -> None:
    body = json.dumps({"error": "X", "message": message})
    route.fulfill(status=status, content_type="application/json", body=body)


class Saving:
    """An editor with unsaved text, whose next saves are answered by ``status``."""

    def __init__(self, ui: Ui, status: int, message: str, *, times: int = 99) -> None:
        self.ui, self.left, self.sent = ui, times, 0
        self.path = ui.file("f.txt", b"old\n")
        ui.edit("f.txt")
        ui.area.fill("mine\n")

        def answer(route: Route) -> None:
            if route.request.method != "PUT":
                return route.continue_()
            self.sent += 1
            if self.left:
                self.left -= 1
                return refuse(route, status, message)
            route.continue_()

        ui.page.route("**/content**", answer)


def test_an_expired_session_keeps_the_unsaved_text(start: Start) -> None:
    ui = ready(start()[0])
    saving = Saving(ui, 401, "no session")
    ui.page.route("**/api/v1/me", lambda route: refuse(route, 401, "no session"))
    ui.button("save").click()
    notice(ui, "编辑内容已保留", error=True)
    expect(ui.area).to_be_visible()
    expect(ui.area).to_have_value("mine\n")
    expect(ui.page.locator("#login")).to_be_hidden()
    assert saving.sent == 1 and saving.path.read_bytes() == b"old\n"
    saving.left = 0  # signed in again, from another tab
    ui.page.unroute("**/api/v1/me")
    ui.save()
    notice(ui, "已保存")
    assert saving.path.read_bytes() == b"mine\n"


def test_an_expired_session_without_edits_shows_the_login_page(start: Start) -> None:
    ui = ready(start()[0])
    ui.page.route("**/list?**", lambda route: refuse(route, 401, "no session"))
    ui.page.route("**/api/v1/me", lambda route: refuse(route, 401, "no session"))
    ui.page.locator("#refresh").click()
    expect(ui.page.locator("#login")).to_be_visible()
    expect(ui.page.locator("#files")).to_be_hidden()


@pytest.mark.parametrize(
    ("status", "message"), [(401, "no session"), (403, "missing or wrong CSRF token")]
)
def test_a_renewed_session_is_used_at_once(start: Start, status: int, message: str) -> None:
    ui = ready(start()[0])
    saving = Saving(ui, status, message, times=1)
    ui.button("save").click()
    notice(ui, "已保存")
    assert saving.sent == 2 and saving.path.read_bytes() == b"mine\n" and ui.dialogs == []


def test_renewing_is_tried_once(start: Start) -> None:
    ui = ready(start()[0])
    saving = Saving(ui, 403, "missing or wrong CSRF token")
    ui.button("save").click()
    notice(ui, "missing or wrong CSRF token", error=True)
    assert saving.sent == 2


def test_nothing_is_saved_as_somebody_else(start: Start) -> None:
    ui = ready(start()[0])
    saving = Saving(ui, 401, "no session", times=1)
    me = ui.page.request.get(ui.page.url.replace("/home", "/api/v1/me")).json()
    other = json.dumps({**me, "username": "someone-else"})
    ui.page.route(
        "**/api/v1/me",
        lambda route: route.fulfill(content_type="application/json", body=other),
    )
    ui.button("save").click()
    notice(ui, "编辑内容已保留", error=True)
    expect(ui.area).to_have_value("mine\n")
    assert saving.sent == 1 and saving.path.read_bytes() == b"old\n"


# -- before signing in --------------------------------------------------------------


def expect_logged_out_header(page: Page) -> None:
    expect(page.locator("#login")).to_be_visible()
    for control in ("#project", "#project-new", "#project-join"):
        expect(page.locator(control)).to_be_visible()
        expect(page.locator(control)).to_be_disabled()
    expect(page.locator(".ov-header .ov-tabs__item:visible")).to_have_text(["文件", "访问令牌"])
    expect(page.locator("#logout")).to_be_hidden()
    expect(page.locator("#user")).to_have_text("")


def test_the_header_is_the_same_before_and_after_signing_in(
    browser: Browser, tmp_path: Path
) -> None:
    """Behind a gateway: the page before it has named the user, and after the login button."""
    config = make_config(tmp_path, free_port(), auth={"admins": ["dora"]})
    add_project(config, "demo", members={"dora": "member"})
    for server in serve(config, tmp_path):
        context = browser.new_context()
        page = context.new_page()
        errors: list[Error] = []
        page.on("pageerror", errors.append)
        page.goto(f"{server.url}/home")
        expect_logged_out_header(page)
        for tab in ("访问令牌", "文件"):  # the tabs show nothing until signed in
            page.locator(".ov-header").get_by_role("button", name=tab).click()
        expect(page.locator("#tokens")).to_be_hidden()
        page.get_by_role("link", name="登录").click()  # the gateway still names nobody
        expect_logged_out_header(page)

        context.set_extra_http_headers(gateway("dora"))
        page.get_by_role("link", name="登录").click()
        expect(page.locator("#user")).to_contain_text("dora")
        expect(page.locator("#login")).to_be_hidden()
        for control in ("#project", "#project-new", "#project-join", "#logout"):
            expect(page.locator(control)).to_be_enabled()
        assert errors == []
        context.close()


def test_an_expired_session_shows_the_same_header_as_before_signing_in(start: Start) -> None:
    ui = ready(start(admin=True)[0])
    expect(ui.page.locator("#settings-tab")).to_be_visible()
    ui.page.route("**/list?**", lambda route: refuse(route, 401, "no session"))
    ui.page.route("**/api/v1/me", lambda route: refuse(route, 401, "no session"))
    ui.page.locator("#refresh").click()
    expect_logged_out_header(ui.page)
    ui.page.locator(".ov-header").get_by_role("button", name="访问令牌").click()
    expect(ui.page.locator("#tokens")).to_be_hidden()
    expect(ui.page.locator("#files")).to_be_hidden()


# -- downloading a folder -----------------------------------------------------------------


def folder(ui: Ui) -> Locator:
    write(ui.root / "box" / "a.txt", "a")
    ui.page.locator("#refresh").click()
    return ui.row("box").get_by_role("button", name="下载")


def test_a_folder_download_renews_the_session(start: Start) -> None:
    ui = ready(start()[0])
    button = folder(ui)
    asked: list[str] = []

    def once(route: Route) -> None:
        asked.append(route.request.url)
        refuse(route, 401, "no session") if len(asked) == 1 else route.continue_()

    ui.page.route("**/download?**", once)
    with ui.page.expect_download() as download:
        button.click()
    assert download.value.suggested_filename == "box.zip" and len(asked) == 2


def test_a_folder_download_with_an_expired_session_shows_the_login_page(start: Start) -> None:
    ui = ready(start()[0])
    button = folder(ui)
    ui.page.route("**/download?**", lambda route: refuse(route, 401, "no session"))
    ui.page.route("**/api/v1/me", lambda route: refuse(route, 401, "no session"))
    button.click()
    expect(ui.page.locator("#login")).to_be_visible()
