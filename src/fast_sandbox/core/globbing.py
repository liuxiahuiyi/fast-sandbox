"""Glob matching on virtual paths: ``**`` spans directories, ``*`` and ``?`` do not.

Patterns come from untrusted callers, so they are matched segment by segment instead of
being compiled into one regular expression that could backtrack exponentially.
"""

from __future__ import annotations

import re
from fnmatch import translate
from functools import cache

from fast_sandbox.core.errors import InvalidArgument

MAX_PATTERN = 512
MAX_ALTERNATIVES = 64
_BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")


def _expand(pattern: str) -> list[str]:
    done: list[str] = []
    todo = [pattern]
    while todo:
        current = todo.pop()
        found = _BRACES.search(current)
        if not found:
            done.append(current)
        else:
            head, tail = current[: found.start()], current[found.end() :]
            todo += [head + option + tail for option in found.group(1).split(",")]
        if len(done) + len(todo) > MAX_ALTERNATIVES:
            raise InvalidArgument("glob pattern has too many alternatives")
    return done


class Glob:
    def __init__(self, pattern: str) -> None:
        if len(pattern) > MAX_PATTERN:
            raise InvalidArgument("glob pattern is too long")
        self._alternatives = [
            [None if part == "**" else re.compile(translate(part)) for part in option.split("/")]
            for option in _expand(pattern)
        ]

    def matches(self, parts: tuple[str, ...]) -> bool:
        return any(_match(segments, parts) for segments in self._alternatives)


def _match(segments: list[re.Pattern[str] | None], parts: tuple[str, ...]) -> bool:
    @cache
    def go(i: int, j: int) -> bool:
        if i == len(segments):
            return j == len(parts)
        segment = segments[i]
        if segment is None:  # a trailing ** needs at least one component
            if i == len(segments) - 1:
                return j < len(parts)
            return go(i + 1, j) or (j < len(parts) and go(i, j + 1))
        return j < len(parts) and bool(segment.match(parts[j])) and go(i + 1, j + 1)

    return go(0, 0)
