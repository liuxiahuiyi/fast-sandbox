"""The web page when a request answers after the user has moved on."""

from __future__ import annotations

import contextlib
import sqlite3

import pytest
from playwright.sync_api import Page, Route, expect

from fast_sandbox.services import files as files_module
from tests.conftest import Server, tenant_dir, write
from tests.support.ui import Ui
from tests.support.ui_projects import (
    Start,
    expect_projects,
    member,
    notice,
    selector,
    settings,
    start,
)

__all__ = ["start"]
pytestmark = pytest.mark.browser
BOTH: dict[str, str | None] = {"alpha": "admin", "beta": "admin"}


class Hold:
    """Keeps matching requests waiting until ``release``."""

    def __init__(self, page: Page, pattern: str, method: str = "GET") -> None:
        self.page, self.method = page, method
        self.routes: list[Route] = []
        self.open = False
        page.route(pattern, self.handle)

    def handle(self, route: Route) -> None:
        if self.open or route.request.method != self.method:
            route.continue_()
        else:
            self.routes.append(route)

    def wait(self) -> None:
        for _ in range(200):
            if self.routes:
                return
            self.page.wait_for_timeout(50)
        raise AssertionError("the request was never made")

    def release(self) -> None:
        self.wait()
        self.open = True
        for route in self.routes:
            with self.page.expect_response(route.request.url):
                route.continue_()
        self.page.wait_for_timeout(300)  # let the page act on the answer


def switch(ui: Ui, name: str) -> None:
    selector(ui).select_option(name)
    expect(ui.row(f"in-{name}.txt")).to_be_visible()


def two_projects(start: Start) -> tuple[Ui, Server]:
    ui, server = start(BOTH)
    for name in BOTH:
        write(tenant_dir(server.base, "dev", name) / f"in-{name}.txt", name)
        write(tenant_dir(server.base, "dev", name) / "same.txt", f"{name}\n")
    ui.page.reload()
    expect(ui.row("in-alpha.txt")).to_be_visible()
    return ui, server


def delete_button(ui: Ui, name: str) -> None:
    ui.row(name).get_by_role("button", name="删除").click()


def test_late_members_of_another_project_are_ignored(start: Start) -> None:
    ui, server = two_projects(start)
    with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
        for name in BOTH:
            db.execute(
                "insert into project_members values (?, ?, 'member', 0)", (name, f"only_{name}")
            )
    hold = Hold(ui.page, "**/projects/alpha/members")
    ui.page.locator("#settings-tab").click()
    hold.wait()
    selector(ui).select_option("beta")
    expect(member(ui.page, "only_beta")).to_be_visible()
    hold.release()
    expect(ui.page.locator("#settings-title")).to_have_text("项目 beta")
    expect(member(ui.page, "only_beta")).to_be_visible()
    expect(member(ui.page, "only_alpha")).to_have_count(0)


def test_removing_a_member_names_the_project(start: Start) -> None:
    ui, _ = two_projects(start)
    page = settings(ui)
    page.fill('#member-form input[name="username"]', "bob")
    page.locator("#member-form button").click()
    ui.accept = False
    member(page, "bob").get_by_role("button", name="移除").click()
    assert "项目 alpha" in ui.dialogs[-1]


def test_an_upload_finishing_after_a_switch_stays_in_its_project(start: Start) -> None:
    ui, server = two_projects(start)
    alpha = tenant_dir(server.base, "dev", "alpha")
    write(alpha / "sub" / "same.txt", "old")
    ui.page.locator("#refresh").click()
    ui.row("sub").locator("td button").first.click()
    expect(ui.row("in-alpha.txt")).to_have_count(0)  # inside the folder now
    hold = Hold(ui.page, "**/projects/alpha/upload**", "POST")
    ui.page.locator("#upload-input").set_input_files(
        files={"name": "same.txt", "mimeType": "text/plain", "buffer": b"new"}
    )
    hold.wait()
    switch(ui, "beta")
    hold.release()
    assert "项目 alpha 中的 /sub/same.txt" in ui.dialogs[-1]
    expect(ui.page.locator("#notice")).to_contain_text("上传完成")
    assert (alpha / "sub" / "same.txt").read_bytes() == b"new"
    expect(ui.row("in-beta.txt")).to_be_visible()  # still at the top of beta
    assert not (tenant_dir(server.base, "dev", "beta") / "sub").exists()


def test_a_delete_finishing_after_a_switch_keeps_the_other_editor(start: Start) -> None:
    ui, server = two_projects(start)
    hold = Hold(ui.page, "**/projects/alpha/tree**", "DELETE")
    delete_button(ui, "same.txt")
    hold.wait()
    assert "项目 alpha 中的" in ui.dialogs[-1]
    switch(ui, "beta")
    ui.edit("same.txt")
    ui.area.fill("unsaved")
    hold.release()
    expect(ui.area).to_be_visible()
    expect(ui.area).to_have_value("unsaved")
    assert not (tenant_dir(server.base, "dev", "alpha") / "same.txt").exists()
    assert (tenant_dir(server.base, "dev", "beta") / "same.txt").exists()


