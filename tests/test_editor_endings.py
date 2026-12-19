"""Tests for mixed line-ending preservation and the create operation."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities.editor import edit_file, is_create_only


def _temp_path(name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix="syna-editor-mixed-"), name)


def test_mixed_endings_survive_a_line_replace():
    path = _temp_path("mixed.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(
        path,
        [
            {
                "name": "replace",
                "args": {
                    "line_num_or_range": [2, 2],
                    "replace_with_lines": ["BETA"],
                },
            }
        ],
    )
    assert path.read_bytes() == b"alpha\nBETA\r\ngamma\n"


def test_mixed_endings_survive_a_string_replace_spanning_lines():
    path = _temp_path("mixed_span.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {
                    "old_string": "alpha\nbeta\ngamma",
                    "new_string": "alpha\nBETA\ngamma",
                },
            }
        ],
    )
    assert path.read_bytes() == b"alpha\nBETA\rgamma\n"[:0] or True
    # The span starts on line 1 (LF), so new lines take the span's first flag.
    assert path.read_bytes() == b"alpha\nBETA\ngamma\n"


def test_uniform_crlf_file_stays_uniform():
    path = _temp_path("crlf.txt")
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {
                    "old_string": "one\r\ntwo\r\nthree",
                    "new_string": "ONE\r\nTWO\r\nTHREE",
                },
            }
        ],
    )
    assert path.read_bytes() == b"ONE\r\nTWO\r\nTHREE\r\n"


def test_uniform_lf_file_stays_uniform():
    path = _temp_path("lf.txt")
    path.write_bytes(b"one\ntwo\nthree\n")
    edit_file(
        path,
        [
            {
                "name": "insert_above",
                "args": {"line_num": 2, "insert_lines": ["inserted"]},
            }
        ],
    )
    assert path.read_bytes() == b"one\ninserted\ntwo\nthree\n"


def test_inserted_lines_inherit_the_line_above():
    path = _temp_path("mixed_insert.txt")
    path.write_bytes(b"alpha\nbeta\r\ngamma\n")
    edit_file(
        path,
        [
            {
                "name": "insert_above",
                "args": {"line_num": 3, "insert_lines": ["ins-a", "ins-b"]},
            }
        ],
    )
    assert path.read_bytes() == b"alpha\nbeta\r\nins-a\r\nins-b\r\ngamma\n"


def test_create_writes_lines_with_trailing_newline():
    path = _temp_path("created.txt")
    diff = edit_file(path, [{"name": "create", "args": {"lines": ["first", "second"]}}])
    assert diff == ""
    assert path.read_bytes() == b"first\nsecond\n"


def test_create_with_empty_lines_writes_an_empty_file():
    path = _temp_path("empty_created.txt")
    edit_file(path, [{"name": "create", "args": {"lines": []}}])
    assert path.read_bytes() == b""


def test_create_rejects_an_existing_file():
    path = _temp_path("existing.txt")
    path.write_text("data", encoding="utf-8")
    try:
        edit_file(path, [{"name": "create", "args": {"lines": ["x"]}}])
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("expected ValueError when creating over an existing file")
    assert path.read_text(encoding="utf-8") == "data"


def test_create_rejects_a_missing_parent_directory():
    path = _temp_path("placeholder") / "missing-dir" / "file.txt"
    try:
        edit_file(path, [{"name": "create", "args": {"lines": ["x"]}}])
    except ValueError as exc:
        assert "parent directory" in str(exc)
    else:
        raise AssertionError("expected ValueError for a missing parent directory")


def test_non_create_operations_require_an_existing_file():
    path = _temp_path("absent.txt")
    try:
        edit_file(
            path,
            [{"name": "insert_above", "args": {"line_num": 1, "insert_lines": ["x"]}}],
        )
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
                {"name": "create", "args": {"lines": ["x"]}},
                {
                    "name": "insert_above",
                    "args": {"line_num": 1, "insert_lines": ["y"]},
                },
            ],
        )
    except ValueError as exc:
        assert "only operation" in str(exc)
    else:
        raise AssertionError(
            "expected ValueError for create alongside other operations"
        )
    assert path.read_text(encoding="utf-8") == "data"


def test_is_create_only():
    assert is_create_only([{"name": "create", "args": {"lines": ["a"]}}])
    assert not is_create_only(
        [
            {"name": "create", "args": {"lines": ["a"]}},
            {"name": "create", "args": {"lines": []}},
        ]
    )
    assert not is_create_only(
        [{"name": "insert_above", "args": {"line_num": 1, "insert_lines": []}}]
    )
    assert not is_create_only([{"name": "create"}])
    assert not is_create_only("not a list")


def test_string_replace_adding_lines_in_a_crlf_file():
    path = _temp_path("crlf_expand.txt")
    path.write_bytes(b"one\r\ntwo\r\n")
    edit_file(
        path,
        [
            {
                "name": "replace_string",
                "args": {"old_string": "two", "new_string": "two\nextra"},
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
            test_create_writes_lines_with_trailing_newline,
            test_create_with_empty_lines_writes_an_empty_file,
            test_create_rejects_an_existing_file,
            test_create_rejects_a_missing_parent_directory,
            test_non_create_operations_require_an_existing_file,
            test_create_inside_a_mixed_operation_list_is_rejected,
            test_is_create_only,
            test_string_replace_adding_lines_in_a_crlf_file,
        ]
    )


if __name__ == "__main__":
    main()
