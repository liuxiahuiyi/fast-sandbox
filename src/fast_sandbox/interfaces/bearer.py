"""Reading the Authorization header. One rule, so that every check agrees on what was sent."""

from __future__ import annotations


def bearer_credential(header: str) -> str | None:
    """The credential of a ``Bearer`` header, or None if there is none."""
    kind, _, credential = header.partition(" ")
    return credential.strip() or None if kind.lower() == "bearer" else None
