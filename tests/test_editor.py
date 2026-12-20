"""Tests for the line editor's flat operations, validation, and error messages."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities.editor import edit_file, read_file

SAMPLE = "line one\nline two\nline three\n"


def _make_file():
    path = Path(tempfile.mkdtemp(prefix="syna-editor-test-"), "sample.txt")
    path.write_text(SAMPLE, encoding="utf-8")
    return path


def _expect_value_error(operations, fragments):
    path = _make_file()
    if isinstance(fragments, str):
        fragments = [fragments]
    try:
        edit_file(path, operations)
    except ValueError as exc:
        message = str(exc)
        assert "no changes were written" in message, message
        for fragment in fragments:
            assert fragment in message, message
    else:
        raise AssertionError(f"expected ValueError for {operations!r}")
    assert path.read_text(encoding="utf-8") == SAMPLE


def test_valid_edit_still_applies():
    path = _make_file()
    edit_file(
        path,
        [{"operation": "replace", "line": [2, 2], "text": "LINE TWO"}],
    )
    assert path.read_text(encoding="utf-8") == "line one\nLINE TWO\nline three\n"


def test_valid_combined_operations_still_apply():
    path = _make_file()
    edit_file(
        path,
        [
            {"operation": "insert_above", "line": 1, "text": "header"},
            {"operation": "replace", "line": [3, 3], "text": "LINE THREE"},
        ],
    )
    assert (
        path.read_text(encoding="utf-8") == "header\nline one\nline two\nLINE THREE\n"
    )


def test_text_trailing_newline_is_ignored_and_embedded_newlines_split_lines():
    path = _make_file()
    edit_file(
        path,
        [
            {"operation": "replace", "line": 2, "text": "TWO\nTWO-B\n"},
            {"operation": "insert_above", "line": 4, "text": "tail-a\ntail-b\n"},
        ],
    )
    assert path.read_text(encoding="utf-8") == (
        "line one\nTWO\nTWO-B\nline three\ntail-a\ntail-b\n"
    )


def test_operations_must_be_an_array():
    _expect_value_error(
        {"operation": "delete", "line": 1},
        [
            "expected an array of operation objects; got a single object",
            "one-element array",
            '{"operation": "delete", "line": [45, 47]}',
        ],
    )


def test_empty_operations_array_is_rejected():
    _expect_value_error([], "must contain at least one operation object")


def test_non_dict_operation_raises_clean_value_error():
    _expect_value_error(
        [["replace", {}]],
        "operations[0]: expected a flat operation object; got array",
    )


def test_missing_operation_with_matching_keys_names_the_operation():
    _expect_value_error(
        [{"old_string": "a", "new_string": "b"}],
        [
            "missing required key 'operation'",
            "keys match the 'replace_string' operation",
            '"operation": "replace_string"',
        ],
    )


def test_missing_operation_with_unknown_keys_lists_received_keys():
    _expect_value_error(
        [{"foo": 1}],
        ["missing required key 'operation'", "Received keys: 'foo'"],
    )


def test_nested_name_args_shape_is_rejected_with_flat_example():
    _expect_value_error(
        [
            {
                "name": "replace_string",
                "args": {"old_string": "line two", "new_string": "X"},
            }
        ],
        [
            "nested 'name'/'args' operations are not accepted",
            '{"operation": "replace_string", "old_string": "...", "new_string": "..."}',
        ],
    )


def test_legacy_single_key_operation_is_rejected_with_flat_example():
    _expect_value_error(
        [{"replace": {"line": [1, 1], "text": "x"}}],
        [
            "operation payload is nested under 'replace'",
            '{"operation": "replace", "line": [45, 47], "text": "..."}',
        ],
    )


def test_unknown_and_non_string_operation_names():
    _expect_value_error(
        [{"operation": "frobnicate"}],
        ["unknown operation 'frobnicate'", "Valid operation names: create"],
    )
    _expect_value_error(
        [{"operation": 3}],
        ["operations[0].operation: expected a string; got integer"],
    )


def test_legacy_field_names_get_specific_replacements():
    _expect_value_error(
        [
            {
                "operation": "replace",
                "line_num_or_range": [1, 1],
                "replace_with_lines": ["x"],
            }
        ],
        [
            "uses 'line' instead of 'line_num_or_range'",
            "uses 'text' instead of 'replace_with_lines'",
            "missing required key(s): line, text",
        ],
    )
    _expect_value_error(
        [{"operation": "create", "lines": ["x"]}],
        ["uses 'text' instead of 'lines'"],
    )


def test_text_array_gets_specific_single_string_error():
    _expect_value_error(
        [{"operation": "replace", "line": 1, "text": ["a", "b"]}],
        [
            "operations[0].text: operation 'replace' expects a single string",
            "got an array",
            "embedded newlines",
        ],
    )


def test_unexpected_key_names_the_owning_operation():
    _expect_value_error(
        [
            {
                "operation": "replace",
                "line": 1,
                "text": "x",
                "old_string": "a",
            }
        ],
        [
            "operation 'replace' does not accept key 'old_string'",
            "Allowed keys: operation, line, text",
            "'old_string' belongs to operation 'replace_string'",
        ],
    )


def test_missing_required_keys_are_all_reported():
    _expect_value_error(
        [{"operation": "replace", "line": 1}],
        [
            "missing required key(s): text",
            "Required keys: operation, line, text",
        ],
    )
    _expect_value_error(
        [{"operation": "insert_above", "line": 1}],
        ["missing required key(s): text"],
    )


def test_replace_string_field_type_errors():
    _expect_value_error(
        [{"operation": "replace_string", "old_string": "", "new_string": "x"}],
        ["operations[0].old_string: must be a non-empty string"],
    )
    _expect_value_error(
        [{"operation": "replace_string", "old_string": "a", "new_string": 4}],
        ["operations[0].new_string: expected a string; got integer"],
    )


def test_line_field_errors_are_specific():
    _expect_value_error(
        [{"operation": "insert_above", "line": [1, 2], "text": "x"}],
        ["insert_above accepts one 1-based line number, not a range"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": [3, 2]}],
        ["invalid range [3, 2]: start 3 is after end 2"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": [1, 2, 3]}],
        ["got an array of 3 items"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": ["1", "2"]}],
        ["range entries must be integers"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": "1-2"}],
        ["expected a 1-based line number or [start, end] range", "got string"],
    )


def test_out_of_bounds_lines_report_the_file_size():
    _expect_value_error(
        [{"operation": "insert_above", "line": 7, "text": "x"}],
        ["insert_above line 7 is out of bounds", "file with 3 lines", "1..4"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": 4}],
        ["operations[0]: line 4 is out of bounds", "file with 3 lines"],
    )
    _expect_value_error(
        [{"operation": "delete", "line": [2, 5]}],
        ["line range [2, 5] is out of bounds", "file with 3 lines"],
    )


def test_overlapping_ranges_are_rejected():
    _expect_value_error(
        [
            {"operation": "replace", "line": [1, 2], "text": "x"},
            {"operation": "delete", "line": [2, 3]},
        ],
        ["operations[1]: delete range [2, 3] overlaps previously edited", "[2]"],
    )


def test_create_must_be_the_only_operation():
    _expect_value_error(
        [
            {"operation": "create", "text": "x"},
            {"operation": "delete", "line": 1},
        ],
        ["operations[0]: 'create' must be the only operation", "got 2 operations"],
    )


def test_multiple_problems_are_reported_together():
    _expect_value_error(
        [
            {"operation": "replace", "line": 1},
            {"operation": "insert_above", "line": [1, 2], "text": "x"},
        ],
        [
            "operations[0]: operation 'replace' is missing required key(s): text",
            "operations[1].line: insert_above accepts one 1-based line number",
        ],
    )


def test_large_payload_is_not_echoed_in_errors():
    try:
        edit_file(
            _make_file(),
            [{"old_string": "y", "new_string": "x" * 5000}],
        )
    except ValueError as exc:
        message = str(exc)
        assert len(message) < 400, len(message)
        assert "x" * 200 not in message
    else:
        raise AssertionError("a flat payload must still be an error")


def test_crlf_newline_style_is_preserved():
    path = _make_file()
    path.write_bytes(b"line one\r\nline two\r\nline three\r\n")
    edit_file(path, [{"operation": "replace", "line": [2, 2], "text": "LINE TWO"}])
    assert path.read_bytes() == b"line one\r\nLINE TWO\r\nline three\r\n"


def test_missing_trailing_newline_is_preserved():
    path = _make_file()
    path.write_text("line one\nline two\nline three", encoding="utf-8")
    edit_file(path, [{"operation": "replace", "line": [1, 1], "text": "LINE ONE"}])
    assert path.read_text(encoding="utf-8") == "LINE ONE\nline two\nline three"


def test_deleting_every_line_writes_an_empty_file():
    path = _make_file()
    edit_file(path, [{"operation": "delete", "line": [1, 3]}])
    assert path.read_bytes() == b""


def test_non_utf8_bytes_survive_an_unrelated_edit():
    path = _make_file()
    path.write_bytes(b"caf\xe9 menu\nline two\nline three\n")
    edit_file(path, [{"operation": "replace", "line": [3, 3], "text": "LINE THREE"}])
    assert path.read_bytes() == b"caf\xe9 menu\nline two\nLINE THREE\n"


def test_line_numbers_match_grep_numbering():
    path = _make_file()
    path.write_bytes(b"one\ntwo\n\x0cthree has a form feed\nfour\n")
    numbered = read_file(path)
    assert "3  \x0cthree has a form feed" in numbered
    assert "4  four" in numbered


def test_read_file_reports_the_total_line_count():
    path = _make_file()
    numbered = read_file(path)
    assert numbered.split("\n")[0] == "[3 lines]"
    partial = read_file(path, start=2, limit=1)
    assert partial.split("\n")[0] == "[3 lines]"
    assert "2  line two" in partial
    assert "3  line three" not in partial


def test_replace_string_swaps_the_unique_match():
    path = _make_file()
    edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "line two",
                "new_string": "LINE TWO",
            }
        ],
    )
    assert path.read_text(encoding="utf-8") == "line one\nLINE TWO\nline three\n"


def test_replace_string_requires_exactly_one_match():
    _expect_value_error(
        [{"operation": "replace_string", "old_string": "line", "new_string": "text"}],
        [
            "operations[0] (replace_string) found 3 matches",
            "at lines 1, 2, 3",
            "include more surrounding text",
        ],
    )
    _expect_value_error(
        [
            {
                "operation": "replace_string",
                "old_string": "absent text",
                "new_string": "x",
            }
        ],
        ["found 0 matches", "without the line-number prefix"],
    )


def test_replace_string_sees_the_result_of_line_operations():
    path = _make_file()
    edit_file(
        path,
        [
            {"operation": "insert_above", "line": 4, "text": "unique tail line"},
            {
                "operation": "replace_string",
                "old_string": "unique tail line",
                "new_string": "unique tail line, edited",
            },
        ],
    )
    assert path.read_text(encoding="utf-8") == (
        "line one\nline two\nline three\nunique tail line, edited\n"
    )


def test_edit_file_returns_unified_diff():
    path = _make_file()
    diff = edit_file(
        path, [{"operation": "replace", "line": [2, 2], "text": "LINE TWO"}]
    )
    assert diff.startswith("--- before"), diff
    assert "-line two" in diff, diff
    assert "+LINE TWO" in diff, diff
    assert "line one" in diff and "line three" in diff, diff


def test_noop_replace_string_returns_empty_diff():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "line two",
                "new_string": "line two",
            }
        ],
    )
    assert diff == "", diff
    assert path.read_text(encoding="utf-8") == SAMPLE


def test_large_diff_is_bounded_head_and_tail():
    path = Path(tempfile.mkdtemp(prefix="syna-editor-test-"), "large.txt")
    path.write_text("".join(f"keep {i}\n" for i in range(1, 1001)), encoding="utf-8")
    diff = edit_file(path, [{"operation": "delete", "line": [3, 998]}])
    assert "[... " in diff and "characters omitted ...]" in diff, diff[-200:]
    assert diff.startswith("--- before"), diff[:60]
    assert "-keep 3" in diff, diff[:200]
    assert "keep 1000" in diff, diff[-200:]
    assert len(diff) < 2200, len(diff)


def test_replace_string_change_appears_in_diff():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "line two",
                "new_string": "LINE TWO",
            }
        ],
    )
    assert "-line two" in diff, diff
    assert "+LINE TWO" in diff, diff


def test_combined_diff_includes_line_and_string_operations():
    path = _make_file()
    diff = edit_file(
        path,
        [
            {"operation": "replace", "line": [1, 1], "text": "ONE"},
            {
                "operation": "replace_string",
                "old_string": "line three",
                "new_string": "LINE THREE",
            },
        ],
    )
    assert "-line one" in diff and "+ONE" in diff, diff
    assert "-line three" in diff and "+LINE THREE" in diff, diff


def main():
    run_suite(
        [
            test_valid_edit_still_applies,
            test_valid_combined_operations_still_apply,
            test_text_trailing_newline_is_ignored_and_embedded_newlines_split_lines,
            test_operations_must_be_an_array,
            test_empty_operations_array_is_rejected,
            test_non_dict_operation_raises_clean_value_error,
            test_missing_operation_with_matching_keys_names_the_operation,
            test_missing_operation_with_unknown_keys_lists_received_keys,
            test_nested_name_args_shape_is_rejected_with_flat_example,
            test_legacy_single_key_operation_is_rejected_with_flat_example,
            test_unknown_and_non_string_operation_names,
            test_legacy_field_names_get_specific_replacements,
            test_text_array_gets_specific_single_string_error,
            test_unexpected_key_names_the_owning_operation,
            test_missing_required_keys_are_all_reported,
            test_replace_string_field_type_errors,
            test_line_field_errors_are_specific,
            test_out_of_bounds_lines_report_the_file_size,
            test_overlapping_ranges_are_rejected,
            test_create_must_be_the_only_operation,
            test_multiple_problems_are_reported_together,
            test_large_payload_is_not_echoed_in_errors,
            test_crlf_newline_style_is_preserved,
            test_missing_trailing_newline_is_preserved,
            test_deleting_every_line_writes_an_empty_file,
            test_non_utf8_bytes_survive_an_unrelated_edit,
            test_line_numbers_match_grep_numbering,
            test_read_file_reports_the_total_line_count,
            test_replace_string_swaps_the_unique_match,
            test_replace_string_requires_exactly_one_match,
            test_replace_string_sees_the_result_of_line_operations,
            test_edit_file_returns_unified_diff,
            test_noop_replace_string_returns_empty_diff,
            test_large_diff_is_bounded_head_and_tail,
            test_replace_string_change_appears_in_diff,
            test_combined_diff_includes_line_and_string_operations,
        ]
    )


if __name__ == "__main__":
    main()
