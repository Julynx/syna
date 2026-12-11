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
"""

from difflib import unified_diff
from pathlib import Path

_READ_ENCODING = "utf-8"
_ROUNDTRIP_ERRORS = "surrogateescape"

DIFF_MAX_CHARS = 2000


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
    lines, _, _ = _read_lines(file)
    numbered = with_line_numbers([_display_safe(line) for line in lines], start, limit)
    return f"[{len(lines)} lines]\n{numbered}"


def is_create_only(operations) -> bool:
    """Whether operations is exactly one `create` operation."""
    return (
        isinstance(operations, list)
        and len(operations) == 1
        and isinstance(operations[0], dict)
        and set(operations[0].keys()) == {"create"}
    )


def _create_file(file_path, data) -> None:
    """Create a new file from a `create` operation payload."""
    lines = data.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise ValueError(
            'create payload must be {"lines": ["...", ...]} with a list of strings;'
            f" got {data!r}"
        )
    content = "\n".join(lines) + "\n" if lines else ""
    try:
        Path(file_path).write_bytes(
            content.encode(_READ_ENCODING, errors=_ROUNDTRIP_ERRORS)
        )
    except FileNotFoundError as exc:
        raise ValueError(
            f"cannot create {file_path}: parent directory does not exist"
        ) from exc


# The required payload keys per edit operation type, shared by the
# operation parser and its error messages.
OPERATION_REQUIRED_KEYS = {
    "create": ("lines",),
    "insert_above": ("line_num", "insert_lines"),
    "replace": ("line_num_or_range", "replace_with_lines"),
    "delete": ("line_num_or_range",),
    "replace_string": ("old_string", "new_string"),
}
OPERATION_TYPES = ", ".join(sorted(OPERATION_REQUIRED_KEYS))


def _short_repr(value, limit: int = 120) -> str:
    """The repr capped to `limit` characters, so payload echoes stay small."""
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def edit_file(file_path, operations: list[dict]):
    """
    operations is a list of dicts, each one of:
        {"create": {"lines": ["...", "..."]}}   # only op allowed; file must not exist
        {"insert_above": {"line_num": 3, "insert_lines": ["..."]}}
        {"replace": {"line_num_or_range": [45, 47], "replace_with_lines": ["..."]}}
        {"delete": {"line_num_or_range": [45, 47]}}   # ranges are inclusive
        {"replace_string": {"old_string": "...", "new_string": "..."}}
    Line numbers are 1-based, refer to the ORIGINAL file, and count lines
    the same way `grep -n` does. `replace_string` swaps the one exact
    occurrence of old_string for new_string and fails unless old_string
    matches exactly once; it runs after the line operations and is the
    safer choice for small edits in files that may have changed.
    `create` must be the only operation and requires a path that does not
    exist yet; the file is written with one line per entry and a trailing
    newline.
    Provided lines and strings are normalized to the file's newline
    style. Uniform files keep their newline style, and files with mixed
    endings keep every unchanged line's original ending (lines produced
    by an edit inherit the ending of the line they replace or follow).
    Bytes that are not valid UTF-8 round-trip untouched.
    Raises ValueError, before touching the file, for malformed operations,
    unknown operation types, out-of-bounds line numbers, invalid ranges,
    overlapping edit ranges, a replace_string that matches zero or
    several times, or a create operation on an existing file.

    Returns a unified diff of the applied change (bounded to a
    `DIFF_MAX_CHARS` head-and-tail view), empty when the file is
    unchanged.
    """
    path = Path(file_path)
    if is_create_only(operations):
        if path.exists():
            raise ValueError(
                "create operation requires a path that does not exist;"
                " the file already exists, use edit operations instead"
            )
        _create_file(path, operations[0]["create"])
        return ""

    inserts: dict[int, list[str]] = {}
    insert_flags: dict[int, list[str]] = {}
    removed: set[int] = set()
    replacements: dict[int, list[str]] = {}
    replaced_flags: dict[int, list[str]] = {}
    string_replacements: list[tuple[str, str]] = []

    lines, flags, ends_on_newline = _read_lines(path)
    occupied: set[int] = set()

    required_keys = OPERATION_REQUIRED_KEYS
    operation_types = OPERATION_TYPES

    def _resolve_line_num_or_range(data) -> tuple[int, int]:
        ref = data["line_num_or_range"]
        start, end = ref if isinstance(ref, (list, tuple)) else (ref, ref)
        if not (isinstance(start, int) and isinstance(end, int)):
            # The ValueError contract for edit operations is pinned by
            # tests and surfaces as a tool error result, not a crash.
            raise ValueError(f"line_num_or_range must be integers, got: {ref!r}")  # noqa: TRY004
        if start > end:
            raise ValueError(f"Invalid range: start {start} is after end {end}")
        if not 1 <= start <= len(lines) or not 1 <= end <= len(lines):
            raise ValueError(
                f"Line range [{start}, {end}] is out of bounds"
                f" for a file with {len(lines)} lines"
            )
        return start, end

    def _parse_operation(operation) -> tuple[str, dict]:
        if not isinstance(operation, dict) or len(operation) != 1:
            got = _short_repr(operation)
            if (
                isinstance(operation, dict)
                and len(operation) != 1
                and not any(key in required_keys for key in operation)
            ):
                # No operation type in sight: the usual slip is the payload
                # written without its wrapper. Show the nesting; the echo is
                # capped so a huge payload never floods the error.
                raise ValueError(
                    "Each edit operation wraps its payload under the"
                    f" operation type ({operation_types}), e.g."
                    ' {"replace_string": {"old_string": "...",'
                    ' "new_string": "..."}};'
                    f" got {got}"
                )
            raise ValueError(
                "Each edit operation must be an object with exactly one key"
                f" ({operation_types}); got {got}"
            )
        op_type, data = next(iter(operation.items()))
        if op_type not in required_keys:
            raise ValueError(f"Unknown edit operation type: {op_type!r}")
        if not isinstance(data, dict):
            # The ValueError contract for edit operations is pinned by
            # tests and surfaces as a tool error result, not a crash.
            raise ValueError(  # noqa: TRY004
                f"The payload for '{op_type}' must be an object; got {data!r}"
            )
        missing = [key for key in required_keys[op_type] if key not in data]
        if missing:
            raise ValueError(
                f"The payload for '{op_type}' is missing required"
                f" key(s): {', '.join(missing)}"
            )
        return op_type, data

    def _inherited_flag(position: int) -> str:
        """The ending style new lines take when inserted above `position`."""
        if position >= 2 and position - 2 < len(flags):
            return flags[position - 2]
        return flags[0] if flags else ""

    for operation in operations:
        op_type, data = _parse_operation(operation)
        if op_type == "create":
            raise ValueError(
                "create must be the only operation and requires a path"
                " that does not exist"
            )
        if op_type == "insert_above":
            line_num = data["line_num"]
            if not isinstance(line_num, int) or not 1 <= line_num <= len(lines) + 1:
                raise ValueError(
                    f"insert_above line_num {line_num!r} is out of bounds"
                    f" for a file with {len(lines)} lines"
                    f" (valid: 1..{len(lines) + 1})"
                )
            new_lines = [line.replace("\r", "") for line in data["insert_lines"]]
            inserts.setdefault(line_num, []).extend(new_lines)
            inherited = _inherited_flag(line_num)
            insert_flags.setdefault(line_num, []).extend([inherited] * len(new_lines))
        elif op_type in ("replace", "delete"):
            start, end = _resolve_line_num_or_range(data)
            overlap = occupied.intersection(range(start, end + 1))
            if overlap:
                raise ValueError(
                    f"{op_type} range [{start}, {end}] overlaps"
                    f" previously edited line(s): {sorted(overlap)}"
                )
            occupied.update(range(start, end + 1))
            removed.update(range(start, end + 1))
            if op_type == "replace":
                new_lines = [
                    line.replace("\r", "") for line in data["replace_with_lines"]
                ]
                replacements.setdefault(start, []).extend(new_lines)
                replaced_flags.setdefault(start, [flags[start - 1]] * len(new_lines))
        else:
            old_string, new_string = data["old_string"], data["new_string"]
            if not isinstance(old_string, str) or not old_string:
                raise ValueError(
                    "replace_string old_string must be a non-empty string;"
                    f" got {old_string!r}"
                )
            if not isinstance(new_string, str):
                raise ValueError(
                    f"replace_string new_string must be a string; got {new_string!r}"
                )
            string_replacements.append(
                (old_string.replace("\r", ""), new_string.replace("\r", ""))
            )

    result: list[str] = []
    result_flags: list[str] = []

    for idx, line in enumerate(lines, start=1):
        result.extend(inserts.get(idx, []))
        result_flags.extend(insert_flags.get(idx, []))
        result.extend(replacements.get(idx, []))
        result_flags.extend(replaced_flags.get(idx, []))
        if idx not in removed:
            result.append(line)
            result_flags.append(flags[idx - 1])

    result.extend(inserts.get(len(lines) + 1, []))
    result_flags.extend(insert_flags.get(len(lines) + 1, []))

    content = "\n".join(result)

    for old_string, new_string in string_replacements:
        matches = content.count(old_string)
        if matches == 0:
            raise ValueError(
                "replace_string found 0 matches; copy old_string exactly"
                " from the read_file output, including whitespace and"
                " indentation."
            )
        if matches > 1:
            raise ValueError(
                f"replace_string found {matches} matches; include more"
                " surrounding text in old_string so exactly one matches."
            )
        content, result_flags = _string_replace_with_flags(
            content, result_flags, old_string, new_string
        )

    _write_content(path, content.split("\n"), result_flags, ends_on_newline)
    return _applied_diff(
        [_display_safe(line) for line in lines],
        [_display_safe(line) for line in content.split("\n")] if content else [],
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
