"""Errors shown to clients. Each has a stable code and a message safe to expose."""

from __future__ import annotations


class SandboxError(Exception):
    code = "ERROR"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.__doc__ or self.code)

    @property
    def message(self) -> str:
        return str(self)


class PathEscape(SandboxError):
    """path leaves the tenant root or goes through a symbolic link"""

    code = "PATH_ESCAPE"


class NotFound(SandboxError):
    """no such file or directory"""

    code = "NOT_FOUND"


class IsDirectory(SandboxError):
    """path is a directory"""

    code = "IS_DIRECTORY"


class NotDirectory(SandboxError):
    """path is not a directory"""

    code = "NOT_DIRECTORY"


class AlreadyExists(SandboxError):
    """target already exists"""

    code = "ALREADY_EXISTS"


class Conflict(SandboxError):
    """the file was changed since it was opened"""

    code = "CONFLICT"


class TooLarge(SandboxError):
    """content exceeds the size limit"""

    code = "TOO_LARGE"


class EditAmbiguous(SandboxError):
    """old_string occurs more than once; set replace_all or add context"""

    code = "EDIT_AMBIGUOUS"


class EditNotFound(SandboxError):
    """old_string does not occur in the file"""

    code = "EDIT_NOT_FOUND"


class ReadOnly(SandboxError):
    """path is read-only"""

    code = "READ_ONLY"


class Protected(SandboxError):
    """this directory is required by the sandbox and cannot be removed or replaced"""

    code = "PROTECTED"


class InvalidName(SandboxError):
    """invalid file name"""

    code = "INVALID_NAME"


class InvalidArgument(SandboxError):
    """invalid argument"""

    code = "INVALID_ARGUMENT"


class SkillInvalid(SandboxError):
    """the skill does not follow the Agent Skills format"""

    code = "SKILL_INVALID"


class SkillLayout(SandboxError):
    """this entry is not allowed in a skills directory"""

    code = "SKILL_LAYOUT"


class QuotaExceeded(SandboxError):
    """quota exceeded"""

    code = "QUOTA_EXCEEDED"


class ExecFailed(SandboxError):
    """the sandbox could not be started"""

    code = "EXEC_FAILED"


class PermissionDenied(SandboxError):
    """the credential does not grant this operation"""

    code = "FORBIDDEN"


class Unauthenticated(SandboxError):
    """authentication failed"""

    code = "UNAUTHENTICATED"
