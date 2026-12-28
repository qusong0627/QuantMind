"""Task-local output transport. User processes receive no Redis credentials."""

from __future__ import annotations

import json
import os
from pathlib import Path


MAX_RESULT_BYTES = 16 * 1024 * 1024


class FileSink:
    def __init__(self, directory: str):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)

    def expire(self, *args, **kwargs):
        pass

    def rpush(self, key, value):
        path = self.root / "events.jsonl"
        if path.exists() and path.stat().st_size > 512 * 1024:
            return
        with path.open("a", encoding="utf-8") as stream:
            stream.write(str(value)[:16384] + "\n")

    def hset(self, key, *, mapping):
        path = self.root / "status.json"
        try:
            previous = (
                json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            )
        except (ValueError, OSError):
            previous = {}
        previous.update(mapping)
        path.write_text(json.dumps(previous), encoding="utf-8")

    def set(self, key, value, **kwargs):
        content = value if isinstance(value, bytes) else str(value).encode("utf-8")
        if len(content) > MAX_RESULT_BYTES:
            raise ValueError(
                f"Strategy result exceeds the output limit ({len(content)} > {MAX_RESULT_BYTES} bytes)"
            )
        (self.root / "result.json").write_bytes(content)


def sandbox_sink():
    directory = os.getenv("USER_CODE_OUTPUT_DIR")
    return FileSink(directory) if directory else None
