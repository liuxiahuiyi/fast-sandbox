"""A filtered network namespace provided by pasta (docs/DESIGN.md section 8.9)."""

from __future__ import annotations

import os
import subprocess

DNS_FORWARD = "192.0.2.53"
METADATA = ("169.254.0.0/16", "100.100.100.200/32")
# A rule, consulted before any route: pasta copies the host's routes, and a more specific one
# (169.254.169.254/32 through the gateway, say) would win over a blackhole route.
_BLOCK = (
    'while [ "$1" != -- ]; do ip rule add to "$1" prio 100 blackhole; shift; done; shift; exec "$@"'
)


def host_addresses() -> list[str]:
    result = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "scope", "global"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return [line.split()[3].split("/")[0] for line in result.stdout.splitlines()]


def pasta_prefix(blocked: list[str]) -> list[str]:
    """argv placed before the command to run it behind pasta."""
    argv = ["pasta", "--foreground", "--quiet", "--config-net", "--ipv4-only", "--no-map-gw"]
    argv += ["-t", "none", "-u", "none", "-T", "none", "-U", "none"]
    argv += ["--dns-forward", DNS_FORWARD]
    if os.getuid() == 0:  # otherwise pasta drops to nobody and cannot read the sandbox files
        argv += ["--runas", "0:0"]
    return [*argv, "--", "/bin/sh", "-ec", _BLOCK, "sh", *blocked, "--"]
