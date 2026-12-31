"""A server and a page on it, for tests of projects."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import cast

import pytest
from playwright.sync_api import Browser, BrowserContext, Locator, Page, expect

from tests.conftest import (
    Server,
    add_project,
    free_port,
    make_config,
    serve,
    tenant_dir,
)
from tests.support.ui import Ui, open_page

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
