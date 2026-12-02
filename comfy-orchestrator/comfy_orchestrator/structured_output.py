"""Optional strict TOON response decoding; keep Python and JSON internally."""
from __future__ import annotations

import json
import re
from importlib import import_module

from .parameters import OrchestratorError
from .structured_format import _toon

KEY = "structured_output_format"
DEFAULT = "json"
LABELS = {"json": "JSON（従来）", "toon": "TOON", "toon_recover": "TOON + JSON復旧"}
BY_LABEL = {label: key for key, label in LABELS.items()}
MAX_DOCUMENT_CHARS = 4_000_000  # Parser safety bound, not an inference token limit.


class DecodeError(OrchestratorError):
    pass


class SchemaError(OrchestratorError):
    pass


def selected(settings):
    mode = settings.get(KEY, DEFAULT)
    if not isinstance(mode, str) or mode not in LABELS:
        raise OrchestratorError("構造化出力形式は json / toon / toon_recover から選択してください")
    return mode


def wire_format(settings):
    """The configured recovery policy is not itself a wire format."""
    return "json" if selected(settings) == "json" else "toon"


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


def _array_examples(schema):
    """Use the actual encoder to show valid syntax for the requested array fields.

    The examples are syntax illustrations only. Never copy arbitrary values
    into the response, and never expand a large schema into hundreds of rows.
    """
    encoder = _toon()
    samples = []

    def scalar(spec, n):
        if spec.get("enum"):
            return spec["enum"][0]
        kind = spec.get("type")
        if kind == "string":
            return "example" + str(n)
        if kind == "integer":
            return n
        if kind == "number":
            return n + 0.5
        if kind == "boolean":
            return n == 1
        raise ValueError("not a scalar example")

    def visit(spec, name=""):
        if len(samples) >= 5 or not isinstance(spec, dict):
            return
        if spec.get("type") == "array" and name:
            items = spec.get("items", {})
            if not isinstance(items, dict):
                return
            try:
                count = min(2, spec.get("maxItems", 2))
                if items.get("type") == "object":
                    keys = items.get("required", list(items.get("properties", {})))
                    if not keys or len(keys) > 8:
                        return
                    props = items.get("properties", {})
                    rows = [{key: scalar(props[key], n) for key in keys} for n in range(1, count + 1)]
                else:
                    rows = [scalar(items, n) for n in range(1, count + 1)]
                sample = encoder.dumps({name: rows})
                if len(sample) <= 600 and sample not in samples:
                    samples.append(sample)
            except (KeyError, TypeError, ValueError):
                pass
        for key, child in spec.get("properties", {}).items():
            visit(child, key)
        if isinstance(spec.get("items"), dict):
            visit(spec["items"])

    visit(schema)
    return "\n\n".join(samples)


def policy(schema):
    examples = _array_examples(schema)
    nested_example = _toon().dumps({"groups": [{"name": "g1", "members": ["p1"]},
                                               {"name": "g2", "members": ["p2"]}]})
    return (
        "\n\nFINAL OUTPUT FORMAT OVERRIDE: Return exactly ONE TOON document "
        "(Token-Oriented Object Notation), NOT JSON. Any earlier instruction to return "
        "JSON concerns the data fields and types only; this final instruction overrides "
        "the serialization format. No commentary or markdown. Use two spaces per indentation "
        "level, key: value for fields, key: followed by indented fields for objects. "
        "ARRAYS: [N] is an exact item count, not a maximum or a placeholder. "
        "For primitive arrays, place all N comma-separated values on the same line after the colon. "
        "For uniform object arrays, use key[N]{field1,field2,...}: followed by exactly N rows, "
        "each indented two spaces relative to the header, with comma-separated values in column order. "
        "For non-tabular arrays with nested values, use TOON list entries (-) with correctly indented fields, "
        "as in the nested example below. Do not use inline JSON objects or YAML-style primitive bullets. "
        "For a legitimately empty array use key[0]: only. Never emit a nonempty array header without its rows. "
        "Quote strings containing commas, colons, newlines (escaped as \\n), quotes, "
        "leading/trailing whitespace, or strings that look like numbers, booleans or null. "
        'Use double-quoted strings with JSON escapes, e.g. text: "blue hair, red eyes". '
        "Do not enclose the root object in braces. Example of notation only (use the real schema, not these fields):\n"
        "name: example\nitems[2]: one,two\npeople[2]{id,name}:\n  p1,Ada\n  p2,Ben\nempty[0]:\nobject:\n  text: \"a, b\"\n"
        + "\nNested-array syntax example:\n" + nested_example + "\n"
        + ("\nActual encoder syntax examples for fields in this schema (ILLUSTRATIONS ONLY; "
           "replace all values and counts to satisfy the real request and schema):\n"
           + examples + "\n\n" if examples else "")
        + "The following JSON Schema defines the required DATA, not the output syntax. "
        "Preserve field names, required fields, array counts and types exactly.\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def decode(raw, prepared, *, schema_view=None):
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
    return validate_value(value, schema_validator, "TOON", schema_view=schema_view)


def validate_value(value, schema_validator, mode, *, schema_view=None):
    """Validate the schema, optionally on a canonical display-metadata view.

    An opt-in caller may repair display-only metadata before schema validation.
    Return the original parsed data so its domain validator can report repairs.
    All other callers retain the unchanged strict schema contract.
    """
    if not isinstance(value, dict):
        raise SchemaError(f"{mode}のルートはオブジェクトである必要があります")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise SchemaError(f"{mode}出力がJSON互換値ではありません") from exc
    checked = schema_view(value) if schema_view is not None else value
    error = next(schema_validator.iter_errors(checked), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "root"
        raise SchemaError(f"{mode}出力のスキーマ不一致: {path} / {error.validator}: "
                          + error.message[:140])
    return value


def retry_hint(exc):
    """Guide syntax repairs without accepting invalid declared lengths."""
    if isinstance(exc, DecodeError):
        return (" For every primitive array, put all values on its header line; "
                "for every object table, include the column names in braces and exactly N indented data rows. "
                "Use [0]: only for genuinely empty arrays. Regenerate the entire document, not just a header. "
                "Do not change a count to zero to hide missing information.")
    return ""
