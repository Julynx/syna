"""Line-based file reading and editing helpers shared by the agent tools.

Files round-trip byte-exactly: reads decode with `surrogateescape`, so
bytes that are not valid UTF-8 survive an unrelated edit untouched (the
numbered display maps them to U+FFFD, matching the old behavior), and
writes re-encode the same way. Content is split on `\\n` only, matching
`grep -n` and shell line tools. Each line's own newline style is
remembered and restored on write: uniform files keep their style, and a
file with mixed endings keeps every unchanged line's original ending
while lines produced by an edit inherit the ending of the line they
replace or follow.

Edit operations are flat objects with an `operation` discriminator and
the operation's payload fields at the top level. Validation collects
every detected problem and raises one informative ValueError before any
file is written.
"""

from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from typing import Any

_READ_ENCODING = "utf-8"
_ROUNDTRIP_ERRORS = "surrogateescape"

DIFF_MAX_CHARS = 2000
MAX_REPORTED_PROBLEMS = 20
ERROR_HEADER = "Invalid edit_file call; no changes were written."


def _value_type_name(value: object) -> str:
    """Name a JSON value's type for validation errors."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


OPERATION_FIELDS: dict[str, tuple[str, ...]] = {
    "create": ("text",),
    "insert_above": ("line", "text"),
    "replace": ("line", "text"),
    "delete": ("line",),
    "replace_string": ("old_string", "new_string"),
}
VALID_OPERATION_NAMES = ", ".join(OPERATION_FIELDS)

OPERATION_EXAMPLES = {
    "create": '{"operation": "create", "text": "..."}',
    "insert_above": '{"operation": "insert_above", "line": 3, "text": "..."}',
    "replace": '{"operation": "replace", "line": [45, 47], "text": "..."}',
    "delete": '{"operation": "delete", "line": [45, 47]}',
    "replace_string": (
        '{"operation": "replace_string", "old_string": "...", "new_string": "..."}'
    ),
}

LEGACY_FIELD_NAMES = {
    "lines": "text",
    "insert_lines": "text",
    "replace_with_lines": "text",
    "line_num": "line",
    "line_num_or_range": "line",
}


def _build_field_owners() -> dict[str, tuple[str, ...]]:
    """Map each payload field to the operations that accept it."""
    owners: dict[str, list[str]] = {}
    for operation, fields in OPERATION_FIELDS.items():
        for field in fields:
            owners.setdefault(field, []).append(operation)
    return {field: tuple(names) for field, names in owners.items()}


FIELD_OWNERS = _build_field_owners()


def _operation_object_schema(
    operation: str, field_schemas: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Build one flat operation object schema."""
    properties: dict[str, Any] = {
        "operation": {
            "type": "string",
            "enum": [operation],
            "description": f"Operation type: {operation}.",
        }
    }
    properties.update(field_schemas)
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": ["operation", *field_schemas],
    }


_TEXT_SCHEMA = {
    "type": "string",
    "description": (
        "Text as one string; embedded newlines become separate lines. "
        "One trailing newline is ignored."
    ),
}
_CREATE_TEXT_SCHEMA = {
    "type": "string",
    "description": (
        "Complete file text as one string. Non-empty text gets a trailing "
        "newline when it lacks one."
    ),
}
_LINE_RANGE_SCHEMA = {
    "description": (
        "1-based line number or inclusive [start, end] range in the file "
        "before this call."
    ),
    "oneOf": [
        {"type": "integer", "minimum": 1},
        {
            "type": "array",
            "items": {"type": "integer", "minimum": 1},
            "minItems": 2,
            "maxItems": 2,
        },
    ],
}
_INSERT_LINE_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "description": "1-based line number to insert above in the file before this call.",
}
_OPERATIONS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "items": {
        "oneOf": [
            _operation_object_schema("create", {"text": _CREATE_TEXT_SCHEMA}),
            _operation_object_schema(
                "insert_above", {"line": _INSERT_LINE_SCHEMA, "text": _TEXT_SCHEMA}
            ),
            _operation_object_schema(
                "replace", {"line": _LINE_RANGE_SCHEMA, "text": _TEXT_SCHEMA}
            ),
            _operation_object_schema("delete", {"line": _LINE_RANGE_SCHEMA}),
            _operation_object_schema(
                "replace_string",
                {
                    "old_string": {
                        "type": "string",
                        "description": (
                            "Exact text to find once after line operations; "
                            "must be non-empty."
                        ),
                    },
                    "new_string": {
                        "type": "string",
                        "description": "Replacement text for old_string.",
                    },
                },
            ),
        ]
    },
}

