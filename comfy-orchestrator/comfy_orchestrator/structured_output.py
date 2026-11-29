"""Optional strict TOON response decoding; keep Python and JSON internally."""
from __future__ import annotations

import json
import re
from importlib import import_module

from .parameters import OrchestratorError
from .structured_format import _toon

KEY = "structured_output_format"
DEFAULT = "json"
LABELS = {"json": "JSON（従来）", "toon": "TOON"}
BY_LABEL = {label: key for key, label in LABELS.items()}
MAX_DOCUMENT_CHARS = 4_000_000  # Parser safety bound, not an inference token limit.


class DecodeError(OrchestratorError):
    pass


class SchemaError(OrchestratorError):
    pass


def selected(settings):
    mode = settings.get(KEY, DEFAULT)
    if not isinstance(mode, str) or mode not in LABELS:
        raise OrchestratorError("構造化出力形式は json / toon から選択してください")
    return mode


def prepare(schema):
    """Fail before inference if the decoder or schema validator is unavailable."""
    decoder = _toon()
    try:
        module = import_module("jsonschema")
    except ImportError as exc:
        raise OrchestratorError(
            'TOON出力にはGUIと同じPython環境で python -m pip install "jsonschema>=4.23,<5" が必要です。run_gui.bat で起動すると自動導入します。'
        ) from exc
    cls = module.Draft202012Validator
    try:
        cls.check_schema(schema)
    except module.exceptions.SchemaError as exc:
        raise OrchestratorError("TOON出力用のホストJSON Schemaが不正です") from exc
    return decoder, cls(schema)


def policy(schema):
    return (
        "\n\nFINAL OUTPUT FORMAT OVERRIDE: Return exactly ONE TOON document "
        "(Token-Oriented Object Notation), NOT JSON. Any earlier instruction to return "
        "JSON concerns the data fields and types only; this final instruction overrides "
        "the serialization format. No commentary or markdown. Use two spaces per indentation "
        "level, key: value for fields, key: followed by indented fields for objects, "
        "key[N]: for arrays (exact declared count), and - for nested array items. "
        "Quote strings containing commas, colons, newlines (escaped as \\n), quotes, "
        "leading/trailing whitespace, or strings that look like numbers, booleans or null. "
        'Use double-quoted strings with JSON escapes, e.g. text: "blue hair, red eyes". '
        "Do not enclose the root object in braces. Example of notation only (use the real schema, not these fields):\n"
        "name: example\nitems[2]: one,two\nobject:\n  text: \"a, b\"\n"
        "The following JSON Schema defines the required DATA, not the output syntax. "
        "Preserve field names, required fields, array counts and types exactly.\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def decode(raw, prepared):
    """Strict syntax + full JSON Schema before the original domain validator."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_DOCUMENT_CHARS:
        raise DecodeError("TOON応答が空、文字列でない、またはデコード安全上限を超えています")
    # Allow only a fence surrounding the entire document. Never extract a
    # substring from commentary or fall back to JSON/strict=False.
    fenced = re.fullmatch(r"\s*\x60{3}(?:toon)?[ \t]*\r?\n(.*?)\r?\n\x60{3}[ \t]*\s*", raw, re.S | re.I)
    text = (fenced.group(1) if fenced else raw).strip("\r\n")
    if text.lstrip().startswith("{"):
        raise DecodeError("TOON出力を指定しましたがJSONオブジェクト形式が返りました")
    decoder, schema_validator = prepared
    try:
        value = decoder.loads(text, strict=True)
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        line = getattr(exc, "line", None)
        suffix = f"（{line}行目）" if type(line) is int else ""
        raise DecodeError("TOONデコード失敗" + suffix + ": " + str(exc)[:160]) from exc
    if not isinstance(value, dict):
        raise SchemaError("TOONのルートはオブジェクトである必要があります")
    error = next(schema_validator.iter_errors(value), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "root"
        raise SchemaError(f"TOON出力のスキーマ不一致: {path} / {error.validator}: "
                          + error.message[:140])
    return value
