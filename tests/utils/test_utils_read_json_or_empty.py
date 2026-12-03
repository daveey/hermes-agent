"""``utils.files.read_json_or_empty`` and ``read_json_or_none``."""

from utils import read_json_or_empty
from utils.files import read_json_or_none


def test_reads_an_object_and_treats_missing_damaged_or_non_object_files_as_empty(tmp_path):
    path = tmp_path / "store.json"
    assert read_json_or_empty(path) == {}
    path.write_text('{"task": "snapshot"}', encoding="utf-8")
    assert read_json_or_empty(path) == {"task": "snapshot"}
    path.write_text('["not a mapping"]', encoding="utf-8")
    assert read_json_or_empty(path) == {}
    path.write_text("{bad json", encoding="utf-8")
    assert read_json_or_empty(path) == {}


def test_read_json_or_none_handles_bom_invalid_utf8_directories_and_non_dicts(tmp_path):
    missing = tmp_path / "missing.json"
    assert read_json_or_none(missing) is None

    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b'\xef\xbb\xbf{"ok": true}')
    assert read_json_or_none(bom_file) == {"ok": True}
    assert read_json_or_empty(bom_file) == {"ok": True}

    empty_obj = tmp_path / "empty_obj.json"
    empty_obj.write_text("{}", encoding="utf-8")
    assert read_json_or_none(empty_obj) == {}
    assert read_json_or_empty(empty_obj) == {}

    for raw in ("[]", "123", '"hello"', "null", "{bad"):
        bom_file.write_text(raw, encoding="utf-8")
        assert read_json_or_none(bom_file) is None
        assert read_json_or_empty(bom_file) == {}

    bad_utf8 = tmp_path / "binary.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x01")
    assert read_json_or_none(bad_utf8) is None
    assert read_json_or_empty(bad_utf8) == {}

    subdir = tmp_path / "dir.json"
    subdir.mkdir()
    assert read_json_or_none(subdir) is None
    assert read_json_or_empty(subdir) == {}
