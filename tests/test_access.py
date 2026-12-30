"""The path rules, table driven, without a file system."""

from __future__ import annotations

import pytest

from fast_sandbox.core import errors
from fast_sandbox.core.access import PathRules, Source
from fast_sandbox.core.paths import split

RULES = PathRules(
    home=("home", "svc"),
    shared_skills={"pdf"},
    shared_home={".tool"},
)


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("/", Source.OWN),
        ("/a/b", Source.OWN),
        ("/skills", Source.OWN),
        ("/skills/mine/SKILL.md", Source.OWN),
        ("/skills/pdf", Source.SHARED_SKILL),
        ("/shared", Source.SHARED),
        ("/home", Source.OWN),
        ("/home/svc", Source.HOME),
        ("/home/svc/.tool/token", Source.SHARED_HOME),
        ("/home/svc/.other", Source.HOME),
    ],
)
def test_resolve(path: str, source: Source) -> None:
    assert RULES.resolve(split(path)).source is source


@pytest.mark.parametrize(
    ("operation", "path", "error"),
    [
        ("resolve", "/usr/bin", errors.NotFound),
        ("writable", "/etc/passwd", errors.InvalidName),
        ("writable", "/shared/a", errors.ReadOnly),
        ("writable", "/skills/pdf/SKILL.md", errors.ReadOnly),
        ("writable", "/a/.fs-tmp-x", errors.InvalidName),
        ("check_delete", "/", errors.Protected),
        ("check_delete", "/skills", errors.Protected),
        ("check_delete", "/home", errors.Protected),
        ("check_delete", "/home/svc", errors.Protected),
        ("check_delete", "/skills/mine/SKILL.md", errors.SkillInvalid),
        ("check_file", "/home/svc", errors.IsDirectory),
        ("check_file", "/skills/loose-file", errors.SkillLayout),
        ("check_file", "/skills/Bad/SKILL.md", errors.SkillInvalid),
        ("check_file", "/skills/mine/extra.txt", errors.SkillLayout),
        ("check_file", "/skills/mine/scripts", errors.SkillLayout),
        ("check_directory", "/skills/mine", errors.SkillLayout),
        ("check_directory", "/skills/mine/other", errors.SkillLayout),
    ],
)
def test_refused(operation: str, path: str, error: type[errors.SandboxError]) -> None:
    with pytest.raises(error):
        getattr(RULES, operation)(split(path))


def test_requirements_of_skill_writes() -> None:
    _, skill_md = RULES.check_file(split("/skills/mine/SKILL.md"))
    assert skill_md.skill_md_of == "mine" and not skill_md.requires_skill
    _, script = RULES.check_file(split("/skills/mine/scripts/a.sh"))
    assert script.requires_skill == "mine" and script.executable
    assert RULES.check_directory(split("/skills/mine/assets"))[1] == "mine"
    assert not RULES.check_file(split("/a.txt"))[1].executable
