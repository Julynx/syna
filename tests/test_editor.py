"""Tests for the line editor's operation validation and clean error messages."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from syna.capabilities.editor import edit_file

SAMPLE = "line one\nline two\nline three\n"


def _make_file():
    path = Path(tempfile.mkdtemp(prefix="syna-editor-test-"), "sample.txt")
    path.write_text(SAMPLE, encoding="utf-8")
    return path


def _expect_value_error(operations, fragment):
    path = _make_file()
    try:
        edit_file(path, operations)
    except ValueError as exc:
        assert fragment in str(exc), str(exc)
    else:
        raise AssertionError(f"expected ValueError for {operations!r}")
    assert path.read_text(encoding="utf-8") == SAMPLE


def test_valid_edit_still_applies():
    path = _make_file()
    edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [2, 2],
                    "replace_with_lines": ["LINE TWO"],
                },
            }
        ],
    )
    assert path.read_text(encoding="utf-8") == "line one\nLINE TWO\nline three\n"
    print("PASS valid edit applies")


def test_valid_combined_operations_still_apply():
    path = _make_file()
    edit_file(
        path,
        [
            {
                "name": "insert_above",
                "args": {"line_num": 1, "insert_lines": ["header"]},
            },
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [3, 3],
                    "replace_with_lines": ["LINE THREE"],
                },
            },
        ],
    )
    assert (
        path.read_text(encoding="utf-8") == "header\nline one\nline two\nLINE THREE\n"
    )
    print("PASS combined operations apply")


def test_null_args_raises_clean_value_error():
    _expect_value_error([{"name": "replace", "args": None}], "must be an object")
    print("PASS null args raise clean ValueError (was TypeError)")


def test_non_dict_operation_raises_clean_value_error():
    _expect_value_error([["replace", {}]], "exactly the keys")
    print("PASS non-dict operation raises clean ValueError")


def test_multi_key_operation_raises_clean_value_error():
    _expect_value_error([{"replace": {}, "delete": {}}], "exactly the keys")
    print("PASS multi-key operation raises clean ValueError")


def test_wrapped_shape_is_rejected():
    """The old {"type": {payload}} envelope is gone; the shape error teaches.

    The wrapped one-key shape caused 16 multi-key malformations in one
    production log; the clean break means that shape is now an error,
    not a tolerated alias.
    """
    _expect_value_error(
        [{"replace": {"line_num_or_range": [1, 1]}}],
        "exactly the keys 'name' and 'args'",
    )
    print("PASS the old wrapped shape is rejected with the shape error")


def test_flat_payload_error_shows_the_shape():
    """The flat-payload slip gets the name/args example, with a capped echo.

    GLM-5.3-Flash produced `{"old_string": ..., "new_string": ...}` on 12
    of 52 edit calls in one production session; the error must show the
    correct shape.
    """
    _expect_value_error(
        [{"old_string": "a", "new_string": "b"}],
        "exactly the keys 'name' and 'args'",
    )
    _expect_value_error(
        [{"old_string": "a", "new_string": "b"}],
        '{"name": "replace_string", "args": {"old_string": "...", "new_string": "..."}}',
    )
    print("PASS flat payload error shows the shape example")


def test_flat_payload_error_echo_is_capped():
    """A huge payload echo must not flood the error result."""
    try:
        edit_file(_make_file(), [{"new_string": "x" * 5000, "old_string": "y"}])
    except ValueError as exc:
        assert len(str(exc)) < 400, len(str(exc))
        assert "x" * 200 not in str(exc)
    else:
        raise AssertionError("a flat payload must still be an error")
    print("PASS flat payload error echo is capped")


def test_missing_required_key_raises_clean_value_error():
    _expect_value_error(
        [{"name": "replace", "args": {"line_num_or_range": [1, 1]}}],
        "missing required key",
    )
    _expect_value_error(
        [{"name": "insert_above", "args": {"line_num": 1}}], "missing required key"
    )
    print("PASS missing args keys raise clean ValueError")


def test_unknown_operation_type_raises_clean_value_error():
    _expect_value_error(
        [{"name": "frobnicate", "args": {}}], "Unknown edit operation type"
    )
    print("PASS unknown operation type raises clean ValueError")


def test_crlf_newline_style_is_preserved():
    path = _make_file()
    path.write_bytes(b"line one\r\nline two\r\nline three\r\n")
    edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [2, 2],
                    "replace_with_lines": ["LINE TWO"],
                },
            }
        ],
    )
    assert path.read_bytes() == b"line one\r\nLINE TWO\r\nline three\r\n", (
        "a CRLF file must stay CRLF; forcing LF rewrites files the task"
        " never meant to touch"
    )
    print("PASS CRLF newline style preserved")


def test_missing_trailing_newline_is_preserved():
    path = _make_file()
    path.write_text("line one\nline two\nline three", encoding="utf-8")
    edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [1, 1],
                    "replace_with_lines": ["LINE ONE"],
                },
            }
        ],
    )
    assert path.read_text(encoding="utf-8") == "LINE ONE\nline two\nline three", (
        "a file without a trailing newline must not grow one"
    )
    print("PASS missing trailing newline preserved")


def test_non_utf8_bytes_survive_an_unrelated_edit():
    path = _make_file()
    path.write_bytes(b"caf\xe9 menu\nline two\nline three\n")
    edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [3, 3],
                    "replace_with_lines": ["LINE THREE"],
                },
            }
        ],
    )
    assert path.read_bytes() == b"caf\xe9 menu\nline two\nLINE THREE\n", (
        "bytes that are not valid UTF-8 must round-trip untouched on an"
        " unrelated edit; errors='replace' corrupted them to U+FFFD"
    )
    print("PASS non-UTF-8 bytes survive unrelated edits")


def test_line_numbers_match_grep_numbering():
    from syna.capabilities.editor import read_file

    path = _make_file()
    path.write_bytes(b"one\ntwo\n\x0cthree has a form feed\nfour\n")
    numbered = read_file(path)
    assert "3  \x0cthree has a form feed" in numbered, (
        "form feeds must not start a new line; splitlines() numbered them"
        " differently from grep -n, sending edits to the wrong line"
    )
    assert "4  four" in numbered
    print("PASS line numbering matches grep -n on form feeds")


def test_read_file_reports_the_total_line_count():
    """The first line of a read states the file's total line count.

    The model can size a follow-up window (or decide the file is fully
    visible) without re-reading or counting.
    """
    from syna.capabilities.editor import read_file

    path = _make_file()
    numbered = read_file(path)
    first_line = numbered.split("\n")[0]
    assert first_line == "[3 lines]", first_line
    assert "1  line one" in numbered

    partial = read_file(path, start=2, limit=1)
    assert partial.split("\n")[0] == "[3 lines]", "the count covers the file"
    assert "2  line two" in partial
    assert "3  line three" not in partial


def test_replace_string_swaps_the_unique_match():
    path = _make_file()
    edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {"old_string": "line two", "new_string": "LINE TWO"},
            }
        ],
    )
    assert path.read_text(encoding="utf-8") == "line one\nLINE TWO\nline three\n"
    print("PASS replace_string swaps the unique match")


def test_replace_string_requires_exactly_one_match():
    _expect_value_error(
        [
            {
                "name": "replace_string",
                "args": {"old_string": "line", "new_string": "text"},
            }
        ],
        "found 3 matches",
    )
    _expect_value_error(
        [
            {
                "name": "replace_string",
                "args": {"old_string": "absent text", "new_string": "x"},
            }
        ],
        "found 0 matches",
    )
    path = _make_file()
    assert path.read_text(encoding="utf-8") == SAMPLE, (
        "a failed replace_string must leave the file untouched"
    )
    print("PASS replace_string enforces the exactly-one-match rule")


def test_replace_string_sees_the_result_of_line_operations():
    path = _make_file()
    edit_file(
        path,
        [
            {
                "name": "insert_above",
                "args": {"line_num": 4, "insert_lines": ["unique tail line"]},
            },
            {
                "name": "replace_string",
                "args": {
                    "old_string": "unique tail line",
                    "new_string": "unique tail line, edited",
                },
            },
        ],
    )
    assert path.read_text(encoding="utf-8") == (
        "line one\nline two\nline three\nunique tail line, edited\n"
    ), "a replace_string must apply after the batch's line operations"
    print("PASS replace_string composes with line operations")


def test_edit_file_returns_unified_diff():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [2, 2],
                    "replace_with_lines": ["LINE TWO"],
                },
            }
        ],
    )
    assert diff.startswith("--- before"), diff
    assert "-line two" in diff, diff
    assert "+LINE TWO" in diff, diff
    assert "line one" in diff and "line three" in diff, diff
    print("PASS edit_file returns the applied unified diff")


def test_noop_replace_string_returns_empty_diff():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {"old_string": "line two", "new_string": "line two"},
            }
        ],
    )
    assert diff == "", diff
    assert path.read_text(encoding="utf-8") == SAMPLE
    print("PASS no-change edit returns an empty diff")


def test_large_diff_is_bounded_head_and_tail():
    path = Path(tempfile.mkdtemp(prefix="syna-editor-test-"), "large.txt")
    path.write_text("".join(f"keep {i}\n" for i in range(1, 1001)), encoding="utf-8")
    diff = edit_file(
        path, [{"name": "delete", "args": {"line_num_or_range": [3, 998]}}]
    )
    assert "[... " in diff and "characters omitted ...]" in diff, diff[-200:]
    assert diff.startswith("--- before"), diff[:60]
    assert "-keep 3" in diff, diff[:200]
    assert "keep 1000" in diff, diff[-200:]
    assert len(diff) < 2200, len(diff)
    print("PASS large diff is bounded to a head-and-tail view")


def test_replace_string_change_appears_in_diff():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {"old_string": "line two", "new_string": "LINE TWO"},
            }
        ],
    )
    assert "-line two" in diff, diff
    assert "+LINE TWO" in diff, diff
    print("PASS replace_string change appears in the diff")


def test_combined_diff_includes_line_and_string_operations():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [1, 1],
                    "replace_with_lines": ["ONE"],
                },
            },
            {
                "name": "replace_string",
                "args": {"old_string": "line three", "new_string": "LINE THREE"},
            },
        ],
    )
    assert "-line one" in diff and "+ONE" in diff, diff
    assert "-line three" in diff and "+LINE THREE" in diff, diff
    print("PASS combined diff includes line and string operations")


def main():
    test_valid_edit_still_applies()
    test_valid_combined_operations_still_apply()
    test_edit_file_returns_unified_diff()
    test_replace_string_change_appears_in_diff()
    test_combined_diff_includes_line_and_string_operations()
    test_noop_replace_string_returns_empty_diff()
    test_large_diff_is_bounded_head_and_tail()
    test_null_args_raises_clean_value_error()
    test_non_dict_operation_raises_clean_value_error()
    test_multi_key_operation_raises_clean_value_error()
    test_wrapped_shape_is_rejected()
    test_flat_payload_error_shows_the_shape()
    test_flat_payload_error_echo_is_capped()
    test_missing_required_key_raises_clean_value_error()
    test_unknown_operation_type_raises_clean_value_error()
    test_crlf_newline_style_is_preserved()
    test_missing_trailing_newline_is_preserved()
    test_non_utf8_bytes_survive_an_unrelated_edit()
    test_line_numbers_match_grep_numbering()
    test_read_file_reports_the_total_line_count()
    test_replace_string_swaps_the_unique_match()
    test_replace_string_requires_exactly_one_match()
    test_replace_string_sees_the_result_of_line_operations()
    print("ALL EDITOR TESTS PASSED")


if __name__ == "__main__":
    main()
