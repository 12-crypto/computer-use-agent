"""
artifact/serialization.py
=========================
Helpers for loading and saving artifacts as JSON files on disk.
"""

from __future__ import annotations

import json
from pathlib import Path

from .schema import Artifact


def load_artifact(path: str | Path) -> Artifact:
    """Load and validate an artifact from a JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return Artifact.model_validate(data)


def save_artifact(artifact: Artifact, path: str | Path) -> None:
    """Serialize an artifact to a JSON file (pretty-printed)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        artifact.model_dump_json(indent=2),
        encoding="utf-8",
    )
