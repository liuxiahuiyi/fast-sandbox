"""A server and a page on it, for tests of the files page."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import cast

import pytest
from playwright.sync_api import Browser, BrowserContext, expect

from tests.conftest import (
    PROJECT,
    Server,
    add_project,
    free_port,
    make_config,
    serve,
)
from tests.support.ui import Ui, open_page

Start = Callable[..., tuple[Ui, Server]]


@pytest.fixture
def start(browser: Browser, tmp_path: Path) -> Iterator[Start]:
    """``start(admin=False, **config)`` serves a fresh server and opens the page."""
    running: list[tuple[Generator[Server], BrowserContext, Ui]] = []

    def begin(admin: bool = False, **sections: dict[str, object]) -> tuple[Ui, Server]:
        sections.setdefault("auth", {"disabled": True, "admins": ["dev"] if admin else []})
        sections.setdefault("ui", {"enabled": True})
        config = make_config(tmp_path, free_port(), **sections)
        add_project(config, PROJECT, members={"dev": "member"})
        generator = cast(Generator[Server], serve(config, tmp_path))
        server = next(generator)
        context = browser.new_context(accept_downloads=True)
        view = open_page(
            context.new_page(), server.url, tmp_path / "workspace" / "demo" / "tenants" / "dev"
        )
        running.append((generator, context, view))
        return view, server

    yield begin
    for generator, context, view in running:
        assert view.errors == []
        context.close()
        generator.close()


def ready(ui: Ui) -> Ui:
    expect(ui.row("tmp")).to_be_visible()
    return ui


def notice(ui: Ui, text: str, *, error: bool = False) -> None:
    box = ui.page.locator("#notice")
    expect(box).to_contain_text(text)
    expect(box).to_have_class("ov-notice ov-notice--error" if error else "ov-notice")
