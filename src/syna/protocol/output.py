"""Cleaning and bounded rendering of tool output shown to the model.

Tool results must be bounded before they enter the conversation: long output
is elided, control noise is removed, and empty results are replaced by an
explicit placeholder. The full text always lives at the `saved_to` path
inside the pod.

Elision is character-budgeted but line-aware: the middle of the longest
lines is cut first, so line structure (count, numbering, line starts and
ends) survives wherever the budget allows. Only when trimming every long
line still cannot fit does the excerpt fall back to cutting the middle of
the whole text.
"""

import re

ANSI_ESCAPE_PATTERN = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)

NO_OUTPUT_TEXT = "(no output)"
LINE_MIDDLE_MARKER = "[... truncated ...]"
# Every cut line keeps at least this many characters on each side of the
# marker: a read_file excerpt must retain its line numbers and enough of
# the line's start and end to stay usable for edit targeting and recall.
MIN_LINE_STUB_CHARS = 24


def strip_ansi_escapes(text: str) -> str:
    """Remove ANSI terminal escape sequences (colors, cursor moves)."""
    return ANSI_ESCAPE_PATTERN.sub("", text)


def collapse_progress_lines(text: str) -> str:
    """Collapse carriage-return progress updates to their last segment.

    Windows `\r\n` line endings are normalized first: a carriage return
    immediately before a line feed is a line ending, not a progress
    update, and collapsing it would erase every line of PowerShell
    output down to an empty result.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    collapsed = (line.rsplit("\r", 1)[-1] if "\r" in line else line for line in lines)
    return "\n".join(collapsed)


def clean_output(text: str) -> str:
    """Strip terminal noise from raw tool output."""
    return collapse_progress_lines(strip_ansi_escapes(text))


def _cut_line_middle(line: str, to_remove: int) -> str:
    """Replace the middle of one line with the marker, removing `to_remove` chars.

    The head and tail around the marker stay equal in size and never
    smaller than `MIN_LINE_STUB_CHARS`, so the line keeps its identity.
    """
    removable = len(line) - len(LINE_MIDDLE_MARKER)
    if removable <= 2 * MIN_LINE_STUB_CHARS:
        return line
    to_remove = min(to_remove, removable - 2 * MIN_LINE_STUB_CHARS)
    stub = max((removable - to_remove) // 2, MIN_LINE_STUB_CHARS)
    return line[:stub] + LINE_MIDDLE_MARKER + line[len(line) - stub :]


def _elide_line_middles(text: str, budget_chars: int) -> str | None:
    """Cut the middle of the longest lines until the text fits the budget.

    Lines are cut longest first; each cut removes just enough of that
    line's middle to help meet the budget, keeping the line count and
    every line's stub of start and end. Returns None when even cutting
    every line down to its stubs cannot fit the budget: line structure
    has become the problem, and the caller elides aggressively instead.
    """
    deficit = len(text) - budget_chars
    if deficit <= 0:
        return text
    lines = text.split("\n")
    order = sorted(range(len(lines)), key=lambda index: len(lines[index]), reverse=True)
    for index in order:
        line = lines[index]
        removable = len(line) - len(LINE_MIDDLE_MARKER) - 2 * MIN_LINE_STUB_CHARS
        if removable <= 0:
            break
        remove = min(removable, deficit)
        cut = _cut_line_middle(line, remove)
        deficit -= len(line) - len(cut)
        lines[index] = cut
        if deficit <= 0:
            return "\n".join(lines)
    return None


def head_and_tail(text: str, limit_chars: int, saved_to: str | None = None) -> str:
    """Cut text to at most limit_chars characters, keeping its shape.

    First the middle of the longest lines is cut, longest first, until the
    text fits; this preserves line structure. When that cannot fit, the
    middle of the whole text is cut to its beginning and end. Either way
    the pointer to the full output is attached when a `saved_to` path is
    given, and the result never exceeds `limit_chars` when the omission
    marker itself fits inside the budget.
    """
    if limit_chars <= 0 or len(text) <= limit_chars:
        return text
    pointer = f"\n[full text in {saved_to}]\n" if saved_to else ""
    within_lines = _elide_line_middles(text, limit_chars - len(pointer))
    if within_lines is not None:
        return within_lines + pointer
    location = f" in {saved_to}" if saved_to else ""
    half = max(limit_chars // 2, 1)
    marker = ""
    for _ in range(4):
        omitted = len(text) - 2 * half
        marker = f"\n[... {omitted} characters omitted{location} ...]\n"
        over = 2 * half + len(marker) - limit_chars
        if over <= 0:
            break
        half = max(half - (over + 1) // 2, 1)
    return text[:half] + marker + text[-half:]


def bounded_output(text: str, limit_chars: int, saved_to: str | None = None) -> str:
    """Render a tool output for the conversation: cleaned, bounded, never empty."""
    cleaned = clean_output(text)
    if not cleaned.strip():
        return NO_OUTPUT_TEXT
    return head_and_tail(cleaned, limit_chars, saved_to)
