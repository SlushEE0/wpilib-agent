"""Human-selected execution root and read scopes."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat


class OperationError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def directory(value: str | Path) -> Path:
    try:
        root = Path(value).expanduser().resolve(strict=True)
        if root.is_dir():
            return root
    except (OSError, RuntimeError, ValueError) as error:
        raise OperationError("INVALID_ARGUMENT", "Workspace must be an existing directory") from error
    raise OperationError("INVALID_ARGUMENT", "Workspace must be an existing directory")


@dataclass(frozen=True)
class Workspace:
    root: Path | None = None
    allow_execution: bool = False

    def select(self, value: str | None = None, *, execute: bool = False) -> Path:
        if execute and (not self.allow_execution or self.root is None):
            raise OperationError("PROJECT_NOT_TRUSTED", "Execution requires a human-selected project and --allow-execution")
        root = directory(value) if value is not None else self.root
        if root is None:
            raise OperationError("INVALID_ARGUMENT", "Specify a workspace or bind the host to a project")
        if execute:
            if root != self.root:
                raise OperationError("PROJECT_NOT_TRUSTED", "Requested workspace differs from the bound project")
            wrapper = root / ("gradlew.bat" if os.name == "nt" else "gradlew")
            try:
                regular = stat.S_ISREG(wrapper.lstat().st_mode)
            except OSError:
                regular = False
            if not regular:
                raise OperationError("PROJECT_NOT_TRUSTED", "Project must have its own regular Gradle wrapper")
        return root
