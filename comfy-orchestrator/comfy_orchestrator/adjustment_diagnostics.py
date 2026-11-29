"""Local, atomic operation records for image adjustment; independent of Undo."""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _now():
    return datetime.now(timezone.utc).isoformat()


def image_identity(path):
    """Describe an immutable input without storing another copy or its bytes."""
    if path is None:
        return None
    path = Path(path)
    digest = None
    try:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        pass
    return {"name": path.name, "sha256": digest}


class AdjustmentDiagnostics:
    """One JSON per attempted plan or generation, including interrupted ones."""

    def __init__(self, data, group_id, source_history_id):
        # Only internal UUIDs become directory / file names.
        if uuid.UUID(group_id).hex != group_id:
            raise ValueError("invalid adjustment group")
        self.root = Path(data) / "image_adjustments" / group_id
        self.group_id = group_id
        self.source_history_id = source_history_id

    def start(self, operation, **fields):
        return {
            "schema": 1, "operation_id": uuid.uuid4().hex,
            "group_id": self.group_id, "source_history_id": self.source_history_id,
            "operation": operation, "status": "running",
            "created_at": _now(), **copy.deepcopy(fields),
        }

    def write(self, record):
        identifier = record["operation_id"]
        if uuid.UUID(identifier).hex != identifier or record["group_id"] != self.group_id:
            raise ValueError("invalid adjustment operation")
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / (identifier + ".json")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root,
                                             suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({**record, "updated_at": _now()}, stream,
                          ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush()
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
