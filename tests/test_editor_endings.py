"""Tests for mixed line-ending preservation and the create operation."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities.editor import edit_file, has_create_operation, is_create_only


def _temp_path(name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix="syna-editor-mixed-"), name)


def test_mixed_endings_survive_a_line_replace():
    path = _temp_path("mixed.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(path, [{"operation": "replace", "line": [2, 2], "text": "BETA"}])
    assert path.read_bytes() == b"alpha\nBETA\r\ngamma\n"


def test_mixed_endings_survive_a_string_replace_spanning_lines():
    path = _temp_path("mixed_span.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "alpha\nbeta\ngamma",
                "new_string": "alpha\nBETA\ngamma",
            }
        ],
    )
    assert path.read_bytes() == b"alpha\nBETA\ngamma\n"


def test_uniform_crlf_file_stays_uniform():
    path = _temp_path("crlf.txt")
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "one\r\ntwo\r\nthree",
                "new_string": "ONE\r\nTWO\r\nTHREE",
            }
        ],
    )
    assert path.read_bytes() == b"ONE\r\nTWO\r\nTHREE\r\n"


def test_uniform_lf_file_stays_uniform():
    path = _temp_path("lf.txt")
    path.write_bytes(b"one\ntwo\nthree\n")
    edit_file(path, [{"operation": "insert_above", "line": 2, "text": "inserted"}])
    assert path.read_bytes() == b"one\ninserted\ntwo\nthree\n"


def test_inserted_lines_inherit_the_line_above():
    path = _temp_path("mixed_insert.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(path, [{"operation": "insert_above", "line": 3, "text": "ins-a\nins-b"}])
    assert path.read_bytes() == b"alpha\nbeta\r\nins-a\r\nins-b\r\ngamma\n"


def test_create_writes_text_with_trailing_newline():
    path = _temp_path("created.txt")
    diff = edit_file(path, [{"operation": "create", "text": "first\nsecond"}])
    assert diff == ""
    assert path.read_bytes() == b"first\nsecond\n"


def test_create_keeps_an_existing_trailing_newline_without_doubling_it():
    path = _temp_path("created_newline.txt")
    edit_file(path, [{"operation": "create", "text": "first\nsecond\n"}])
    assert path.read_bytes() == b"first\nsecond\n"


def test_create_with_empty_text_writes_an_empty_file():
    path = _temp_path("empty_created.txt")
    edit_file(path, [{"operation": "create", "text": ""}])
    assert path.read_bytes() == b""


def test_create_rejects_an_existing_file():
    path = _temp_path("existing.txt")
    path.write_text("data", encoding="utf-8")
    try:
        edit_file(path, [{"operation": "create", "text": "x"}])
    except ValueError as exc:
        assert "already exists" in str(exc), str(exc)
        assert "no changes were written" in str(exc), str(exc)
    else:
        raise AssertionError("expected ValueError when creating over an existing file")
    assert path.read_text(encoding="utf-8") == "data"


def test_create_rejects_a_missing_parent_directory():
    path = _temp_path("placeholder") / "missing-dir" / "file.txt"
    try:
        edit_file(path, [{"operation": "create", "text": "x"}])
    except ValueError as exc:
        assert "parent directory" in str(exc), str(exc)
    else:
        raise AssertionError("expected ValueError for a missing parent directory")


def test_create_missing_text_reports_the_missing_field():
    path = _temp_path("missing_text.txt")
    try:
        edit_file(path, [{"operation": "create"}])
    except ValueError as exc:
        assert "missing required key(s): text" in str(exc), str(exc)
    else:
        raise AssertionError("expected ValueError for create without text")
    assert not path.exists()


def test_non_create_operations_require_an_existing_file():
    path = _temp_path("absent.txt")
    try:
        edit_file(path, [{"operation": "insert_above", "line": 1, "text": "x"}])
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("expected an error editing a missing file")


def test_create_inside_a_mixed_operation_list_is_rejected():
    path = _temp_path("existing2.txt")
    path.write_text("data", encoding="utf-8")
    try:
        edit_file(
            path,
            [
                {"operation": "create", "text": "x"},
                {"operation": "insert_above", "line": 1, "text": "y"},
            ],
        )
    except ValueError as exc:
        assert "only operation" in str(exc), str(exc)
    else:
        raise AssertionError(
            "expected ValueError for create alongside other operations"
        )
    assert path.read_text(encoding="utf-8") == "data"


def test_create_helpers():
    assert is_create_only([{"operation": "create", "text": "a"}])
    assert not is_create_only(
        [
            {"operation": "create", "text": "a"},
            {"operation": "create", "text": ""},
        ]
    )
    assert not is_create_only([{"operation": "insert_above", "line": 1, "text": ""}])
    assert not is_create_only([{"text": "a"}])
    assert not is_create_only("not a list")
    assert has_create_operation(
        [
            {"operation": "delete", "line": 1},
            {"operation": "create", "text": "a"},
        ]
    )
    assert not has_create_operation([{"operation": "delete", "line": 1}])


def test_string_replace_adding_lines_in_a_crlf_file():
    path = _temp_path("crlf_expand.txt")
    path.write_bytes(b"one\r\ntwo\r\n")
    edit_file(
        path,
        [
            {
                "operation": "replace_string",
                "old_string": "two",
                "new_string": "two\nextra",
            }
        ],
    )
    assert path.read_bytes() == b"one\r\ntwo\r\nextra\r\n"


def main():
    run_suite(
        [
            test_mixed_endings_survive_a_line_replace,
            test_mixed_endings_survive_a_string_replace_spanning_lines,
            test_uniform_crlf_file_stays_uniform,
            test_uniform_lf_file_stays_uniform,
            test_inserted_lines_inherit_the_line_above,
            test_create_writes_text_with_trailing_newline,
            test_create_keeps_an_existing_trailing_newline_without_doubling_it,
            test_create_with_empty_text_writes_an_empty_file,
            test_create_rejects_an_existing_file,
            test_create_rejects_a_missing_parent_directory,
            test_create_missing_text_reports_the_missing_field,
            test_non_create_operations_require_an_existing_file,
            test_create_inside_a_mixed_operation_list_is_rejected,
            test_create_helpers,
            test_string_replace_adding_lines_in_a_crlf_file,
        ]
    )


if __name__ == "__main__":
    main()