ARGUMENT_SCHEMA_OVERRIDES = {("edit_file", "operations"): _OPERATIONS_SCHEMA}


def _read_lines(file) -> tuple[list[str], list[str], bool]:
    """Read a file as editable lines; return (lines, crlf_flags, ends_on_newline).

    The split is on `\\n` alone; each line's trailing `\\r` is stripped and
    recorded in `crlf_flags` ("" or "\\r", one entry per line), so line
    numbers and content match what `grep -n` reports. A final empty line
    is not produced for files that end on a newline.
    """
    raw = Path(file).read_bytes().decode(_READ_ENCODING, errors=_ROUNDTRIP_ERRORS)
    if raw == "":
        return [], [], False
    ends_on_newline = raw.endswith("\n")
    body = raw[:-1] if ends_on_newline else raw
    lines = body.split("\n")
    flags = ["\r" if line.endswith("\r") else "" for line in lines]
    lines = [line[:-1] if flag else line for line, flag in zip(lines, flags)]
    return lines, flags, ends_on_newline


def _write_content(file, lines: list[str], flags: list[str], ends_on_newline: bool):
    """Write lines back, restoring each line's own newline style."""
    pieces = []
    last_index = len(lines) - 1
    for index, line in enumerate(lines):
        piece = line
        if index != last_index or ends_on_newline:
            piece += "\r\n" if flags[index] else "\n"
        pieces.append(piece)
    Path(file).write_bytes(
        "".join(pieces).encode(_READ_ENCODING, errors=_ROUNDTRIP_ERRORS)
    )


def _display_safe(text: str) -> str:
    """Map undecodable-byte surrogates to U+FFFD for display only."""
    return text.encode("utf-8", errors="surrogatepass").decode(
        "utf-8", errors="replace"
    )


def with_line_numbers(lines, start=1, limit=1000):
    """Render editable lines with 1-based numbers, `limit` lines from `start`.

    `read_file` prepends the file's total line count; this renders the
    requested window only.
    """
    start -= 1
    window = list(enumerate(lines[start : start + limit], start=start + 1))

    max_lines_digits = len(str(max(1, len(lines))))

    return_lines = []
    for key, value in window:
        key_str: str = str(key)
        return_lines.append(f"{key_str.ljust(max_lines_digits)}  {value}")

    return "\n".join(return_lines)


def read_file(file: Path | str, start=1, limit=1000):
    """Read a file as numbered text with its total line count."""
    lines, _, _ = _read_lines(file)
    numbered = with_line_numbers([_display_safe(line) for line in lines], start, limit)
    return f"[{len(lines)} lines]\n{numbered}"


def is_create_only(operations) -> bool:
    """Whether operations is a single operation that declares `create`."""
    return (
        isinstance(operations, list)
        and len(operations) == 1
        and isinstance(operations[0], dict)
        and operations[0].get("operation") == "create"
    )


def has_create_operation(operations) -> bool:
    """Whether any operation in the batch declares `create`."""
    return isinstance(operations, list) and any(
        isinstance(operation, dict) and operation.get("operation") == "create"
        for operation in operations
    )


def _create_file(file_path, text: str) -> None:
    """Create a new file from a `create` operation's text."""
    content = text
    if content and not content.endswith("\n"):
        content += "\n"
    try:
        Path(file_path).write_bytes(
            content.encode(_READ_ENCODING, errors=_ROUNDTRIP_ERRORS)
        )
    except FileNotFoundError as exc:
        raise ValueError(
            f"cannot create {file_path}: parent directory does not exist"
        ) from exc


