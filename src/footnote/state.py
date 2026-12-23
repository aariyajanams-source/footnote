"""Where the server keeps its local state. Nothing here is ever sent anywhere."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def db(self) -> Path:
        return Path(os.environ.get("FOOTNOTE_DB", self.home / "warehouse.db"))

    @property
    def traces(self) -> Path:
        return self.home / "traces.jsonl"

    @property
    def proposals(self) -> Path:
        return self.home / "proposals.json"

    @property
    def overlay(self) -> Path:
        return self.home / "catalog_overlay.yaml"

    @property
    def query_log(self) -> Path:
        return self.home / "query_log.jsonl"


def resolve_home(home: str | Path | None = None) -> Path:
    h = Path(home) if home else Path(os.environ.get("FOOTNOTE_HOME", Path.home() / ".footnote"))
    h.mkdir(parents=True, exist_ok=True)
    return h
