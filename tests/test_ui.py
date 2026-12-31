"""The web page in a real browser: the text editor. Needs Google Chrome."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, expect

from tests.conftest import PROJECT, add_project, free_port, make_config, serve
from tests.support.ui import Ui, open_page

pytestmark = pytest.mark.browser


@pytest.fixture
def ui(browser: Browser, tmp_path: Path) -> Iterator[Ui]:
    config = make_config(
        tmp_path, free_port(), auth={"disabled": True}, ui={"enabled": True}, limits={"read_mb": 1}
    )
    add_project(config, PROJECT, members={"dev": "member"})
    for server in serve(config, tmp_path):
        page = browser.new_page()
        view = open_page(page, server.url, tmp_path / "workspace" / "demo" / "tenants" / "dev")
        expect(view.row("tmp")).to_be_visible()
        yield view
        assert view.errors == []
        page.close()


@pytest.mark.parametrize(
    ("original", "saved"),
    [
        (b"a\nb\n", b"x\ny\n"),
        (b"a\r\nb\r\n", b"x\r\ny\r\n"),
        (b"no newline", b"x\ny\n"),
        (b"", b"x\ny\n"),
    ],
)
def test_save_keeps_the_line_endings(ui: Ui, original: bytes, saved: bytes) -> None:
    path = ui.file("f.txt", original)
    ui.edit("f.txt")
    ui.area.fill("x\ny\n")
    ui.save()
    assert path.read_bytes() == saved
    assert ui.dialogs == []


def test_save_twice_and_by_keyboard(ui: Ui) -> None:
    path = ui.file("f.txt", b"one\n")
    ui.edit("f.txt")
    ui.area.fill("two\n")
    ui.save()
    ui.area.fill("three\n")  # the new version is used, so no conflict
    with ui.page.expect_response(lambda r: r.request.method == "PUT"):
        ui.page.keyboard.press("Control+s")
    assert path.read_bytes() == b"three\n" and ui.dialogs == []


def test_mixed_line_endings_ask_first(ui: Ui) -> None:
    path = ui.file("f.txt", b"a\r\nb\n")
    ui.accept = False
    ui.open("f.txt")
    with ui.page.expect_event("dialog"):
        ui.button("edit").click()
    expect(ui.button("edit")).to_be_visible()
    assert ui.area.count() == 0 and len(ui.dialogs) == 1
    ui.accept = True
    ui.button("edit").click()
    ui.area.fill("a\nb\n")
    ui.save()
    assert path.read_bytes() == b"a\nb\n"


def test_conflict_keeps_the_edit_unless_overwriting_is_confirmed(ui: Ui) -> None:
    path = ui.file("f.txt", b"old\n")
    ui.edit("f.txt")
    ui.area.fill("mine\n")
    path.write_bytes(b"agent\n")
    ui.accept = False
    with ui.page.expect_event("dialog"):  # asked only after reading the current version
        ui.save()
    expect(ui.area).to_have_value("mine\n")
    assert path.read_bytes() == b"agent\n" and len(ui.dialogs) == 1
    ui.accept = True
    ui.button("save").click()
    expect(ui.page.locator("#notice")).to_contain_text("已保存")
    assert path.read_bytes() == b"mine\n"


def test_saving_a_deleted_file_does_not_recreate_it(ui: Ui) -> None:
    path = ui.file("f.txt", b"old\n")
    ui.edit("f.txt")
    ui.area.fill("mine\n")
    path.unlink()
    ui.button("save").click()
    expect(ui.page.locator("#notice")).to_have_class("ov-notice ov-notice--error")
    expect(ui.area).to_have_value("mine\n")
    assert not path.exists()


@pytest.mark.parametrize("leave", ["close", "cancel", "other file"])
def test_unsaved_changes_are_not_discarded_silently(ui: Ui, leave: str) -> None:
    path = ui.file("f.txt", b"old\n")
    ui.file("g.txt", b"other\n")
    ui.edit("f.txt")
    ui.area.fill("unsaved\n")
    ui.accept = False
    if leave == "other file":
        ui.row("g.txt").locator("td button").first.click()
    else:
        ui.button(leave).click()
    expect(ui.area).to_have_value("unsaved\n")
    assert len(ui.dialogs) == 1
    ui.accept = True
    if leave == "other file":
        ui.row("g.txt").locator("td button").first.click()
    else:
        ui.button(leave).click()
    expect(ui.area).to_be_hidden()
    assert path.read_bytes() == b"old\n"


def test_leaving_the_page_warns_only_with_unsaved_changes(ui: Ui) -> None:
    blocked = (
        "() => { const e = new Event('beforeunload', {cancelable: true});"
        " window.dispatchEvent(e); return e.defaultPrevented; }"
    )
    ui.file("f.txt", b"old\n")
    ui.edit("f.txt")
    assert not ui.page.evaluate(blocked)
    ui.area.fill("changed")
    assert ui.page.evaluate(blocked)


def test_deleting_the_open_file_closes_the_editor(ui: Ui) -> None:
    ui.file("f.txt", b"old\n")
    ui.edit("f.txt")
    ui.row("f.txt").locator("button", has_text="删除").click()
    expect(ui.page.locator("#preview")).to_be_hidden()


@pytest.mark.parametrize(
    ("name", "data", "editable"),
    [
        ("exact.txt", b"x" * 1024 * 1024, True),
        ("large.txt", b"x" * (1024 * 1024 + 1), False),
        ("blob.dat", b"a\0b", False),
        ("pic.png", b"\x89PNG", False),
    ],
)
def test_edit_button_is_offered_only_for_small_text(
    ui: Ui, name: str, data: bytes, editable: bool
) -> None:
    ui.file("first.txt", b"small\n")
    ui.file(name, data)
    ui.open("first.txt")  # the panel stays open, so a hidden button is not just a hidden panel
    expect(ui.button("edit")).to_be_visible()
    ui.open(name)
    ui.page.wait_for_load_state("networkidle")
    expect(ui.page.locator("#preview")).to_be_visible()
    expect(ui.button("edit")).to_be_visible(visible=editable)


def test_shared_content_has_no_edit_button(ui: Ui) -> None:
    for name in ("shared", "docs"):
        ui.row(name).locator("td button").first.click()
    ui.open("guide.txt")
    ui.page.wait_for_load_state("networkidle")
    expect(ui.button("edit")).to_be_hidden()
