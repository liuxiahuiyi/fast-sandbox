"""The web page in a real browser: choosing, creating and managing projects."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import cast

import pytest
from playwright.sync_api import Browser, BrowserContext, Locator, Page, expect

from tests.conftest import (
    SKILL,
    Server,
    add_project,
    free_port,
    home_dir,
    make_config,
    project_dir,
    serve,
    tenant_dir,
    write,
)
from tests.ui_support import Ui, open_page

pytestmark = pytest.mark.browser
Start = Callable[..., tuple[Ui, Server]]
NO_PROJECT = "没有任何项目权限"


@pytest.fixture
def start(browser: Browser, tmp_path: Path) -> Iterator[Start]:
    """``start(projects={name: role}, system_admin=False, closed=...)``. The user is ``dev``."""
    running: list[tuple[Generator[Server], BrowserContext, Ui]] = []

    def begin(
        projects: dict[str, str | None] | None = None,
        *,
        system_admin: bool = False,
        closed: tuple[str, ...] = (),
    ) -> tuple[Ui, Server]:
        auth = {"disabled": True, "admins": ["dev"] if system_admin else []}
        config = make_config(tmp_path, free_port(), auth=auth, ui={"enabled": True})
        for name, role in (projects or {}).items():
            add_project(config, name, members={"dev": role} if role else None)
        for name in closed:
            add_project(config, name, auto_join=False)
        generator = cast(Generator[Server], serve(config, tmp_path))
        server = next(generator)
        context = browser.new_context()
        view = open_page(context.new_page(), server.url, tenant_dir(tmp_path, "dev"))
        running.append((generator, context, view))
        return view, server

    yield begin
    for generator, context, view in running:
        assert view.errors == []
        context.close()
        generator.close()


def selector(ui: Ui) -> Locator:
    return ui.page.locator("#project")


def expect_projects(ui: Ui, *names: str, selected: str) -> None:
    expect(selector(ui).locator("option")).to_have_text(list(names))
    expect(selector(ui)).to_have_value(selected)


def notice(ui: Ui, text: str) -> None:
    expect(ui.page.locator("#notice")).to_contain_text(text)


def settings(ui: Ui) -> Page:
    ui.page.locator("#settings-tab").click()
    expect(ui.page.locator("#member-list tr").first).to_be_visible()
    return ui.page


def member(page: Page, name: str) -> Locator:
    return page.locator("#member-list tr", has_text=name)


def upload_folder(ui: Ui, tmp_path: Path, name: str) -> None:
    source = tmp_path / "upload" / name
    write(source / "file.md", "content")
    ui.page.locator("#folder-input").set_input_files(source)


# -- no project, creating, joining, switching ------------------------------------


def test_without_a_project_only_tokens_work(start: Start) -> None:
    ui, _ = start()
    page = ui.page
    expect(page.locator("#no-project")).to_contain_text(NO_PROJECT)
    expect(page.locator("#files")).to_be_hidden()
    expect(selector(ui)).to_be_disabled()
    expect(page.locator("#settings-tab")).to_be_hidden()
    page.locator('[data-view="tokens"]').click()
    expect(page.locator("#no-project")).to_be_hidden()
    page.fill('#token-form input[name="name"]', "t")
    page.locator("#token-form button").click()
    expect(page.locator("#token-command")).to_contain_text('--header "X-Project: <project>"')


def test_creating_a_project(start: Start) -> None:
    ui, server = start({"taken": None})
    page = ui.page
    form = page.locator("#project-form")
    expect(form).to_be_hidden()
    page.locator("#project-new").click()
    page.locator("#project-cancel").click()
    expect(form).to_be_hidden()

    page.locator("#project-new").click()
    page.fill('#project-form input[name="name"]', "Bad Name")
    page.locator("#project-form .ov-button--primary").click()
    expect(form).to_be_visible()  # the browser refuses the pattern
    page.fill('#project-form input[name="name"]', "taken")
    page.locator("#project-form .ov-button--primary").click()
    notice(ui, "a project with this name exists")

    page.fill('#project-form input[name="name"]', "mine")
    page.uncheck('#project-form input[name="auto_join"]')
    page.locator("#project-form .ov-button--primary").click()
    expect_projects(ui, "mine", selected="mine")
    expect(form).to_be_hidden()
    expect(ui.row("tmp")).to_be_visible()
    expect(page.locator("#settings-tab")).to_be_visible()
    expect(settings(ui).locator("#auto-join")).not_to_be_checked()
    assert (project_dir(server.base, "mine") / "shared").is_dir()


def test_joining_a_project(start: Start) -> None:
    ui, _ = start({"open": None}, closed=("closed",))
    ui.typed = "closed"
    ui.page.locator("#project-join").click()
    notice(ui, "no such project")
    ui.accept = False
    ui.page.locator("#project-join").click()  # cancelled
    expect(ui.page.locator("#no-project")).to_be_visible()
    ui.accept, ui.typed = True, "open"
    ui.page.locator("#project-join").click()
    expect_projects(ui, "open", selected="open")
    expect(ui.row("tmp")).to_be_visible()
    expect(ui.page.locator("#settings-tab")).to_be_hidden()  # an ordinary member


def test_switching_projects(start: Start) -> None:
    ui, server = start({"alpha": "member", "beta": "member"})
    write(tenant_dir(server.base, "dev", "alpha") / "in-alpha.txt", "a")
    write(tenant_dir(server.base, "dev", "beta") / "in-beta.txt", "b")
    page = ui.page
    expect_projects(ui, "alpha", "beta", selected="alpha")
    ui.open("in-alpha.txt")
    page.locator("#preview-edit").click()
    ui.area.fill("changed")

    ui.accept = False
    selector(ui).select_option("beta")  # refused: unsaved changes
    expect(selector(ui)).to_have_value("alpha")
    expect(ui.area).to_have_value("changed")
    ui.accept = True
    selector(ui).select_option("beta")
    expect(ui.row("in-beta.txt")).to_be_visible()
    expect(ui.row("in-alpha.txt")).to_have_count(0)
    expect(page.locator("#preview")).to_be_hidden()

    page.reload()  # the choice is remembered
    expect(selector(ui)).to_have_value("beta")
    expect(ui.row("in-beta.txt")).to_be_visible()


def test_setup_commands_follow_the_selected_project(start: Start) -> None:
    ui, _ = start({"alpha": "member", "beta": "member"})
    page = ui.page
    page.locator('[data-view="tokens"]').click()
    page.fill('#token-form input[name="name"]', "t")
    page.locator("#token-form button").click()
    command = page.locator("#token-command")
    expect(command).to_contain_text("X-Project: alpha")
    page.locator("#token-clients button").get_by_text("Codex").click()
    selector(ui).select_option("beta")
    expect(command).to_contain_text('X-Project = "beta"')  # still the Codex form
    expect(page.locator("#tokens")).to_be_visible()


def test_removed_while_the_page_is_open(start: Start) -> None:
    ui, server = start({"alpha": "member"}, closed=("closed",))
    add_project(make_config(server.base), "gone", auto_join=False, members={"dev": "member"})
    ui.page.reload()
    selector(ui).select_option("gone")
    expect(ui.row("tmp")).to_be_visible()
    with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
        db.execute("delete from project_members where project = 'gone'")
    ui.page.locator("#refresh").click()
    expect_projects(ui, "alpha", selected="alpha")


# -- settings --------------------------------------------------------------------


def test_managing_members(start: Start) -> None:
    ui, _ = start({"alpha": "admin"})
    page = settings(ui)
    expect(page.locator("#settings-title")).to_have_text("项目 alpha")
    page.fill('#member-form input[name="username"]', "bob")
    page.locator("#member-form button").click()
    expect(member(page, "bob").locator("select")).to_have_value("member")
    member(page, "bob").locator("select").select_option("admin")
    page.reload()
    page = settings(ui)
    expect(member(page, "bob").locator("select")).to_have_value("admin")

    ui.accept = False
    member(page, "bob").locator("button", has_text="移除").click()
    expect(member(page, "bob")).to_have_count(1)
    assert "自动加入" in ui.dialogs[-1]
    ui.accept = True
    member(page, "bob").locator("button", has_text="移除").click()
    expect(member(page, "bob")).to_have_count(0)

    member(page, "dev").locator("select").select_option("member")  # the last administrator
    notice(ui, "needs an administrator")
    expect(member(page, "dev").locator("select")).to_have_value("admin")

    page.fill('#member-form input[name="username"]', "Not A Name")
    page.locator("#member-form button").click()
    notice(ui, "not a valid user name")


def test_giving_up_the_administrator_role(start: Start) -> None:
    ui, _ = start({"alpha": "admin"})
    page = settings(ui)
    page.fill('#member-form input[name="username"]', "bob")
    page.select_option('#member-form select[name="role"]', "admin")
    page.locator("#member-form button").click()
    expect(member(page, "bob")).to_have_count(1)
    member(page, "dev").locator("select").select_option("member")
    expect(page.locator("#settings-tab")).to_be_hidden()
    expect(page.locator("#settings")).to_be_hidden()
    expect(page.locator("#files")).to_be_visible()


def test_auto_join_and_deleting(start: Start) -> None:
    ui, server = start({"alpha": "admin", "beta": "member"})
    page = settings(ui)
    page.locator("#auto-join").uncheck()
    page.reload()
    page = settings(ui)
    expect(page.locator("#auto-join")).not_to_be_checked()

    delete = page.locator("#project-delete")
    ui.accept = False
    delete.click()  # cancelled
    ui.accept, ui.typed = True, "alph"
    delete.click()
    notice(ui, "项目名不一致")
    assert project_dir(server.base, "alpha").is_dir()
    ui.typed = "alpha"
    delete.click()
    notice(ui, "已删除项目 alpha")
    expect_projects(ui, "beta", selected="beta")
    expect(page.locator("#files")).to_be_visible()
    assert not project_dir(server.base, "alpha").exists()


# -- shared content and shadowed copies ------------------------------------------


def test_a_project_administrator_shares_within_the_project(start: Start, tmp_path: Path) -> None:
    ui, server = start({"alpha": "admin"})
    page = ui.page
    box = page.locator("#upload-shared")
    ui.row("shared").locator("td button").first.click()
    expect(box).to_be_checked()
    expect(page.locator("#upload-shared-text")).to_contain_text("本项目")
    upload_folder(ui, tmp_path, "team")
    expect(ui.row("team")).to_be_visible()
    assert "项目共享内容" in ui.dialogs[-1]
    assert (project_dir(server.base, "alpha") / "shared" / "team" / "file.md").exists()
    ui.row("team").locator("button", has_text="删除").click()
    expect(ui.row("team")).to_have_count(0)
    assert "项目成员" in ui.dialogs[-1]

    # The shared HOME is for system administrators only.
    open_home(ui)
    expect(page.locator("#shared-option")).to_be_hidden()


def open_home(ui: Ui) -> None:
    ui.page.locator("#breadcrumb button").first.click()
    expect(ui.row("tmp")).to_be_visible()
    for part in Path.home().parts[1:]:
        ui.row(part).locator("td button").first.click()
        expect(ui.page.locator("#breadcrumb")).to_contain_text(part)


def test_a_system_administrator_shares_the_home(start: Start, tmp_path: Path) -> None:
    ui, _ = start({"alpha": "member"}, system_admin=True)
    open_home(ui)
    box = ui.page.locator("#upload-shared")
    expect(box).not_to_be_checked()
    expect(ui.page.locator("#upload-shared-text")).to_contain_text("所有项目")
    box.check()
    upload_folder(ui, tmp_path, ".tool")
    expect(ui.row(".tool")).to_contain_text("只读")
    assert "共享 HOME" in ui.dialogs[-1]
    ui.row(".tool").locator("button", has_text="删除").click()
    expect(ui.row(".tool")).to_have_count(0)
    assert "所有项目" in ui.dialogs[-1]


def test_shadowed_copies_are_shown_as_old_and_can_be_deleted(start: Start) -> None:
    ui, server = start({"alpha": "member"})
    base = server.base
    write(
        tenant_dir(base, "dev", "alpha") / "skills" / "review" / "SKILL.md",
        SKILL.format(name="review"),
    )
    write(home_dir(base, "dev") / ".rc", "mine")
    write(
        project_dir(base, "alpha") / "shared_skills" / "review" / "SKILL.md",
        SKILL.format(name="review"),
    )
    write(base / "home" / "shared_home" / ".rc", "shared")
    ui.page.locator("#refresh").click()

    ui.row("skills").locator("td button").first.click()
    old = ui.row("review.old")
    expect(old).to_contain_text("已被共享内容替换")
    expect(old.locator("a")).to_have_count(0)  # it can only be deleted
    expect(old.locator("button")).to_have_text(["删除"])
    ui.accept = False
    old.locator("button").click()
    expect(old).to_have_count(1)
    ui.accept = True
    old.locator("button").click()
    expect(old).to_have_count(0)
    expect(ui.row("review")).to_have_count(1)  # the shared skill stays
    assert not (tenant_dir(base, "dev", "alpha") / "skills" / "review").exists()

    open_home(ui)
    expect(ui.row(".rc.old")).to_be_visible()
    ui.row(".rc.old").locator("button").click()
    expect(ui.row(".rc.old")).to_have_count(0)
    assert (base / "home" / "shared_home" / ".rc").read_text() == "shared"
