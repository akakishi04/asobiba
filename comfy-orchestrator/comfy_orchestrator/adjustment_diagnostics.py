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


class InstructionDraftStore:
    """One local pending instruction per exact baseline image, not an edit replay."""

    def __init__(self, data):
        self.data = Path(data)
        self.root = self.data / "image_adjustment_drafts"

    def _path(self, baseline):
        name, digest = baseline.get("name"), baseline.get("sha256")
        if not isinstance(name, str) or not isinstance(digest, str) or len(digest) != 64:
            raise ValueError("基準画像の識別情報がありません")
        key = hashlib.sha256((name + "\0" + digest).encode("utf-8")).hexdigest()
        return self.root / (key + ".json")

    def save(self, baseline, instruction):
        if not isinstance(instruction, str):
            raise TypeError("修正指示は文字列である必要があります")
        target = self._path(baseline)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root,
                                             suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"schema": 1, "baseline": baseline, "instruction": instruction,
                           "updated_at": _now()}, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def load(self, baseline):
        target = self._path(baseline)
        try:
            record = json.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Migrate the last failed plan written before draft persistence
            # existed. Never silently resurrect a deliberately cleared draft.
            return self._recover_legacy(baseline)
        if (not isinstance(record, dict) or record.get("schema") != 1
                or record.get("baseline") != baseline
                or not isinstance(record.get("instruction"), str)):
            raise ValueError("修正指示の保存データが不正です")
        return record["instruction"]

    def _recover_legacy(self, baseline):
        latest = None
        for path in (self.data / "image_adjustments").glob("*/*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (not isinstance(record, dict) or record.get("operation") != "plan"
                    or record.get("baseline") != baseline
                    or not isinstance(record.get("instruction"), str)
                    or not isinstance(record.get("created_at"), str)):
                continue
            if latest is None or record["created_at"] > latest["created_at"]:
                latest = record
        if latest and latest.get("status") in ("failed", "cancelled", "running", "not_completed"):
            return latest["instruction"]
        return ""
