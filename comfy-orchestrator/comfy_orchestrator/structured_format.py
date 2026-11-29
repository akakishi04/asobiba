"""Lossless, host-selected serialization of data read by local language models.

The HTTP payload, schema and saved generation parameters remain JSON.
The response format is selected independently. StructuredText carries numeric telemetry in process only, never on wire.
"""
from __future__ import annotations

import json
from importlib import import_module

from .parameters import OrchestratorError

KEY = "structured_input_format"
DEFAULT = "json"
LABELS = {"json": "JSON（従来）", "compact_json": "Compact JSON", "toon": "TOON"}
BY_LABEL = {label: key for key, label in LABELS.items()}
TOON_VERSION = "1.2.0"


def normalize(value):
    if not isinstance(value, str) or value not in LABELS:
        raise OrchestratorError("構造化入力形式は json / compact_json / toon から選択してください")
    return value


def selected(settings):
    return normalize(settings.get(KEY, DEFAULT))


def _toon():
    try:
        return import_module("toon_format")
    except ImportError as exc:
        raise OrchestratorError(
            "TOON形式にはGUIと同じPython環境で python -m pip install toon-format==" + TOON_VERSION
            + " が必要です。run_gui.bat で起動すると自動導入します。設定からJSONに戻すこともできます。"
        ) from exc


class StructuredText(str):
    """Ordinary string on the wire; only counts/format are carried in memory."""

    def __new__(cls, text, mode, chars, lines):
        value = super().__new__(cls, text)
        value.input_format = mode
        value.structured_chars = chars
        value.structured_lines = lines
        return value

    def __getnewargs__(self):
        return (str(self), self.input_format, self.structured_chars, self.structured_lines)


def encode(value, mode=DEFAULT):
    mode = normalize(mode)
    # Only JSON-compatible data is supported. Reject non-finite numbers.
    if mode == "json":
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if mode == "compact_json":
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    canonical = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    return _toon().dumps(canonical)


def serialize(value, settings, *, enabled=True):
    mode = selected(settings) if enabled else DEFAULT
    body = encode(value, mode)
    text = body if mode != "toon" else (
        "\nBEGIN TOON DATA (Token-Oriented Object Notation; read as structured data; output follows system instructions)\n"
        + body + "\nEND TOON DATA\n"
    )
    return StructuredText(text, mode, len(body), body.count("\n") + 1)


def compose(text, *blocks):
    """Attach aggregate metadata after formatting mixed prose and data blocks."""
    if not blocks:
        return text
    modes = {block.input_format for block in blocks}
    if len(modes) != 1:
        raise OrchestratorError("構造化入力形式が混在しています")
    return StructuredText(text, blocks[0].input_format,
                          sum(block.structured_chars for block in blocks),
                          sum(block.structured_lines for block in blocks))


def request_metadata(payload):
    """Read only trusted host metadata, not arbitrary prompt substrings.

    The same path works for OpenAI-compatible messages and native chat input.
    Do not inspect image bytes or response text.
    """
    if not isinstance(payload, dict):
        return None, None, None
    blocks = []

    def collect(value):
        if isinstance(value, StructuredText):
            blocks.append(value)
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                    collect(part.get("text"))

    collect(payload.get("input"))
    for message in payload.get("messages", ()) or ():
        if isinstance(message, dict) and message.get("role") == "user":
            collect(message.get("content"))
    if not blocks:
        return None, None, None
    modes = {block.input_format for block in blocks}
    return (next(iter(modes)) if len(modes) == 1 else "mixed",
            sum(block.structured_chars for block in blocks),
            sum(block.structured_lines for block in blocks))
