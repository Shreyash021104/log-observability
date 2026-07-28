from app.ingest import _parse


def test_parse_ndjson():
    body = (
        b'{"service":"a","level":"info","message":"x"}\n'
        b'{"service":"b","level":"error","message":"y"}'
    )
    lines = _parse(body)
    assert len(lines) == 2
    assert lines[1].level == "error"
    assert lines[1].service == "b"


def test_parse_json_array():
    body = b'[{"service":"a","level":"info","message":"x"}]'
    lines = _parse(body)
    assert len(lines) == 1
    assert lines[0].message == "x"


def test_parse_empty_is_empty():
    assert _parse(b"   \n  ") == []


def test_time_defaults_when_absent():
    lines = _parse(b'{"service":"a","level":"info","message":"x"}')
    assert lines[0].time is not None
