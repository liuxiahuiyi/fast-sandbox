"""A page of the web UI in a browser, with helpers shared by the browser tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Dialog, Error, Locator, Page, expect


@dataclass
class Ui:
    page: Page
    root: Path
    accept: bool = True  # how the next confirmation dialogs are answered
    typed: str = ""  # what is entered into the next prompt
    dialogs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def answer(self, dialog: Dialog) -> None:
        self.dialogs.append(dialog.message)
        if self.accept:
            dialog.accept(self.typed)
        else:
            dialog.dismiss()

    def fail(self, error: Error) -> None:
        self.errors.append(str(error))

    def file(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.write_bytes(data)
        self.page.locator("#refresh").click()
        expect(self.row(name)).to_be_visible()
        return path

    def row(self, name: str) -> Locator:
        return self.page.locator("#entries tr", has_text=name)

    def open(self, name: str) -> None:
        self.row(name).locator("td button").first.click()
        expect(self.page.locator("#preview-name")).to_contain_text(name)

    def button(self, name: str) -> Locator:
        return self.page.locator(f"#preview-{name}")

    @property
    def area(self) -> Locator:
        return self.page.locator(".ov-preview__editor")

    def edit(self, name: str) -> None:
        self.open(name)
        self.button("edit").click()
        expect(self.area).to_be_visible()

    def save(self) -> None:
        with self.page.expect_response(lambda r: r.request.method == "PUT"):
            self.button("save").click()


def open_page(page: Page, url: str, root: Path) -> Ui:
    page.set_default_timeout(10_000)
    view = Ui(page, root)
    page.on("pageerror", view.fail)
    page.on("dialog", view.answer)
    page.goto(f"{url}/home")
    return view
