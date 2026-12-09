from app.ingest import _parse


def test_parse_ndjson():
    body = (
        b'{"service":"a","level":"info","message":"x"}\n'
        b'{"service":"b","level":"error","message":"y"}'
    )
    lines, _ = _parse(body)
    assert len(lines) == 2
    assert lines[1].level == "error"
    assert lines[1].service == "b"


def test_parse_json_array():
    body = b'[{"service":"a","level":"info","message":"x"}]'
    lines, _ = _parse(body)
    assert len(lines) == 1
    assert lines[0].message == "x"


def test_parse_empty_is_empty():
    assert _parse(b"   \n  ") == ([], [])


def test_time_defaults_when_absent():
    lines, _ = _parse(b'{"service":"a","level":"info","message":"x"}')
    assert lines[0].time is not None


def test_one_bad_line_does_not_reject_the_batch():
    body = (
        b'{"service":"a","level":"info","message":"x"}\n'
        b'this is not json\n'
        b'{"service":"b","level":"WARNING","message":"y"}'
    )
    lines, errors = _parse(body)
    assert [l.service for l in lines] == ["a", "b"]
    assert lines[1].level == "warn"
    assert len(errors) == 1 and errors[0].startswith("line 1:")


def test_bad_items_in_json_array_are_reported():
    lines, errors = _parse(b'[{"service":"a","message":"x"},{"message":"no service"}]')
    assert len(lines) == 1 and len(errors) == 1 and errors[0].startswith("item 1:")
