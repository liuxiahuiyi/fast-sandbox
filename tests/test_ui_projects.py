"""The web page in a real browser: choosing, creating and managing projects."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.conftest import (
    SKILL,
    add_project,
    home_dir,
    make_config,
    project_dir,
    tenant_dir,
    write,
)
from tests.support.ui import Ui
from tests.support.ui_projects import (
    NO_PROJECT,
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


@pytest.mark.parametrize("system_admin", [False, True])
def test_only_system_administrators_are_offered_to_create(start: Start, system_admin: bool) -> None:
    ui, _ = start(system_admin=system_admin)
    button = ui.page.locator("#project-new")
    message = ui.page.locator("#no-project")
    expect(button).to_be_visible()
    expect(ui.page.locator("#project-join")).to_be_enabled()
    if system_admin:
        expect(button).to_be_enabled()
        expect(button).to_have_attribute("title", "")
        expect(message).to_contain_text("需要先创建或者加入已有项目")
    else:
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("title", "只有系统管理员可以创建项目")
        expect(message).to_contain_text("创建项目请联系系统管理员")
        expect(ui.page.locator("#project-form")).to_be_hidden()


def test_creating_a_project(start: Start) -> None:
    ui, server = start({"taken": None}, system_admin=True)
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
    expect_projects(ui, "demo", "mine", "taken", selected="mine")  # an administrator sees all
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

    pick(ui, "upload-input", "notes.txt", tmp_path)
    expect(ui.row("notes.txt")).to_contain_text("只读")
    assert (project_dir(server.base, "alpha") / "shared" / "notes.txt").exists()
    ui.accept = False
    pick(ui, "upload-input", "declined.txt", tmp_path)
    page.wait_for_timeout(300)
    assert "declined.txt" in ui.dialogs[-1]
    assert not (project_dir(server.base, "alpha") / "shared" / "declined.txt").exists()
    ui.accept = True

    # Elsewhere a file stays the user's own unless shared is ticked.
    page.locator("#breadcrumb button").first.click()
    ui.row("skills").locator("td button").first.click()
    expect(box).not_to_be_checked()
    box.check()
    pick(ui, "upload-input", "loose.md", tmp_path)
    notice(ui, "may only contain skill directories")

    # The shared HOME is for system administrators only.
    open_home(ui)
    expect(page.locator("#shared-option")).to_be_hidden()


def pick(ui: Ui, control: str, name: str, tmp_path: Path) -> None:
    write(tmp_path / name, "content")
    ui.page.locator(f"#{control}").set_input_files(tmp_path / name)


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


# -- editing shared content and new shared folders ------------------------------------------


def enter(ui: Ui, name: str) -> None:
    ui.row(name).locator("td button").first.click()
    expect(ui.page.locator("#breadcrumb")).to_contain_text(name)


def test_a_project_administrator_edits_and_creates_shared_content(start: Start) -> None:
    ui, server = start({"alpha": "admin"})
    page = ui.page
    target = project_dir(server.base, "alpha") / "shared" / "notes.txt"
    write(target, "old\n")
    enter(ui, "shared")
    ui.edit("notes.txt")
    ui.area.fill("new\n")

    ui.accept = False
    ui.button("save").click()  # declined
    page.wait_for_timeout(300)
    assert "保存共享内容 项目 alpha 中的 /shared/notes.txt" in ui.dialogs[-1]
    assert "项目成员" in ui.dialogs[-1] and target.read_bytes() == b"old\n"
    expect(ui.area).to_have_value("new\n")
    ui.accept = True
    ui.save()
    notice(ui, "已保存")
    assert target.read_bytes() == b"new\n"

    ui.typed = "team"
    page.locator("#new-folder").click()
    expect(ui.row("team")).to_contain_text("只读")
    assert "项目共享内容 /shared" in ui.dialogs[-1]
    assert (project_dir(server.base, "alpha") / "shared" / "team").is_dir()
    assert not (tenant_dir(server.base, "dev", "alpha") / "shared" / "team").exists()
    ui.accept = False
    page.locator("#new-folder").click()  # cancelled
    ui.accept = True


def test_a_shared_conflict_can_be_overwritten(start: Start) -> None:
    ui, server = start({"alpha": "admin"})
    target = project_dir(server.base, "alpha") / "shared" / "notes.txt"
    write(target, "old\n")
    enter(ui, "shared")
    ui.edit("notes.txt")
    ui.area.fill("mine\n")
    target.write_text("theirs\n")
    ui.button("save").click()
    notice(ui, "已保存")
    assert "在你编辑期间被修改" in ui.dialogs[-1] and target.read_bytes() == b"mine\n"


def test_members_cannot_edit_shared_content(start: Start) -> None:
    ui, server = start({"alpha": "member"})
    write(project_dir(server.base, "alpha") / "shared" / "notes.txt", "old\n")
    enter(ui, "shared")
    ui.open("notes.txt")
    expect(ui.button("edit")).to_be_hidden()
    expect(ui.page.locator("#new-folder")).to_be_hidden()


def test_a_folder_next_to_shared_skills_stays_personal_unless_ticked(start: Start) -> None:
    ui, server = start({"alpha": "admin"})
    write(
        project_dir(server.base, "alpha") / "shared_skills" / "demo" / "SKILL.md",
        SKILL.format(name="demo"),
    )
    page = ui.page
    enter(ui, "skills")
    enter(ui, "demo")
    expect(page.locator("#upload-shared")).to_be_checked()  # the skill itself is shared
    ui.typed = "references"
    page.locator("#new-folder").click()
    expect(ui.row("references")).to_be_visible()
    assert (project_dir(server.base, "alpha") / "shared_skills" / "demo" / "references").is_dir()
    ui.open("SKILL.md")
    ui.button("edit").click()
    ui.area.fill("broken")
    ui.button("save").click()
    notice(ui, "frontmatter")
    expect(ui.area).to_have_value("broken")


def test_a_system_administrator_edits_the_shared_home(start: Start) -> None:
    ui, server = start({"alpha": "member"}, system_admin=True)
    write(server.base / "home" / "shared_home" / ".shared-rc", "old\n")
    open_home(ui)
    ui.edit(".shared-rc")
    ui.area.fill("new\n")
    ui.save()
    notice(ui, "已保存")
    assert "所有项目的所有用户" in ui.dialogs[-1]
    assert (server.base / "home" / "shared_home" / ".shared-rc").read_bytes() == b"new\n"
