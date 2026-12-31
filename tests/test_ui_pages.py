"""The web page in a real browser: browsing, preview, upload, delete, tokens and login."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sqlite3
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, Route, expect

from fast_sandbox.adapters.storage.sql import SqlSessions, create_database
from fast_sandbox.services.authentication import SessionService
from tests.conftest import (
    SKILL,
    Server,
    write,
)
from tests.support.ui import Ui
from tests.support.ui_pages import Start, notice, ready, start

__all__ = ["start"]

pytestmark = pytest.mark.browser


def enter(ui: Ui, *folders: str) -> None:
    ui.page.locator("#breadcrumb button").first.click()
    expect(ui.row("tmp")).to_be_visible()
    walked = ""
    for name in folders:
        walked += f"/{name}"
        ui.row(name).locator("td button").first.click()
        expect(ui.page.locator("#breadcrumb")).to_contain_text(
            re.compile(".*".join(map(re.escape, walked.split("/")[1:])))
        )


def delete_button(ui: Ui, name: str) -> Any:
    return ui.row(name).locator("button", has_text="删除")


# -- browsing and preview -------------------------------------------------------


def test_listing_navigation_and_tree(start: Start) -> None:
    ui = ready(start()[0])
    for hidden in ("usr", "etc", "proc"):
        expect(ui.row(hidden)).to_have_count(0)
    write(ui.root / "a" / "b" / "deep.txt", "x" * 2048)
    ui.page.locator("#refresh").click()
    # Until the new listing arrives, a row "containing a" would be some other folder.
    expect(
        ui.page.locator("#entries").get_by_role("button", name="📁 a", exact=True)
    ).to_be_visible()
    enter(ui, "a", "b")
    expect(ui.row("deep.txt")).to_contain_text("2.0 KB")
    ui.page.locator("#breadcrumb button", has_text="a").click()
    expect(ui.row("b")).to_be_visible()

    tree = ui.page.locator("#tree button")
    tree.filter(has_text="shared").click()
    expect(ui.row("docs")).to_be_visible()
    expect(ui.row("docs")).to_contain_text("只读")
    expect(tree.filter(has_text="docs")).to_be_visible()  # expanded
    tree.filter(has_text="shared").click()  # a second click on the open folder collapses it
    expect(tree.filter(has_text="docs")).to_have_count(0)


def test_empty_folder_and_links(start: Start) -> None:
    ui = ready(start()[0])
    (ui.root / "empty").mkdir()
    (ui.root / "link").symlink_to("/etc")
    ui.page.locator("#refresh").click()
    expect(ui.row("link").locator("td button").first).to_be_disabled()
    enter(ui, "empty")
    expect(ui.page.locator("#entries")).to_contain_text("空目录")


def test_preview_of_text_long_binary_and_image(start: Start) -> None:
    ui = ready(start()[0])
    body = ui.page.locator("#preview-body")
    ui.file("t.txt", b"first\nsecond\n")
    ui.open("t.txt")
    expect(body).to_have_text("    1  first\n    2  second", use_inner_text=True)
    ui.file("long.txt", b"line\n" * 2500)
    ui.open("long.txt")
    expect(body).to_contain_text("仅显示前 2000 行")
    ui.file("blob.dat", b"a\0b")
    ui.open("blob.dat")
    expect(body).to_contain_text("二进制文件")
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )
    ui.file("dot.png", png)
    ui.open("dot.png")
    ui.page.wait_for_function("() => document.querySelector('#preview-body img')?.naturalWidth")
    ui.page.locator("#preview-close").click()
    expect(ui.page.locator("#preview")).to_be_hidden()


def test_names_and_content_are_never_interpreted_as_html(start: Start) -> None:
    ui = ready(start()[0])
    name = "<img src=x onerror=window.pwned=1>.txt"
    ui.file(name, b"<script>window.pwned=1</script>")
    write(ui.root / "skills" / "bad" / "SKILL.md", "---\nname: <b>\n---\n")
    ui.open(name)
    expect(ui.page.locator("#preview-body")).to_contain_text("<script>")
    enter(ui, "skills")
    expect(ui.row("bad")).to_contain_text("skill 无效")
    assert ui.page.evaluate("() => window.pwned") is None
    assert ui.page.locator("#entries img, #preview-body script").count() == 0


def test_only_invalid_skills_are_marked(start: Start) -> None:
    ui = ready(start()[0])
    write(ui.root / "skills" / "good" / "SKILL.md", SKILL.format(name="good"))
    write(ui.root / "skills" / "broken" / "SKILL.md", "nothing")
    enter(ui, "skills")
    expect(ui.row("broken").locator(".ov-badge--error")).to_have_attribute(
        "title", re.compile("frontmatter")
    )
    expect(ui.row("good").locator(".ov-badge")).to_have_count(0)
    expect(ui.row("pdf-tools").locator(".ov-badge")).to_have_text("只读")


def test_download(start: Start) -> None:
    ui = ready(start()[0])
    ui.file("报告 1.txt", b"content")
    with ui.page.expect_download() as waiting:
        ui.row("报告 1.txt").locator("a", has_text="下载").click()
    assert waiting.value.suggested_filename == "报告 1.txt"
    assert Path(waiting.value.path()).read_bytes() == b"content"


# -- creating, uploading, deleting ----------------------------------------------


def test_new_folder(start: Start) -> None:
    ui = ready(start()[0])
    ui.accept = False
    sent: list[str] = []
    ui.page.on("request", lambda r: sent.append(r.url))
    with ui.page.expect_event("dialog"):
        ui.page.locator("#new-folder").click()
    ui.page.wait_for_timeout(300)
    assert not [
        url for url in sent if "/api/v1/projects/demo/dirs" in url
    ]  # cancelling creates nothing
    assert not (ui.root / "null").exists()
    ui.accept, ui.typed = True, "made"
    ui.page.locator("#new-folder").click()
    expect(ui.row("made")).to_be_visible()
    assert (ui.root / "made").is_dir()
    ui.page.locator("#new-folder").click()
    notice(ui, "already exists", error=True)


def pick(ui: Ui, tmp_path: Path, files: dict[str, bytes], control: str = "upload-input") -> None:
    source = tmp_path / "source"
    for name, data in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
    if control == "folder-input":
        chosen: Any = source / next(iter(files)).split("/")[0]
    else:
        chosen = [source / name for name in files]
    ui.page.locator(f"#{control}").set_input_files(chosen)


def test_upload_and_overwrite(start: Start, tmp_path: Path) -> None:
    ui = ready(start()[0])
    pick(ui, tmp_path, {"one.txt": b"1", "two.txt": b"2"})
    notice(ui, "上传完成")
    assert (ui.root / "one.txt").read_bytes() == b"1" and (ui.root / "two.txt").exists()
    ui.accept = False
    with ui.page.expect_event("dialog"):
        pick(ui, tmp_path, {"one.txt": b"new"})
    notice(ui, "上传完成")
    assert (ui.root / "one.txt").read_bytes() == b"1" and "覆盖" in ui.dialogs[-1]
    ui.accept = True
    with ui.page.expect_response(lambda r: "overwrite=true" in r.url):
        pick(ui, tmp_path, {"one.txt": b"new"})
    assert (ui.root / "one.txt").read_bytes() == b"new"


def test_upload_over_the_limit_keeps_the_warning(start: Start, tmp_path: Path) -> None:
    ui = ready(start(limits={"upload_mb": 1})[0])
    pick(ui, tmp_path, {"big.bin": b"x" * (1024 * 1024 + 1), "ok.txt": b"1"})
    expect(ui.row("ok.txt")).to_be_visible()
    ui.page.wait_for_timeout(300)
    notice(ui, "big.bin", error=True)
    assert not (ui.root / "big.bin").exists()


def test_upload_failure_is_shown(start: Start, tmp_path: Path) -> None:
    ui = ready(start()[0])
    enter(ui, "skills")
    pick(ui, tmp_path, {"loose.txt": b"1"})
    notice(ui, "skills", error=True)


def test_folder_upload(start: Start, tmp_path: Path) -> None:
    ui = ready(start()[0])
    files = {"proj/a.txt": b"1", "proj/sub/b.txt": b"2"}
    ui.accept = False
    with ui.page.expect_event("dialog"):
        pick(ui, tmp_path, files, "folder-input")
    assert not (ui.root / "proj").exists()
    ui.accept = True
    pick(ui, tmp_path, files, "folder-input")
    notice(ui, "上传完成")
    assert (ui.root / "proj" / "sub" / "b.txt").read_bytes() == b"2"
    assert "你的目录" in ui.dialogs[-1] and "整体替换" in ui.dialogs[-1]


def test_folder_over_the_limit_is_not_sent(start: Start, tmp_path: Path) -> None:
    ui = ready(start(limits={"upload_mb": 1})[0])
    half = b"x" * 600_000
    pick(ui, tmp_path, {"big/a": half, "big/b": half}, "folder-input")
    notice(ui, "超过上传大小上限", error=True)
    assert ui.dialogs == [] and not (ui.root / "big").exists()


def test_delete_asks_and_protects_required_folders(start: Start) -> None:
    ui = ready(start()[0])
    write(ui.root / "doomed" / "f.txt", "x")
    ui.page.locator("#refresh").click()
    for required in ("skills", "shared", "tmp"):
        expect(delete_button(ui, required)).to_have_count(0)
    ui.accept = False
    delete_button(ui, "doomed").click()
    assert "全部内容" in ui.dialogs[-1] and (ui.root / "doomed").exists()
    ui.accept = True
    delete_button(ui, "doomed").click()
    expect(ui.row("doomed")).to_have_count(0)
    assert not (ui.root / "doomed").exists()


# -- shared content -------------------------------------------------------------


def test_ordinary_users_cannot_change_shared_content(start: Start) -> None:
    ui = ready(start()[0])
    expect(ui.page.locator("#user")).not_to_contain_text("系统管理员")
    enter(ui, "shared")
    for control in ("#upload", "#upload-folder", "#new-folder", "#shared-option"):
        expect(ui.page.locator(control)).to_be_hidden()
    expect(delete_button(ui, "docs")).to_have_count(0)
    enter(ui, "skills")
    expect(ui.page.locator("#upload-folder")).to_be_visible()
    expect(ui.page.locator("#shared-option")).to_be_hidden()
    expect(delete_button(ui, "pdf-tools")).to_have_count(0)


def test_administrator_uploads_and_deletes_shared_content(start: Start, tmp_path: Path) -> None:
    ui, server = start(admin=True)
    ready(ui)
    expect(ui.page.locator("#user")).to_contain_text("系统管理员")
    box = ui.page.locator("#upload-shared")
    expect(ui.page.locator("#shared-option")).to_be_hidden()  # the root is not shared

    enter(ui, "shared")
    expect(box).to_be_checked()
    expect(box).to_be_disabled()
    expect(ui.page.locator("#upload")).to_be_visible()  # as shared uploads only
    pick(ui, tmp_path, {"one.txt": b"one"}, "upload-input")
    expect(ui.row("one.txt")).to_contain_text("只读")
    assert (server.base / "workspace" / "demo" / "shared" / "one.txt").read_bytes() == b"one"
    assert "上传 one.txt 到项目 demo 的项目共享内容 /shared" in ui.dialogs[-1]
    pick(ui, tmp_path, {"team/a.md": b"hi"}, "folder-input")
    expect(ui.row("team")).to_be_visible()
    assert (server.base / "workspace" / "demo" / "shared" / "team" / "a.md").read_bytes() == b"hi"
    assert "项目共享内容" in ui.dialogs[-1]

    enter(ui, "skills")
    expect(box).not_to_be_checked()  # personal unless asked
    box.check()
    pick(ui, tmp_path, {"review/SKILL.md": SKILL.format(name="review").encode()}, "folder-input")
    expect(ui.row("review")).to_contain_text("只读")
    assert (server.base / "workspace" / "demo" / "shared_skills" / "review" / "SKILL.md").exists()

    delete_button(ui, "review").click()
    expect(ui.row("review")).to_have_count(0)
    assert "项目成员" in ui.dialogs[-1]
    assert not (server.base / "workspace" / "demo" / "shared_skills" / "review").exists()


# -- access tokens --------------------------------------------------------------


def check_client_setups(page: Page, url: str, secret: str) -> None:
    """Every tool gets the address and the token in its own format."""
    bearer = {"Authorization": f"Bearer {secret}", "X-Project": "demo"}
    header = f'--header "Authorization: Bearer {secret}" --header "X-Project: demo"'
    shown = page.locator("#token-command")

    def choose(name: str) -> str:
        tab = page.locator("#token-clients button").get_by_text(name, exact=True)
        tab.click()
        expect(tab).to_have_class(re.compile("--active"))
        expect(page.locator("#token-clients .ov-tabs__item--active")).to_have_count(1)
        return shown.inner_text()

    expect(shown).to_have_text(f"claude mcp add --transport http sandbox {url} {header}")
    assert choose("OpenCode") == (
        f'opencode mcp add sandbox --url {url} --header "Authorization=Bearer {secret}" '
        '--header "X-Project=demo"'
    )
    assert tomllib.loads(choose("Codex")) == {
        "mcp_servers": {"sandbox": {"url": url, "http_headers": bearer}}
    }
    command, _, quoted = choose("Trae CLI").partition(" '")
    assert command == "trae-cli mcp add-json sandbox"
    assert json.loads(quoted.removesuffix("'")) == {"type": "http", "url": url, "headers": bearer}
    expect(page.locator("#token-hint")).to_contain_text("在终端运行")
    expect(page.locator("#token-clients button")).to_have_text(
        ["Claude Code", "Codex", "OpenCode", "Trae CLI"]
    )
    expect(page.locator("#tokens")).to_be_visible()  # these tabs do not switch the page view


def test_create_list_and_revoke_a_token(start: Start) -> None:
    ui, server = start()
    ready(ui)
    page: Page = ui.page
    page.locator('[data-view="tokens"]').click()
    page.fill('#token-form input[name="name"]', "laptop")
    page.fill('#token-form input[name="days"]', "7")
    page.check('input[value="sandbox:execute"]')
    page.uncheck('input[value="sandbox:files.write"]')
    page.locator("#token-form button").click()
    expect(page.locator("#token-value")).to_contain_text("fsb_")
    secret = page.locator("#token-value").inner_text()
    assert secret.startswith("fsb_")
    check_client_setups(page, f"{server.url}/mcp", secret)
    row = page.locator("#token-list tr", has_text="laptop")
    expect(row).to_contain_text("execute, files.read")

    ui.accept = False
    row.locator("button", has_text="撤销").click()
    expect(row.locator("button", has_text="撤销")).to_be_visible()
    ui.accept = True
    row.locator("button", has_text="撤销").click()
    expect(row).to_contain_text("已撤销")
    expect(row.locator("button")).to_have_count(0)

    page.reload()  # the secret is not kept anywhere
    page.locator('[data-view="tokens"]').click()
    expect(page.locator("#token-secret")).to_be_hidden()
    assert secret not in page.content()


def test_expired_token_and_refused_creation(start: Start) -> None:
    ui, server = start()
    ready(ui)
    page = ui.page
    page.locator('[data-view="tokens"]').click()
    page.fill('#token-form input[name="name"]', "old")
    page.locator("#token-form button").click()
    expect(page.locator("#token-list tr")).to_have_count(1)
    with contextlib.closing(sqlite3.connect(server.base / "db" / "fs.db")) as db, db:
        db.execute("update access_tokens set expires_at = 1")
    page.locator('[data-view="files"]').click()
    page.locator('[data-view="tokens"]').click()
    expect(page.locator("#token-list tr")).to_contain_text("已过期")
    for checkbox in page.locator('input[name="scope"]').all():
        checkbox.uncheck()
    page.fill('#token-form input[name="name"]', "none")
    page.locator("#token-form button").click()
    notice(ui, "scopes", error=True)
    expect(page.locator("#token-list tr")).to_have_count(1)


# -- login and logout -----------------------------------------------------------

LOGIN: dict[str, object] = {
    "login": "oidc",
    "oidc_issuer": "https://idp.invalid",
    "oidc_client_id": "x",
}


def sign_in(ui: Ui, server: Server) -> None:
    async def create() -> str:
        engine = create_database(server.base / "db" / "fs.db")
        try:
            return await SessionService(SqlSessions(engine)).create("dev")
        finally:
            await engine.dispose()

    # Another thread: the browser driver runs an event loop in this one.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        value = pool.submit(asyncio.run, create()).result()
    ui.page.context.add_cookies([{"name": "fs_session", "value": value, "url": server.url}])
    ui.page.reload()


def test_login_page_logout_and_expired_session(start: Start) -> None:
    ui, server = start(auth={}, ui=LOGIN)
    page = ui.page
    login = page.locator("#login")
    expect(login).to_be_visible()
    expect(login.locator("a")).to_have_attribute("href", "/home/login")
    expect(page.locator("#logout")).to_be_hidden()
    page.locator('[data-view="tokens"]').click()  # tabs do nothing before login
    expect(page.locator("#tokens")).to_be_hidden()

    sign_in(ui, server)
    ready(ui)
    page.locator("#logout").click()
    expect(login).to_be_visible()
    expect(page.locator("#files")).to_be_hidden()

    sign_in(ui, server)
    ready(ui)
    page.context.clear_cookies()  # the session ends while the page is open
    page.locator("#refresh").click()
    expect(login).to_be_visible()
    expect(page.locator("#files")).to_be_hidden()


def test_never_expiring_tokens_are_not_offered_by_default(start: Start) -> None:
    ui, _ = start()
    ready(ui)
    ui.page.locator('[data-view="tokens"]').click()
    expect(ui.page.locator("#token-days")).to_be_visible()
    expect(ui.page.locator("#token-forever")).to_be_hidden()


def test_token_that_never_expires(start: Start) -> None:
    ui, _ = start(auth={"disabled": True, "pat_allow_never": True})
    ready(ui)
    page = ui.page
    page.locator('[data-view="tokens"]').click()
    page.fill('#token-form input[name="name"]', "forever")
    page.check("#token-forever")
    expect(page.locator("#token-days")).to_be_disabled()
    page.locator("#token-form button").click()
    expect(page.locator("#token-list tr", has_text="forever")).to_contain_text("永不过期")
    page.uncheck("#token-forever")
    expect(page.locator("#token-days")).to_be_enabled()


# -- responses that arrive out of order -----------------------------------------


def hold(ui: Ui, pattern: str) -> list[Any]:
    """Keep requests matching ``pattern`` unanswered until ``release``."""
    held: list[Any] = []
    ui.page.route(re.compile(pattern), held.append)
    return held


def release(ui: Ui, held: list[Any]) -> None:
    with ui.page.expect_response(lambda r: r.url == held[0].request.url):
        held[0].continue_()
    ui.page.wait_for_timeout(300)


def test_a_slow_folder_does_not_replace_a_newer_one(start: Start) -> None:
    ui = ready(start()[0])
    write(ui.root / "slow" / "s.txt", "s")
    write(ui.root / "fast" / "f.txt", "f")
    ui.page.locator("#refresh").click()
    held = hold(ui, r"api/v1/projects/demo/list\?path=%2Fslow$")
    ui.row("slow").locator("td button").first.click()
    ui.row("fast").locator("td button").first.click()
    expect(ui.row("f.txt")).to_be_visible()
    release(ui, held)
    expect(ui.row("f.txt")).to_be_visible()
    expect(ui.page.locator("#breadcrumb")).to_contain_text("fast")
    expect(ui.row("s.txt")).to_have_count(0)


def test_a_slow_preview_does_not_mix_into_a_newer_one(start: Start) -> None:
    ui = ready(start()[0])
    ui.file("slow.txt", b"SLOW")
    ui.file("fast.txt", b"FAST")
    held = hold(ui, r"api/v1/projects/demo/read\?path=%2Fslow")
    ui.row("slow.txt").locator("td button").first.click()
    ui.open("fast.txt")
    body = ui.page.locator("#preview-body")
    expect(body).to_contain_text("FAST")
    release(ui, held)
    expect(body).not_to_contain_text("SLOW")
    expect(ui.page.locator("#preview-name")).to_have_text("/fast.txt")


def test_a_slow_editor_is_not_opened_over_another_file(start: Start) -> None:
    ui = ready(start()[0])
    ui.file("slow.txt", b"SLOW")
    ui.file("fast.txt", b"FAST")
    ui.open("slow.txt")
    held = hold(ui, r"api/v1/projects/demo/content\?path=%2Fslow")
    ui.page.locator("#preview-edit").click()
    ui.open("fast.txt")
    release(ui, held)
    expect(ui.page.locator("#preview-body textarea")).to_have_count(0)
    expect(ui.page.locator("#preview-body")).to_contain_text("FAST")
    expect(ui.page.locator("#preview-save")).to_be_hidden()


def test_downloading_a_folder(start: Start) -> None:
    ui = ready(start()[0])
    write(ui.root / "box" / "a.txt", "a")
    ui.page.locator("#refresh").click()
    with ui.page.expect_download() as download:
        ui.row("box").get_by_role("button", name="下载").click()
    assert download.value.suggested_filename == "box.zip"
    with zipfile.ZipFile(download.value.path()) as archive:
        assert archive.read("box/a.txt") == b"a"
    notice(ui, "已下载 box.zip")


def test_a_refused_folder_download_is_shown_on_the_page(start: Start) -> None:
    ui = ready(start(limits={"upload_mb": 1})[0])
    write(ui.root / "big" / "f", "x" * (1024 * 1024 + 1))
    ui.page.locator("#refresh").click()
    ui.row("big").get_by_role("button", name="下载").click()
    notice(ui, "the folder is larger than", error=True)
    expect(ui.row("big")).to_be_visible()  # still on the page


@pytest.mark.parametrize("control", ["upload-input", "folder-input"])
def test_an_upload_finishing_elsewhere_keeps_the_folder_now_open(
    start: Start, tmp_path: Path, control: str
) -> None:
    ui = ready(start()[0])
    write(ui.root / "a" / "keep", "x")
    write(ui.root / "b" / "there", "x")
    ui.page.locator("#refresh").click()
    ui.row("a").locator("td button").first.click()
    expect(ui.row("keep")).to_be_visible()
    held: list[Route] = []
    ui.page.route(re.compile(r"/(upload|tree)[?]"), lambda route: held.append(route))
    name = "team/new.txt" if control == "folder-input" else "new.txt"
    pick(ui, tmp_path, {name: b"n"}, control)
    for _ in range(100):
        if held:
            break
        ui.page.wait_for_timeout(50)
    ui.page.locator("#breadcrumb button").first.click()
    ui.row("b").locator("td button").first.click()
    expect(ui.row("there")).to_be_visible()
    held[0].continue_()
    notice(ui, "上传完成")
    ui.page.wait_for_timeout(300)
    expect(ui.row("there")).to_be_visible()  # still in /b
    expect(ui.row("keep")).to_have_count(0)


def test_the_edit_button_waits_for_the_preview(start: Start) -> None:
    ui = ready(start()[0])
    ui.file("first.txt", b"one")
    ui.file("second.txt", b"two")
    ui.open("first.txt")
    expect(ui.button("edit")).to_be_visible()
    held: list[Route] = []
    ui.page.route(re.compile(r"/read[?]"), lambda route: held.append(route))
    ui.open("second.txt")
    expect(ui.button("edit")).to_be_hidden()
    for _ in range(100):
        if held:
            break
        ui.page.wait_for_timeout(50)
    held[0].continue_()
    ui.button("edit").click()
    expect(ui.area).to_have_value("two")
    expect(ui.page.locator("#preview-body pre")).to_have_count(0)


def test_the_choice_of_a_shared_upload_lasts_while_the_folder_stays_open(
    start: Start, tmp_path: Path
) -> None:
    ui, _ = start(admin=True)
    ready(ui)
    enter(ui, "skills")
    box = ui.page.locator("#upload-shared")
    expect(box).not_to_be_checked()
    box.check()
    ui.page.locator("#refresh").click()
    ui.page.wait_for_timeout(500)
    expect(box).to_be_checked()
    ui.page.locator("#breadcrumb button").first.click()
    enter(ui, "skills")
    expect(box).not_to_be_checked()  # a new visit starts with the caller's own files
    box.check()
    box.uncheck()
    ui.page.locator("#refresh").click()
    ui.page.wait_for_timeout(500)
    expect(box).not_to_be_checked()
