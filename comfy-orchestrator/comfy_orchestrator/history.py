"""Local SQLite history for ComfyUI runs, with durable I2I reference snapshots.

Only files beneath the application's own output directory are indexed.
The database and reference copies live under data/, which must be git-ignored.
No images or prompt content are sent to external storage by this module.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .asset_store import save_snapshot


class HistoryError(ValueError):
    """Invalid or unavailable history data."""


@dataclass(frozen=True)
class HistoryEntry:
    id: str
    created_at: str
    prompt_id: str
    workflow_id: str
    kind: str
    request_text: str
    parameters: dict[str, Any]
    images: tuple[Path, ...]
    reference_image: Path | None
    legacy: bool = False
    mask_image: Path | None = None
    pose_image: Path | None = None
    composition_image: Path | None = None
    prompt_profile: str | None = None
    character_references: tuple[Path, ...] = ()
    character_traits: str | None = None
    character_analysis: dict | None = None
    favorite: bool = False
    archived: bool = False
    comparison_group_id: str | None = None
    comparison_index: int | None = None

    @property
    def first_image(self) -> Path | None:
        return self.images[0] if self.images else None


@dataclass(frozen=True)
class HistoryQuery:
    text: str = ""
    kind: str = "all"
    favorite_only: bool = False
    archived: bool = False
    oldest_first: bool = False
    offset: int = 0
    limit: int = 50
    group_comparisons: bool = False


def history_display_key(entry):
    return ("g:" + entry.comparison_group_id if entry.comparison_group_id
            else "e:" + entry.id)


@dataclass(frozen=True)
class HistoryPage:
    query: HistoryQuery
    entries: tuple[HistoryEntry, ...]
    total: int
    offset: int

    @property
    def display_count(self):
        if self.query.group_comparisons:
            return len({history_display_key(entry) for entry in self.entries})
        return len(self.entries)


class HistoryStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.data = self.root / "data"
        self.outputs = self.root / "outputs"
        self.database = self.data / "history.sqlite3"
        self.data.mkdir(parents=True, exist_ok=True)
        self.outputs.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.database, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            # sqlite3's own context manager commits/rolls back but does not close.
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS generations (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    prompt_id TEXT NOT NULL UNIQUE,
                    workflow_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    request_text TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    images_json TEXT NOT NULL,
                    reference_file TEXT,
                    legacy INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {row[1] for row in con.execute("PRAGMA table_info(generations)")}
            for column in (
                "mask_file", "pose_file", "composition_file", "prompt_profile",
                "character_files_json", "character_data_json", "comparison_group_id",
            ):
                if column not in columns:
                    con.execute(f"ALTER TABLE generations ADD COLUMN {column} TEXT")
            if "comparison_index" not in columns:
                con.execute("ALTER TABLE generations ADD COLUMN comparison_index INTEGER")
            con.execute("CREATE INDEX IF NOT EXISTS history_comparison_idx "
                        "ON generations(comparison_group_id, comparison_index)")
            for name in ("favorite", "archived"):
                if name not in columns:
                    con.execute(f"ALTER TABLE generations ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
            con.execute(
                "CREATE INDEX IF NOT EXISTS history_visible_idx "
                "ON generations(archived, created_at DESC, id DESC)"
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS history_recent_idx "
                "ON generations(created_at DESC, id DESC)"
            )

    @staticmethod
    def _child_path(root: Path, relative: str) -> Path:
        if not isinstance(relative, str) or not relative:
            raise HistoryError("履歴に不正なファイルパスが含まれています")
        target = (root / relative).resolve()
        if not target.is_relative_to(root.resolve()):
            raise HistoryError("履歴の画像パスが保存領域の外を指しています")
        return target

    def _relative_output(self, path: Path) -> str:
        absolute = path.resolve()
        if not absolute.is_relative_to(self.outputs):
            raise HistoryError("出力画像はアプリのoutputsフォルダに保存してください")
        if not absolute.is_file():
            raise HistoryError(f"履歴へ登録する画像が見つかりません: {absolute}")
        return absolute.relative_to(self.outputs).as_posix()

    def record(
        self, *,
        prompt_id: str,
        workflow_id: str,
        kind: str,
        request_text: str,
        parameters: dict,
        images: list[Path],
        reference_image: Path | None = None,
        mask_image: Path | None = None,
        pose_image: Path | None = None,
        composition_image: Path | None = None,
        prompt_profile: str | None = None,
        character_references: tuple[Path, ...] | list[Path] = (),
        character_traits: str | None = None,
        character_analysis: dict | None = None,
        comparison_group_id: str | None = None,
        comparison_index: int | None = None,
    ) -> HistoryEntry:
        if comparison_group_id is not None or comparison_index is not None:
            import re
            if (not isinstance(comparison_group_id, str) or re.fullmatch(r"[0-9a-f]{32}", comparison_group_id) is None
                    or type(comparison_index) is not int or not 0 <= comparison_index < 4 or kind != "t2i"):
                raise HistoryError("画像比較グループ情報が不正です")
        if not isinstance(parameters, dict):
            raise HistoryError("履歴の生成設定はJSONオブジェクトである必要があります")
        if not images:
            raise HistoryError("出力画像がない生成結果は履歴に登録できません")
        if not prompt_id or not workflow_id:
            raise HistoryError("prompt_idとworkflow_idが必要です")
        if prompt_profile is not None and (
            not isinstance(prompt_profile, str) or len(prompt_profile) > 64
        ):
            raise HistoryError("プロンプト方式が不正です")
        from .character_refs import validate_character_selection
        if character_references or character_traits is not None or character_analysis is not None:
            if character_traits is None:
                raise HistoryError("キャラ参照履歴には確定特徴が必要です")
            try:
                refs, approved = validate_character_selection(character_references, character_analysis, character_traits)
            except (ValueError, RuntimeError, TypeError, OSError) as exc:
                raise HistoryError(str(exc)) from exc
            character_data_json = json.dumps(
                {"approved_traits": approved, "analysis": character_analysis},
                ensure_ascii=False,
            )
        else:
            refs = ()
            character_data_json = None
        image_names = [self._relative_output(Path(x)) for x in images]
        row_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        copied: list[Path] = []

        def snapshot_asset(source: Path | None, folder_name: str) -> str | None:
            if source is None:
                return None
            source = Path(source).resolve()
            if not source.is_file() or source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                raise HistoryError(f"保存する画像がないか、対応していない形式です: {source}")
            if source.stat().st_size > 40 * 1024 * 1024:
                raise HistoryError("履歴の参照画像は40MB以下にしてください")
            folder = self.data / folder_name
            folder.mkdir(parents=True, exist_ok=True)
            snapshot = folder / (row_id + source.suffix.lower())
            # Never copy over the same path if a reference is already archived.
            save_snapshot(source, snapshot, self.data / "asset_pool")
            copied.append(snapshot)
            return snapshot.relative_to(self.data).as_posix()

        try:
            reference_file = snapshot_asset(reference_image, "references")
            mask_file = snapshot_asset(mask_image, "masks")
            pose_file = snapshot_asset(pose_image, "poses")
            composition_file = snapshot_asset(composition_image, "compositions")
            character_files = []
            for idx, source in enumerate(refs, 1):
                # Distinct filenames per image; avoid overwriting if the user
                # selects several PNG files for the same character.
                source = Path(source)
                folder = self.data / "characters"
                folder.mkdir(parents=True, exist_ok=True)
                snapshot = folder / f"{row_id}_{idx}{source.suffix.lower()}"
                save_snapshot(source, snapshot, self.data / "asset_pool")
                copied.append(snapshot)
                character_files.append(snapshot.relative_to(self.data).as_posix())
        except Exception:
            for file in copied:
                file.unlink(missing_ok=True)
            raise

        try:
            with self._connection() as con:
                con.execute(
                    """INSERT INTO generations
                    (id,created_at,prompt_id,workflow_id,kind,request_text,
                     parameters_json,images_json,reference_file,legacy,mask_file,pose_file,composition_file,prompt_profile,character_files_json,character_data_json,comparison_group_id,comparison_index)
                    VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                    (
                        row_id, now, prompt_id, workflow_id, kind, request_text,
                        json.dumps(parameters, ensure_ascii=False),
                        json.dumps(image_names, ensure_ascii=False),
                        reference_file, mask_file, pose_file, composition_file,
                        prompt_profile,
                        json.dumps(character_files) if refs else None,
                        character_data_json, comparison_group_id, comparison_index,
                    ),
                )
        except Exception:
            for file in copied:
                file.unlink(missing_ok=True)
            raise
        result = self.get(row_id)
        assert result is not None
        return result

    def record_frame(self, *, source: Path, frame: int, image: Path, source_history_id=None) -> HistoryEntry:
        """Index a derived still without inventing generation parameters or a seed."""
        from .output_collection import VIDEO_EXTENSIONS
        if (type(frame) is not int or frame < 1 or source.suffix.lower() not in VIDEO_EXTENSIONS
                or image.suffix.lower() != ".png"):
            raise HistoryError("動画フレームの保存情報が不正です")
        source_name = self._relative_output(source)
        image_name = self._relative_output(image)
        row_id = uuid.uuid4().hex
        parameters = {"material_source": source_name, "material_frame": frame}
        if source_history_id is not None:
            parameters["material_source_history_id"] = str(source_history_id)
        with self._connection() as con:
            con.execute("""
                INSERT INTO generations
                (id,created_at,prompt_id,workflow_id,kind,request_text,
                 parameters_json,images_json,reference_file,legacy)
                VALUES (?,?,?,?,?,?,?,?,NULL,1)
            """, (row_id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "frame:" + row_id, "material_frame", "frame", f"{source.name} / {frame}f",
                  json.dumps(parameters, ensure_ascii=False), json.dumps([image_name])))
        return self.get(row_id)

    def _read_row(self, row: sqlite3.Row) -> HistoryEntry:
        try:
            relative_images = json.loads(row["images_json"])
            parameters = json.loads(row["parameters_json"])
            if not isinstance(relative_images, list) or not isinstance(parameters, dict):
                raise ValueError("invalid JSON structure")
            images = tuple(self._child_path(self.outputs, p) for p in relative_images)
            reference = (
                self._child_path(self.data, row["reference_file"])
                if row["reference_file"] else None
            )
            mask = (
                self._child_path(self.data, row["mask_file"])
                if row["mask_file"] else None
            )
            pose = (
                self._child_path(self.data, row["pose_file"])
                if row["pose_file"] else None
            )
            composition = (
                self._child_path(self.data, row["composition_file"])
                if row["composition_file"] else None
            )
            character_files = (
                json.loads(row["character_files_json"])
                if row["character_files_json"] else []
            )
            if not isinstance(character_files, list) or len(character_files) > 4:
                raise ValueError("invalid character refs")
            characters = tuple(
                self._child_path(self.data, name) for name in character_files
            )
            character_data = (
                json.loads(row["character_data_json"])
                if row["character_data_json"] else None
            )
            if character_data is not None and (
                not isinstance(character_data, dict)
                or not isinstance(character_data.get("approved_traits"), str)
                or (character_data.get("analysis") is not None
                    and not isinstance(character_data.get("analysis"), dict))
                or (bool(characters) != (character_data.get("analysis") is not None))
            ):
                raise ValueError("invalid character sheet")
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"保存した履歴が壊れています: {row['id']}") from exc
        return HistoryEntry(
            id=row["id"], created_at=row["created_at"],
            prompt_id=row["prompt_id"], workflow_id=row["workflow_id"],
            kind=row["kind"], request_text=row["request_text"],
            parameters=parameters, images=images,
            reference_image=reference, legacy=bool(row["legacy"]),
            mask_image=mask, pose_image=pose,
            composition_image=composition,
            prompt_profile=row["prompt_profile"] or None,
            character_references=characters,
            character_traits=(
                character_data["approved_traits"] if character_data else None
            ),
            character_analysis=(
                character_data["analysis"] if character_data else None
            ),
            favorite=bool(row["favorite"]), archived=bool(row["archived"]),
            comparison_group_id=row["comparison_group_id"], comparison_index=row["comparison_index"],
        )

    def list_entries(self, limit: int = 200) -> list[HistoryEntry]:
        if not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise HistoryError("履歴の取得件数は1～2000です")
        with self._connection() as con:
            rows = con.execute(
                "SELECT * FROM generations ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._read_row(row) for row in rows]

    def query_entries(self, query: HistoryQuery, *, select_id=None) -> HistoryPage:
        """Search all indexed history, including rows outside the recent window."""
        from .workflow_registry import VIDEO_KINDS
        from .long_video_plan import LONG_VIDEO_ID
        if (not isinstance(query, HistoryQuery) or not isinstance(query.text, str)
                or len(query.text) > 1000 or query.kind not in
                ("all", "image", "video", "continuous", "frame", "legacy")
                or type(query.offset) is not int or query.offset < 0
                or type(query.limit) is not int or not 1 <= query.limit <= 200
                or type(query.group_comparisons) is not bool):
            raise HistoryError("履歴の検索条件が不正です")
        where = ["archived = ?"]
        values = [int(query.archived)]
        if query.favorite_only:
            where.append("favorite = 1")
        if query.kind == "continuous":
            where.append("workflow_id = ?")
            values.append(LONG_VIDEO_ID)
        elif query.kind == "video":
            where.append("kind IN (" + ",".join("?" for _ in VIDEO_KINDS) + ") AND workflow_id <> ?")
            values.extend(sorted(VIDEO_KINDS))
            values.append(LONG_VIDEO_ID)
        elif query.kind == "image":
            where.append("kind IN ('t2i','i2i','inpaint','pose')")
        elif query.kind in ("frame", "legacy"):
            where.append("kind = ?")
            values.append(query.kind)
        for word in query.text.split()[:32]:
            # Literal substring search: %, _ and quotes are not SQL wildcards.
            where.append("""instr(lower(request_text || ' ' || parameters_json || ' ' ||
                         images_json || ' ' || workflow_id || ' ' ||
                         coalesce(prompt_profile, '') || ' ' || coalesce(character_data_json, '')), lower(?)) > 0""")
            values.append(word)
        clause = " AND ".join("(" + item + ")" for item in where)
        direction = "ASC" if query.oldest_first else "DESC"
        order = f"created_at {direction}, id {direction}"
        with self._connection() as con:
            # One read transaction gives the count and page the same snapshot.
            con.execute("BEGIN")
            if query.group_comparisons:
                return self._query_grouped(con, query, clause, values, direction, select_id)
            total = con.execute("SELECT COUNT(*) FROM generations WHERE " + clause, values).fetchone()[0]
            offset = min(query.offset // query.limit * query.limit,
                         ((total - 1) // query.limit * query.limit) if total else 0)
            if select_id:
                target = con.execute(f"""SELECT position FROM (
                    SELECT id, row_number() OVER (ORDER BY {order}) AS position
                    FROM generations WHERE {clause}
                ) WHERE id = ?""", [*values, select_id]).fetchone()
                if target is not None:
                    offset = (target["position"] - 1) // query.limit * query.limit
            rows = con.execute(f"SELECT * FROM generations WHERE {clause} "
                               f"ORDER BY {order} LIMIT ? OFFSET ?",
                               [*values, query.limit, offset]).fetchall()
        return HistoryPage(query, tuple(self._read_row(row) for row in rows), total, offset)

    def _query_grouped(self, con, query, clause, values, direction, select_id):
        """Page groups, not individual outputs. Filters still apply to each child."""
        cte = f"""WITH matched AS (
            SELECT *, CASE WHEN comparison_group_id IS NOT NULL AND comparison_group_id <> ''
                THEN 'g:' || comparison_group_id ELSE 'e:' || id END AS display_key
            FROM generations WHERE {clause}
        ), groups AS (
            SELECT display_key, MAX(created_at) AS latest FROM matched GROUP BY display_key
        ), ordered AS (
            SELECT display_key, row_number() OVER (ORDER BY latest {direction}, display_key {direction}) AS position
            FROM groups
        ) """
        total = con.execute(cte + "SELECT COUNT(*) FROM groups", values).fetchone()[0]
        offset = min(query.offset // query.limit * query.limit,
                     ((total - 1) // query.limit * query.limit) if total else 0)
        if select_id:
            target = con.execute(cte + """SELECT o.position FROM ordered o JOIN matched m
                ON o.display_key=m.display_key WHERE m.id=?""", [*values, select_id]).fetchone()
            if target:
                offset = (target[0] - 1) // query.limit * query.limit
        rows = con.execute(cte + """SELECT m.* FROM ordered o JOIN matched m
            ON o.display_key=m.display_key WHERE o.position>? AND o.position<=?
            ORDER BY o.position, m.comparison_index, m.created_at, m.id""",
            [*values, offset, offset + query.limit]).fetchall()
        return HistoryPage(query, tuple(self._read_row(row) for row in rows), total, offset)

    def set_flags(self, ids, *, favorite=None, archived=None):
        """Atomic reversible metadata changes only; no output is moved or deleted."""
        if isinstance(ids, str):
            raise HistoryError("履歴IDの一覧を指定してください")
        ids = tuple(dict.fromkeys(ids))
        if not ids or len(ids) > 200 or any(not isinstance(key, str) or not key for key in ids):
            raise HistoryError("履歴を1～200件選択してください")
        fields = {name: value for name, value in (("favorite", favorite), ("archived", archived))
                  if value is not None}
        if not fields or any(type(value) is not bool for value in fields.values()):
            raise HistoryError("履歴フラグが不正です")
        marks = ",".join("?" for _ in ids)
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            found = con.execute(f"SELECT COUNT(*) FROM generations WHERE id IN ({marks})", ids).fetchone()[0]
            if found != len(ids):
                raise HistoryError("一部の履歴が見つかりません")
            assignments = ", ".join(name + "=?" for name in fields)
            con.execute(f"UPDATE generations SET {assignments} WHERE id IN ({marks})",
                        [*(int(value) for value in fields.values()), *ids])

    def list_character_entries(self, limit: int = 200) -> list[HistoryEntry]:
        """Confirmed character text, even if its original images are missing."""
        if not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise HistoryError("履歴の取得件数は1～2000です")
        with self._connection() as con:
            rows = con.execute(
                "SELECT * FROM generations WHERE character_data_json IS NOT NULL "
                "ORDER BY created_at DESC, id DESC LIMIT ?", (limit,),
            ).fetchall()
        entries = []
        from .character_refs import normalize_approved
        for row in rows:
            try:
                entry = self._read_row(row)
                normalize_approved(entry.character_traits)
                entries.append(entry)
            except (ValueError, TypeError, RuntimeError, OSError):
                continue
        return entries

    def get(self, entry_id: str) -> HistoryEntry | None:
        with self._connection() as con:
            row = con.execute("SELECT * FROM generations WHERE id = ?", (entry_id,)).fetchone()
        return self._read_row(row) if row is not None else None

    def comparison_entries(self, group_id: str) -> tuple[HistoryEntry, ...]:
        with self._connection() as con:
            rows = con.execute("SELECT * FROM generations WHERE comparison_group_id = ? "
                               "ORDER BY comparison_index, created_at, id", (group_id,)).fetchall()
        return tuple(self._read_row(row) for row in rows)

    def find_by_prompt_id(self, prompt_id: str) -> HistoryEntry | None:
        with self._connection() as con:
            row = con.execute("SELECT * FROM generations WHERE prompt_id = ?", (prompt_id,)).fetchone()
        return self._read_row(row) if row is not None else None

    def import_legacy_outputs(self, limit: int = 500) -> int:
        """Index images saved before this feature without inventing generation settings.

        Legacy entries are viewable and comparable, but are not reproducible.
        They are never overwritten, moved, or deleted.
        """
        if not 1 <= limit <= 2000:
            raise HistoryError("インポート上限は1～2000です")
        # Only scan files already present when the import began. Normal output
        # downloads create files with a later mtime and record them separately.
        import time
        scan_started = time.time()
        extensions = {".png", ".jpg", ".jpeg", ".webp"}
        with self._connection() as con:
            previous = con.execute("SELECT images_json FROM generations").fetchall()
        indexed: set[str] = set()
        for row in previous:
            try:
                indexed.update(json.loads(row["images_json"]))
            except (ValueError, TypeError):
                continue
        # Incomplete journaled collections belong to their original generation.
        # Do not import their files as unrelated legacy entries after a restart.
        for record_path in (self.data / "jobs").glob("*/record.json"):
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    continue
                for field in ("downloaded_outputs", "reserved_outputs"):
                    values = record.get(field)
                    if isinstance(values, dict):
                        indexed.update(value for value in values.values() if isinstance(value, str))
            except (OSError, ValueError, TypeError):
                continue
        imported = 0
        candidates = []
        for f in self.outputs.iterdir():
            # Already indexed direct children need no stat/resolve operation.
            if f.name in indexed or f.suffix.lower() not in extensions:
                continue
            try:
                if not f.is_file():
                    continue
                modified = f.stat().st_mtime
            except FileNotFoundError:
                continue
            if modified < scan_started:
                candidates.append((modified, f))
        candidates.sort(key=lambda item: item[0], reverse=True)
        # One database transaction instead of hundreds of fsyncs at GUI launch.
        with self._connection() as con:
            for modified, image in candidates:
                if imported >= limit:
                    break
                relative = self._relative_output(image)
                if relative in indexed:
                    continue
                row_id = uuid.uuid4().hex
                con.execute(
                    """INSERT INTO generations
                    (id,created_at,prompt_id,workflow_id,kind,request_text,
                     parameters_json,images_json,reference_file,legacy)
                    VALUES (?,?,?,?,?,?,?,?,?,1)""",
                    (
                        row_id,
                        datetime.fromtimestamp(modified, timezone.utc).isoformat(timespec="seconds"),
                        "legacy:" + row_id,
                        "unknown", "legacy", "以前の生成画像（設定情報なし）",
                        "{}", json.dumps([relative]), None,
                    ),
                )
                indexed.add(relative)
                imported += 1
        return imported