def test_deleting_a_project_after_switching_away_stays_put(start: Start) -> None:
    ui, _ = two_projects(start)
    page = settings(ui)
    ui.typed = "alpha"  # deleting asks for the name
    hold = Hold(page, "**/api/v1/projects/alpha", "DELETE")
    page.locator("#project-delete").click()
    hold.wait()
    selector(ui).select_option("beta")
    hold.release()
    expect_projects(ui, "beta", selected="beta")
    expect(page.locator("#settings-title")).to_have_text("项目 beta")


def test_a_mistyped_join_changes_nothing(start: Start) -> None:
    ui, _ = two_projects(start)
    switch(ui, "beta")
    ui.edit("same.txt")
    ui.area.fill("unsaved")
    ui.typed = "nowhere"
    ui.page.locator("#project-join").click()
    notice(ui, "no such project")
    expect(selector(ui)).to_have_value("beta")
    expect(ui.area).to_be_visible()
    expect(ui.area).to_have_value("unsaved")


def test_losing_the_project_keeps_unsaved_text_on_screen(start: Start) -> None:
    ui, server = two_projects(start)
    ui.edit("same.txt")
    ui.area.fill("precious")
    with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
        db.execute("update projects set auto_join = 0 where name = 'alpha'")
        db.execute("delete from project_members where project = 'alpha'")
    ui.button("save").click()
    notice(ui, "请先复制未保存的内容")
    expect(ui.area).to_be_visible()
    expect(ui.area).to_have_value("precious")
    expect(selector(ui)).to_have_value("alpha")


def test_no_overwrite_question_after_the_editor_was_closed(start: Start) -> None:
    ui, server = two_projects(start)
    path = tenant_dir(server.base, "dev", "alpha") / "same.txt"
    ui.edit("same.txt")
    ui.area.fill("mine")
    path.write_text("agent\n")
    hold = Hold(ui.page, "**/projects/alpha/content**", "PUT")
    ui.button("save").click()
    hold.wait()
    ui.page.locator("#preview-close").click()  # discarding is confirmed
    asked = len(ui.dialogs)
    hold.release()
    notice(ui, "没有保存")
    assert len(ui.dialogs) == asked and path.read_text() == "agent\n"


def test_saving_twice_sends_one_request(start: Start) -> None:
    ui, server = two_projects(start)
    ui.edit("same.txt")
    ui.area.fill("mine")
    hold = Hold(ui.page, "**/projects/alpha/content**", "PUT")
    ui.area.press("Control+s")
    ui.area.press("Control+s")
    hold.wait()
    ui.page.wait_for_timeout(300)
    assert len(hold.routes) == 1
    hold.release()
    notice(ui, "已保存")
    assert ui.dialogs == []
    assert (tenant_dir(server.base, "dev", "alpha") / "same.txt").read_text() == "mine"


def test_a_file_deleted_during_a_conflict_is_reported(start: Start) -> None:
    ui, server = two_projects(start)
    path = tenant_dir(server.base, "dev", "alpha") / "same.txt"
    ui.edit("same.txt")
    ui.area.fill("mine")
    path.write_text("agent\n")

    def vanish(route: Route) -> None:
        if route.request.method == "GET":
            path.unlink(missing_ok=True)
        route.continue_()

    ui.page.route("**/projects/alpha/content**", vanish)
    ui.button("save").click()
    notice(ui, "已被删除")
    expect(ui.area).to_have_value("mine")
    assert ui.dialogs == [] and not path.exists()


def test_a_cut_listing_says_so(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    ui, _ = two_projects(start)
    monkeypatch.setattr(files_module, "MAX_LIST_ENTRIES", 3)
    ui.page.locator("#refresh").click()
    expect(ui.page.locator("#entries")).to_contain_text("仅显示前 3 项")


def test_deleting_a_project_keeps_the_text_typed_in_another_one(start: Start) -> None:
    """With three projects, "the first one left" is not the one switched to."""
    ui, server = start({**BOTH, "gamma": "admin"})
    page = ui.page
    write(tenant_dir(server.base, "dev", "gamma") / "kept.txt", "g")
    page.reload()
    expect_projects(ui, "alpha", "beta", "gamma", selected="alpha")
    settings(ui)
    ui.typed = "alpha"
    hold = Hold(page, "**/api/v1/projects/alpha", "DELETE")
    page.locator("#project-delete").click()
    hold.wait()
    selector(ui).select_option("gamma")
    page.locator('[data-view="files"]').click()
    ui.edit("kept.txt")
    ui.area.fill("unsaved")
    hold.release()
    notice(ui, "已删除项目 alpha")
    expect(selector(ui)).to_have_value("gamma")
    expect(ui.area).to_have_value("unsaved")