def _short_repr(value, limit: int = 120) -> str:
    """The repr capped to `limit` characters, so payload echoes stay small."""
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _format_problems(problems: list[str]) -> str:
    """Render collected validation problems with the common error header."""
    shown = problems[:MAX_REPORTED_PROBLEMS]
    lines = [ERROR_HEADER]
    lines.extend(f"- {problem}" for problem in shown)
    hidden = len(problems) - len(shown)
    if hidden:
        lines.append(f"- ... and {hidden} more problem(s).")
    return "\n".join(lines)


def _raise_problems(problems: list[str]) -> None:
    """Raise one ValueError carrying every collected validation problem."""
    raise ValueError(_format_problems(problems))


def operations_argument_error(value: object) -> str | None:
    """Return a tailored top-level operations error, or None for a valid array."""
    if isinstance(value, list):
        if value:
            return None
        return _format_problems(
            ["operations: must contain at least one operation object."]
        )
    if isinstance(value, dict):
        operation = value.get("operation")
        if isinstance(operation, str) and operation in OPERATION_EXAMPLES:
            wrapped = f"[{OPERATION_EXAMPLES[operation]}]"
            return _format_problems(
                [
                    "operations: expected an array of operation objects; got a"
                    f" single object. To pass one '{operation}' operation, wrap"
                    f" it in a one-element array, e.g. {wrapped}."
                ]
            )
        return _format_problems(
            [
                "operations: expected an array of operation objects; got a single"
                " object. Wrap one operation in a one-element array, e.g."
                f" [{OPERATION_EXAMPLES['replace']}]."
            ]
        )
    if isinstance(value, str):
        return _format_problems(
            [
                "operations: expected an array of operation objects; got a"
                " string. Pass a JSON array, not an encoded string."
            ]
        )
    return _format_problems(
        [
            "operations: expected a non-empty array of operation objects; got"
            f" {_value_type_name(value)}."
        ]
    )


ARGUMENT_VALIDATORS = {("edit_file", "operations"): operations_argument_error}


