"""One-time credentials for a single file transfer.

A ticket stands for the caller's own credential and one operation, for a few minutes and one use.
The credential itself never leaves the server: it is verified again when the ticket is used, so a
revoked or expired token, or a lost role, stops the transfer too. Tickets are kept in memory, as
the server is a single process.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field

from fast_sandbox.core.errors import Unauthenticated

PREFIX = "fst_"
TTL_SECONDS = 300
MAX_PER_TENANT = 20  # unused tickets of one tenant; the oldest give way


@dataclass(frozen=True)
class Transfer:
    """What a ticket permits."""

    action: str  # "upload" | "download"
    tenant: str
    project: str
    project_id: int
    credential: str | None = field(repr=False)  # None when authentication is disabled
    path: str  # the file or folder to download, or the directory to upload into
    name: str = ""  # of what is uploaded


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class TicketService:
    def __init__(self) -> None:
        self._issued: dict[str, tuple[float, Transfer]] = {}  # by hash of the secret

    def issue(self, transfer: Transfer) -> str:
        now = time.monotonic()
        for key in [k for k, (expires, _) in self._issued.items() if expires <= now]:
            del self._issued[key]
        mine = [k for k, (_, other) in self._issued.items() if other.tenant == transfer.tenant]
        for key in mine[: max(0, len(mine) - MAX_PER_TENANT + 1)]:
            del self._issued[key]
        secret = PREFIX + secrets.token_urlsafe(32)
        self._issued[_hash(secret)] = (now + TTL_SECONDS, transfer)
        return secret

    def redeem(self, secret: str) -> Transfer:
        """Use up a ticket."""
        found = self._issued.pop(_hash(secret), None)
        if found is None or found[0] <= time.monotonic():
            raise Unauthenticated(
                "the transfer command has expired or was used; call the tool again"
            )
        return found[1]
