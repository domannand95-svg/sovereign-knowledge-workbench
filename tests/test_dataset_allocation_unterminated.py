"""A nesting-only precheck must leave malformed strings to the JSON parser."""
from test_dataset_allocation_file_size import invoke


def test_unterminated_reason_keeps_parser_refusal(tmp_path):
    path = tmp_path / "input.jsonl"
    # A blank line then just one open container. The escaped quote does not
    # close the value, so even the final opening delimiters are string text.
    path.write_bytes(b"\r\n" + br'{"reason":"private \\ \" [[[{{{')
    result, events = invoke(tmp_path, tmp_path / "state.db", path)
    assert "JSON parse" in events
    assert result.returncode == 3
    assert result.stdout == ""
    assert result.stderr == "workbench failed closed: archive-dataset-allocate: physical line 2: invalid JSON. Nothing was imported\n"
