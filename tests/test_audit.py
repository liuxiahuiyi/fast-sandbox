from __future__ import annotations

import json
from pathlib import Path

from fast_sandbox.adapters.audit.jsonl import JsonlAudit


def test_rotation_keeps_a_bounded_number_of_files(tmp_path: Path) -> None:
    audit = JsonlAudit(tmp_path / "audit.jsonl", max_bytes=500, keep=2)
    for index in range(50):
        audit.write({"n": index, "pad": "x" * 100})
    audit.close()
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2"]
    assert all((tmp_path / name).stat().st_mode & 0o777 == 0o640 for name in files)


def test_secrets_are_redacted(tmp_path: Path) -> None:
    audit = JsonlAudit(tmp_path / "audit.jsonl", max_bytes=10_000, keep=1)
    command = "curl -H 'Authorization: Bearer abc123' x --password hunter2 API_TOKEN=zzz9"
    audit.write({"args": {"command": command}})
    audit.close()
    text = (tmp_path / "audit.jsonl").read_text()
    for secret in ("abc123", "hunter2", "zzz9"):
        assert secret not in text


def test_a_record_with_a_lone_surrogate_is_still_written(tmp_path: Path) -> None:
    audit = JsonlAudit(tmp_path / "audit.jsonl", max_bytes=10_000, keep=1)
    audit.write({"path": "a\udcffb", "name": "项目"})
    audit.close()
    (record,) = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert record["path"].startswith("a") and record["name"] == "项目"