def _text_to_lines(text: str) -> list[str]:
    """Split flat operation text into lines, ignoring one trailing newline."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == "":
        return []
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _inherited_flag(position: int, flags: list[str]) -> str:
    """The ending style new lines take when inserted above `position`."""
    if position >= 2 and position - 2 < len(flags):
        return flags[position - 2]
    return flags[0] if flags else ""


@dataclass(frozen=True)
class _ParsedOperation:
    """One structurally valid edit operation ready for file-level checks."""

    index: int
    kind: str
    text: str | None = None
    line: int | None = None
    range_start: int | None = None
    range_end: int | None = None
    old_string: str | None = None
    new_string: str | None = None


def _report_legacy_field(
    path_label: str, operation: str, key: str, allowed: tuple[str, ...], problems
) -> None:
    """Report a legacy payload field name with its replacement."""
    replacement = LEGACY_FIELD_NAMES[key]
    problems.append(
        f"{path_label}.{key}: operation '{operation}' uses '{replacement}'"
        f" instead of '{key}'. Allowed keys: {', '.join(allowed)}."
    )


def _report_unexpected_key(
    path_label: str, operation: str, key: str, allowed: tuple[str, ...], problems
) -> None:
    """Report an unexpected field, naming the owning operation when known."""
    owners = [owner for owner in FIELD_OWNERS.get(key, ()) if owner != operation]
    owner_note = ""
    if owners:
        owner_names = ", ".join(repr(owner) for owner in owners)
        owner_note = f" '{key}' belongs to operation {owner_names}."
    problems.append(
        f"{path_label}: operation '{operation}' does not accept key '{key}'."
        f" Allowed keys: {', '.join(allowed)}.{owner_note}"
    )


def _validate_line_field(
    index: int, operation: str, value: object, problems: list[str]
) -> tuple[int | None, int | None, int | None]:
    """Validate one `line` field; return (single_line, range_start, range_end)."""
    path_label = f"operations[{index}].line"
    if operation == "insert_above":
        if isinstance(value, int) and not isinstance(value, bool):
            return value, None, None
        if isinstance(value, list):
            problems.append(
                f"{path_label}: insert_above accepts one 1-based line number, not"
                f" a range; got {_short_repr(value, 80)}."
            )
            return None, None, None
        problems.append(
            f"{path_label}: expected a 1-based line number (integer); got"
            f" {_value_type_name(value)}."
        )
        return None, None, None
    if isinstance(value, int) and not isinstance(value, bool):
        return None, value, value
    if isinstance(value, list):
        if len(value) != 2:
            problems.append(
                f"{path_label}: expected a line number or [start, end] range of"
                f" two integers; got an array of {len(value)} items."
            )
            return None, None, None
        if not all(
            isinstance(number, int) and not isinstance(number, bool) for number in value
        ):
            problems.append(
                f"{path_label}: range entries must be integers; got"
                f" {_short_repr(value, 80)}."
            )
            return None, None, None
        start, end = value
        if start > end:
            problems.append(
                f"{path_label}: invalid range [{start}, {end}]: start {start} is"
                f" after end {end}."
            )
            return None, None, None
        return None, start, end
    problems.append(
        f"{path_label}: expected a 1-based line number or [start, end] range of"
        f" two integers; got {_value_type_name(value)}."
    )
    return None, None, None


def _validate_text_field(
    index: int, operation: str, value: object, problems: list[str]
) -> str | None:
    """Validate one `text` field and return it when valid."""
    path_label = f"operations[{index}].text"
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        problems.append(
            f"{path_label}: operation '{operation}' expects a single string; got"
            " an array. Pass all lines in one string with embedded newlines"
            " instead of a list."
        )
        return None
    problems.append(
        f"{path_label}: operation '{operation}' expects a string; got"
        f" {_value_type_name(value)}."
    )
    return None


def _validate_operation_item(
    index: int, item: object, problems: list[str]
) -> _ParsedOperation | None:
    """Validate one flat operation object and return its parsed form when valid."""
    path_label = f"operations[{index}]"
    if not isinstance(item, dict):
        problems.append(
            f"{path_label}: expected a flat operation object; got"
            f" {_value_type_name(item)}."
        )
        return None
    if "operation" not in item:
        if "name" in item or "args" in item:
            operation_name = item.get("name")
            if isinstance(operation_name, str) and operation_name in OPERATION_FIELDS:
                example = OPERATION_EXAMPLES[operation_name]
                problems.append(
                    f"{path_label}: nested 'name'/'args' operations are not"
                    f" accepted. Use a flat object such as {example}."
                )
            else:
                problems.append(
                    f"{path_label}: missing required key 'operation'. Nested"
                    " 'name'/'args' operations are not accepted; use a flat"
                    " object with 'operation' and its fields, e.g."
                    f" {OPERATION_EXAMPLES['replace']}."
                )
            return None
        if len(item) == 1:
            only_key = next(iter(item))
            if only_key in OPERATION_FIELDS:
                problems.append(
                    f"{path_label}: operation payload is nested under"
                    f" '{only_key}'. Operations are flat objects, e.g."
                    f" {OPERATION_EXAMPLES[only_key]}."
                )
                return None
        candidates = [
            name
            for name, fields in OPERATION_FIELDS.items()
            if set(fields) == set(item)
        ]
        if len(candidates) == 1:
            candidate = candidates[0]
            problems.append(
                f"{path_label}: missing required key 'operation'. Its keys match"
                f' the \'{candidate}\' operation; add "operation": "{candidate}".'
                f" Valid operation names: {VALID_OPERATION_NAMES}."
            )
        elif candidates:
            names = ", ".join(candidates)
            problems.append(
                f"{path_label}: missing required key 'operation'. Its keys match"
                f' the operations {names}; add "operation" to choose one.'
                f" Valid operation names: {VALID_OPERATION_NAMES}."
            )
        else:
            received = ", ".join(repr(key) for key in sorted(item)[:8]) or "none"
            problems.append(
                f"{path_label}: missing required key 'operation'. Received keys:"
                f" {received}. Valid operation names: {VALID_OPERATION_NAMES}."
            )
        return None

    operation = item["operation"]
    if not isinstance(operation, str):
        problems.append(
            f"{path_label}.operation: expected a string; got"
            f" {_value_type_name(operation)}. Valid operation names:"
            f" {VALID_OPERATION_NAMES}."
        )
        return None
    if operation not in OPERATION_FIELDS:
        problems.append(
            f"{path_label}.operation: unknown operation {operation!r}. Valid"
            f" operation names: {VALID_OPERATION_NAMES}."
        )
        return None

    fields = OPERATION_FIELDS[operation]
    allowed = ("operation", *fields)
    problem_count = len(problems)
    for key in item:
        if key == "operation" or key in fields:
            continue
        if key in ("name", "args"):
            problems.append(
                f"{path_label}: nested 'name'/'args' shape is not accepted. Use a"
                f" flat object such as {OPERATION_EXAMPLES[operation]}."
            )
        elif key in LEGACY_FIELD_NAMES:
            _report_legacy_field(path_label, operation, key, allowed, problems)
        else:
            _report_unexpected_key(path_label, operation, key, allowed, problems)
    missing = [field for field in fields if field not in item]
    if missing:
        problems.append(
            f"{path_label}: operation '{operation}' is missing required key(s):"
            f" {', '.join(missing)}. Required keys: {', '.join(allowed)}."
        )

    text_value = None
    line_value = None
    range_start = None
    range_end = None
    old_value = None
    new_value = None

    if "text" in item:
        text_value = _validate_text_field(index, operation, item["text"], problems)
    if "line" in item:
        line_value, range_start, range_end = _validate_line_field(
            index, operation, item["line"], problems
        )
    if "old_string" in item:
        old_raw = item["old_string"]
        if not isinstance(old_raw, str):
            problems.append(
                f"{path_label}.old_string: expected a string; got"
                f" {_value_type_name(old_raw)}."
            )
        elif not old_raw:
            problems.append(f"{path_label}.old_string: must be a non-empty string.")
        else:
            old_value = old_raw.replace("\r", "")
    if "new_string" in item:
        new_raw = item["new_string"]
        if not isinstance(new_raw, str):
            problems.append(
                f"{path_label}.new_string: expected a string; got"
                f" {_value_type_name(new_raw)}."
            )
        else:
            new_value = new_raw.replace("\r", "")

    if len(problems) != problem_count:
        return None
    return _ParsedOperation(
        index=index,
        kind=operation,
        text=text_value,
        line=line_value,
        range_start=range_start,
        range_end=range_end,
        old_string=old_value,
        new_string=new_value,
    )


def _validate_operations(operations: object) -> list[_ParsedOperation]:
    """Validate operation shapes, batch rules, and return parsed operations."""
    top_level_error = operations_argument_error(operations)
    if not isinstance(operations, list) or not operations:
        raise ValueError(top_level_error or _format_problems(["Invalid operations."]))
    problems: list[str] = []
    parsed: list[_ParsedOperation] = []
    for index, item in enumerate(operations):
        operation = _validate_operation_item(index, item, problems)
        if operation is not None:
            parsed.append(operation)
    create_indexes = [
        operation.index for operation in parsed if operation.kind == "create"
    ]
    if create_indexes and len(operations) > 1:
        for index in create_indexes:
            problems.append(
                f"operations[{index}]: 'create' must be the only operation in the"
                f" call; got {len(operations)} operations."
            )
    if problems:
        _raise_problems(problems)
    return parsed


def _validate_file_position(
    operations: list[_ParsedOperation], line_count: int, problems: list[str]
) -> None:
    """Validate line bounds and overlapping edits against the file size."""
    occupied: set[int] = set()
    for operation in operations:
        path_label = f"operations[{operation.index}]"
        if operation.kind == "insert_above":
            line = operation.line
            if line is None or not 1 <= line <= line_count + 1:
                problems.append(
                    f"{path_label}: insert_above line {line} is out of bounds for"
                    f" a file with {line_count} lines (valid: 1..{line_count + 1})."
                )
            continue
        if operation.kind in ("replace", "delete"):
            start = operation.range_start
            end = operation.range_end
            if (
                start is None
                or end is None
                or not 1 <= start <= line_count
                or not 1 <= end <= line_count
            ):
                if start == end:
                    problems.append(
                        f"{path_label}: line {start} is out of bounds for a file"
                        f" with {line_count} lines (valid: 1..{line_count})."
                    )
                else:
                    problems.append(
                        f"{path_label}: line range [{start}, {end}] is out of"
                        f" bounds for a file with {line_count} lines"
                        f" (valid: 1..{line_count})."
                    )
                continue
            overlap = occupied.intersection(range(start, end + 1))
            if overlap:
                problems.append(
                    f"{path_label}: {operation.kind} range [{start}, {end}]"
                    f" overlaps previously edited line(s): {sorted(overlap)}."
                )
                continue
            occupied.update(range(start, end + 1))


def _match_line_numbers(content: str, needle: str) -> list[int]:
    """Return the 1-based starting line of every non-overlapping match."""
    positions: list[int] = []
    start = 0
    while True:
        position = content.find(needle, start)
        if position == -1:
            break
        positions.append(position)
        start = position + len(needle)
    return [content.count("\n", 0, position) + 1 for position in positions]


def _format_match_lines(line_numbers: list[int]) -> str:
    """Render matching line numbers compactly for an ambiguity error."""
    shown = ", ".join(str(number) for number in line_numbers[:10])
    if len(line_numbers) > 10:
        return f"{shown}, ..."
    return shown


def _apply_line_operations(
    operations: list[_ParsedOperation], lines: list[str], flags: list[str]
) -> tuple[str, list[str]]:
    """Apply line operations against the original file and return content flags."""
    inserts: dict[int, list[str]] = {}
    insert_flags: dict[int, list[str]] = {}
    removed: set[int] = set()
    replacements: dict[int, list[str]] = {}
    replaced_flags: dict[int, list[str]] = {}
    for operation in operations:
        if operation.kind == "insert_above":
            if operation.line is None:
                continue
            new_lines = _text_to_lines(operation.text or "")
            inserts.setdefault(operation.line, []).extend(new_lines)
            inherited = _inherited_flag(operation.line, flags)
            insert_flags.setdefault(operation.line, []).extend(
                [inherited] * len(new_lines)
            )
        elif operation.kind == "replace":
            if operation.range_start is None or operation.range_end is None:
                continue
            new_lines = _text_to_lines(operation.text or "")
            replacements.setdefault(operation.range_start, []).extend(new_lines)
            replaced_flags.setdefault(operation.range_start, []).extend(
                [flags[operation.range_start - 1]] * len(new_lines)
            )
            removed.update(range(operation.range_start, operation.range_end + 1))
        elif operation.kind == "delete":
            if operation.range_start is None or operation.range_end is None:
                continue
            removed.update(range(operation.range_start, operation.range_end + 1))

    result: list[str] = []
    result_flags: list[str] = []
    for index, line in enumerate(lines, start=1):
        result.extend(inserts.get(index, []))
        result_flags.extend(insert_flags.get(index, []))
        result.extend(replacements.get(index, []))
        result_flags.extend(replaced_flags.get(index, []))
        if index not in removed:
            result.append(line)
            result_flags.append(flags[index - 1])
    result.extend(inserts.get(len(lines) + 1, []))
    result_flags.extend(insert_flags.get(len(lines) + 1, []))
    return "\n".join(result), result_flags


def edit_file(file_path, operations: list[dict]):
    """
    Edit a text file atomically with one or more flat operations, or create a file.

    - `file_path` (string, required): Absolute path in the pod.
    - `operations` (list, required): A non-empty array of flat operation objects. Each object has an `operation` key plus only that operation's fields: `{"operation": "create", "text": "..."}`, `{"operation": "insert_above", "line": 3, "text": "..."}`, `{"operation": "replace", "line": [45, 47], "text": "..."}`, `{"operation": "delete", "line": [45, 47]}`, or `{"operation": "replace_string", "old_string": "...", "new_string": "..."}`.

    Rules:
    - `line` is a 1-based line number or an inclusive `[start, end]` range. `insert_above` accepts one line number only. Every line number refers to the file before the call; do not adjust for other operations in the batch.
    - `text` is one string; embedded newlines become separate lines. For `insert_above` and `replace`, one trailing newline is ignored. `create` writes `text` verbatim, adding a trailing newline when non-empty text lacks one; it must be the only operation and the path must not exist.
    - `replace_string` runs after line operations and replaces the single exact occurrence of `old_string`; it fails when there are zero or several matches. Copy `old_string` exactly from `read_file` output without the line-number prefix.
    - Use `replace_string` for small exact edits, line operations for deleting or replacing whole blocks, and `create` for new files. The whole batch is validated before writing; on any error nothing is written.

    Example arguments:
    {"file_path": "/workspace/app.py", "operations": [{"operation": "replace", "line": [45, 47], "text": "return result"}, {"operation": "replace_string", "old_string": "old_call()", "new_string": "new_call()"}]}

    On success the result includes a unified diff of the applied change.
    """
    parsed = _validate_operations(operations)
    path = Path(file_path)
    if len(parsed) == 1 and parsed[0].kind == "create":
        if path.exists():
            _raise_problems(
                [
                    f"operations[0]: create requires a path that does not exist;"
                    f" {path} already exists. Use edit operations instead."
                ]
            )
        _create_file(path, parsed[0].text or "")
        return ""

    lines, flags, ends_on_newline = _read_lines(path)
    problems: list[str] = []
    _validate_file_position(parsed, len(lines), problems)
    if problems:
        _raise_problems(problems)

    content, result_flags = _apply_line_operations(parsed, lines, flags)

    for operation in parsed:
        if operation.kind != "replace_string":
            continue
        old_string = operation.old_string or ""
        new_string = operation.new_string or ""
        matches = content.count(old_string)
        path_label = f"operations[{operation.index}] (replace_string)"
        if matches == 0:
            _raise_problems(
                [
                    f"{path_label} found 0 matches for old_string"
                    f" {_short_repr(old_string, 80)}; copy old_string exactly from"
                    " the read_file output, including whitespace and indentation,"
                    " without the line-number prefix."
                ]
            )
        if matches > 1:
            match_lines = _match_line_numbers(content, old_string)
            _raise_problems(
                [
                    f"{path_label} found {matches} matches at lines"
                    f" {_format_match_lines(match_lines)} for old_string"
                    f" {_short_repr(old_string, 80)}; include more surrounding"
                    " text in old_string so exactly one matches."
                ]
            )
        content, result_flags = _string_replace_with_flags(
            content, result_flags, old_string, new_string
        )

    final_lines = content.split("\n") if content else ([""] if result_flags else [])
    _write_content(path, final_lines, result_flags, ends_on_newline)
    return _applied_diff(
        [_display_safe(line) for line in lines],
        [_display_safe(line) for line in final_lines],
    )


def _string_replace_with_flags(
    content: str, flags: list[str], old_string: str, new_string: str
) -> tuple[str, list[str]]:
    """Apply one replace_string, keeping per-line ending flags aligned.

    The replaced span covers old lines from the line where the match
    starts to the line where it ends; every new line inside the span
    inherits the span's first line's flag, and lines after the span keep
    their own flags.
    """
    position = content.find(old_string)
    start_line = content.count("\n", 0, position)
    end_line = content.count("\n", 0, position + len(old_string))
    new_content = (
        content[:position] + new_string + content[position + len(old_string) :]
    )
    new_line_count = new_string.count("\n") + 1
    span_flag = (
        flags[start_line] if start_line < len(flags) else (flags[-1] if flags else "")
    )
    new_flags = (
        flags[:start_line] + [span_flag] * new_line_count + flags[end_line + 1 :]
    )
    return new_content, new_flags


def _applied_diff(before: list[str], after: list[str]) -> str:
    """Render the change as a bounded unified diff; empty when unchanged."""
    diff = "\n".join(
        unified_diff(before, after, fromfile="before", tofile="after", lineterm="")
    )
    if not diff:
        return ""
    if len(diff) <= DIFF_MAX_CHARS:
        return diff
    half = DIFF_MAX_CHARS // 2
    omitted = len(diff) - 2 * half
    return f"{diff[:half]}\n[... {omitted} characters omitted ...]\n{diff[-half:]}"
