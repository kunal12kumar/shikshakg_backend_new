"""Versioned prompt registry (plan §12.5: prompts are files `prompts/<name>/vN.md`).

The version and a content hash are recorded on every generation run, so any output can be tied
to the exact prompt text that produced it. Prompt files are data in the repo, reviewed like code;
nothing user-supplied ever becomes a prompt name or version.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(__file__).parent / "prompts"
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION_FILE = re.compile(r"^v(\d+)\.md$")


class PromptNotFoundError(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    version: int
    text: str
    sha256: str

    @property
    def label(self) -> str:
        return f"{self.name}/v{self.version}"


def load_prompt(name: str, version: int | None = None, *, root: Path = DEFAULT_ROOT) -> Prompt:
    """Load a prompt; `version=None` means the highest version on disk."""
    if not _NAME.match(name):
        raise PromptNotFoundError(f"invalid prompt name {name!r}")
    directory = root / name
    available = {
        int(m.group(1)): path
        for path in (directory.iterdir() if directory.is_dir() else [])
        if (m := _VERSION_FILE.match(path.name))
    }
    if not available:
        raise PromptNotFoundError(f"no prompt versions for {name!r}")
    chosen = version if version is not None else max(available)
    if chosen not in available:
        raise PromptNotFoundError(f"prompt {name!r} has no v{chosen} (have {sorted(available)})")
    text = available[chosen].read_text(encoding="utf-8")
    return Prompt(name, chosen, text, hashlib.sha256(text.encode("utf-8")).hexdigest())
