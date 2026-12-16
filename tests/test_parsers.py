"""Parsing real-world log formats (no database): JSON from popular loggers,
Docker json-file, logfmt, nginx access logs, syslog, plain text, multiline
stack traces, and the agent's record reader that keeps offsets correct."""
import json
from datetime import datetime, timezone

import pytest

from app.agent import Item, OffsetStore, RecordReader, Shipper, parse_args, read_new_lines
from app.model import LogLine
from app.parsers import (Assembler, parse_lines, parse_record, parse_record_with_format,
                         parse_time, service_from_path)
from app.sample import nginx_line, python_lines


def test_logscope_shaped_json_is_unchanged():
    raw = {"time": "2026-12-16T12:00:00+00:00", "service": "api", "level": "error",
           "message": "x", "trace_id": "abc123", "fields": {"status": "500", "region": "eu"}}
    got = parse_record(json.dumps(raw), "auto", "file")
    assert got == LogLine.model_validate(raw)


def test_pino_numeric_levels_epoch_ms_and_name():
    line = '{"level":50,"time":1797422400123,"name":"checkout","msg":"payment declined","reqId":7,"err":{"type":"Error"}}'
    got, fmt = parse_record_with_format(line, "auto", "file")
    assert fmt == "json"
    assert (got.level, got.service, got.message) == ("error", "checkout", "payment declined")
    assert got.time == datetime(2026, 12, 16, 12, 0, 0, 123000, tzinfo=timezone.utc)
    assert got.fields == {"reqId": "7", "err.type": "Error"}
    assert parse_record('{"level":40,"msg":"m"}').level == "warn"
    assert parse_record('{"level":20,"msg":"m"}').level == "debug"


def test_journald_json_priority_unit_and_microseconds():
    line = json.dumps({"MESSAGE": "Started nginx", "PRIORITY": "3", "_SYSTEMD_UNIT": "nginx.service",
                       "__REALTIME_TIMESTAMP": "1797422400000000", "_PID": "1"})
    got = parse_record(line, "json", "file")
    assert (got.level, got.service, got.message) == ("error", "nginx.service", "Started nginx")
    assert got.time.year == 2026 and got.fields == {"_PID": "1"}


def test_zap_and_logrus_and_structlog_keys():
    zap = parse_record('{"level":"warn","ts":1797422400.5,"msg":"slow","caller":"x.go:12","traceId":"t1"}')
    assert zap.level == "warn" and zap.trace_id == "t1" and zap.fields == {"caller": "x.go:12"}
    struct = parse_record('{"event":"user signed in","log_level":"info","timestamp":"2026-12-16T12:00:00Z","user":"u1"}')
    assert struct.message == "user signed in" and struct.fields["user"] == "u1"


def test_unknown_level_is_kept_and_filed_as_info():
    got = parse_record('{"level":"verbose","msg":"m"}')
    assert got.level == "info" and got.fields["original_level"] == "verbose"


def test_docker_json_file_parses_inner_json_and_keeps_stream():
    inner = json.dumps({"level": "error", "msg": "db ping failed", "err": "refused"})
    line = json.dumps({"log": inner + "\n", "stream": "stderr", "time": "2026-12-16T12:00:05.123456789Z"})
    got, fmt = parse_record_with_format(line, "auto", "abc123def456")
    assert fmt == "docker"
    assert (got.level, got.message, got.service) == ("error", "db ping failed", "abc123def456")
    assert got.fields == {"err": "refused", "stream": "stderr"}
    assert got.time == datetime(2026, 12, 16, 12, 0, 5, 123456, tzinfo=timezone.utc)


def test_docker_plain_text_inside_uses_docker_time():
    line = json.dumps({"log": "Server listening on :8080\n", "stream": "stdout", "time": "2026-12-16T12:00:00Z"})
    got = parse_record(line, "docker", "web")
    assert got.message == "Server listening on :8080" and got.level == "info"
    assert got.time == datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def test_logfmt_with_quotes():
    got, fmt = parse_record_with_format(
        'time=2026-12-16T12:00:04Z level=warn msg="slow query on orders" duration=1.8s trace_id=4bf92f35', "auto", "db")
    assert fmt == "logfmt"
    assert (got.level, got.message, got.trace_id) == ("warn", "slow query on orders", "4bf92f35")
    assert got.fields == {"duration": "1.8s"}
    assert got.time == datetime(2026, 12, 16, 12, 0, 4, tzinfo=timezone.utc)


@pytest.mark.parametrize("status,level", [(200, "info"), (304, "info"), (404, "warn"), (502, "error")])
def test_nginx_combined_status_sets_level(status, level):
    line = f'203.0.113.9 - bob [16/Dec/2026:17:30:01 +0530] "POST /api/checkout HTTP/1.1" {status} 157 "https://x/cart" "Mozilla/5.0"'
    got, fmt = parse_record_with_format(line, "auto", "web")
    assert fmt == "nginx" and got.level == level and got.service == "web"
    assert got.fields["method"] == "POST" and got.fields["path"] == "/api/checkout"
    assert got.fields["status"] == str(status) and got.fields["remote_user"] == "bob"
    assert got.time == datetime(2026, 12, 16, 12, 0, 1, tzinfo=timezone.utc)


def test_nginx_common_format_without_referer():
    got = parse_record('10.0.0.1 - - [16/Dec/2026:12:00:00 +0000] "GET / HTTP/1.0" 200 -', "nginx", "web")
    assert got.fields["bytes"] == "-" and "user_agent" not in got.fields


def test_syslog_program_host_pid_and_level_word():
    got, fmt = parse_record_with_format("Dec 16 12:00:00 web1 sshd[2211]: error: Failed password for root", "auto", "x")
    assert fmt == "syslog"
    assert (got.service, got.level, got.message) == ("sshd", "error", "Failed password for root")
    assert got.fields == {"host": "web1", "pid": "2211"}


@pytest.mark.parametrize("line,level,msg", [
    ("2026-12-16 12:00:01,123 ERROR app.db: connection refused", "error", "app.db: connection refused"),
    ("[2026-12-16T12:00:01Z] [warn] disk at 91%", "warn", "disk at 91%"),
    ("2026-12-16T12:00:01.5+05:30 INFO started", "info", "started"),
    ("app.db - WARNING - pool exhausted", "warn", "app.db - WARNING - pool exhausted"),
    ("just some words", "info", "just some words"),
])
def test_plain_text_timestamp_and_level(line, level, msg):
    got, fmt = parse_record_with_format(line, "auto", "svc")
    assert fmt == "text" and got.level == level and got.message == msg and got.service == "svc"


def test_plain_text_time_is_parsed_with_offset():
    got = parse_record("2026-12-16T17:30:01.5+05:30 INFO started")
    assert got.time == datetime(2026, 12, 16, 12, 0, 1, 500000, tzinfo=timezone.utc)


def test_trace_id_found_in_text():
    assert parse_record("2026-12-16 12:00:00 INFO done trace_id=4bf92f3577b34da6").trace_id == "4bf92f3577b34da6"


def test_forced_format_falls_back_to_text_instead_of_rejecting():
    got, fmt = parse_record_with_format("not json at all", "json", "svc")
    assert fmt == "text" and got.message == "not json at all"


def test_unknown_format_is_an_error():
    with pytest.raises(ValueError):
        parse_record("x", "xml")
    with pytest.raises(ValueError):
        parse_lines(["x"], "xml")


def test_parse_time_variants():
    assert parse_time("2026-12-16T12:00:00.123456789Z") == datetime(2026, 12, 16, 12, 0, 0, 123456, tzinfo=timezone.utc)
    assert parse_time(1797422400) == parse_time(1797422400000) == parse_time("1797422400000000")
    assert parse_time("nonsense") is None and parse_time(True) is None and parse_time(-1) is None


PY_TRACE = """2026-12-16 12:00:01,204 INFO billing: charging inv_42
2026-12-16 12:00:01,377 ERROR billing: charge failed
Traceback (most recent call last):
  File "/app/worker.py", line 88, in charge
    resp = gateway.charge(invoice)
TimeoutError: gateway did not answer in 5s
2026-12-16 12:00:02,010 WARNING billing: retrying"""


def test_python_traceback_becomes_one_log():
    logs = parse_lines(PY_TRACE.split("\n"), "auto", "billing")
    assert [l.level for l in logs] == ["info", "error", "warn"]
    assert logs[1].message.startswith("billing: charge failed\nTraceback")
    assert logs[1].message.endswith("TimeoutError: gateway did not answer in 5s")


def test_java_stack_trace_becomes_one_log():
    java = """2026-12-16 12:00:00.000 ERROR [main] c.e.App - boom
java.lang.IllegalStateException: bad
\tat com.example.App.run(App.java:10)
\t... 3 more
Caused by: java.io.IOException: disk
\tat com.example.Io.read(Io.java:5)
2026-12-16 12:00:01.000 INFO [main] c.e.App - recovered""".split("\n")
    logs = parse_lines(java, "auto", "app")
    assert len(logs) == 2 and logs[0].level == "error" and "Caused by: java.io.IOException" in logs[0].message


def test_untimestamped_plain_lines_are_not_glued_together():
    logs = parse_lines(["hello", "world", "  indented belongs to world", "again"], "auto", "s")
    assert [l.message for l in logs] == ["hello", "world\n  indented belongs to world", "again"]


def test_multiline_can_be_turned_off_and_json_never_joins():
    assert len(parse_lines(PY_TRACE.split("\n"), multiline=False)) == 7
    assert len(parse_lines(['{"msg":"a"}', '  {"msg":"b"}', '{"msg":"c"}'])) == 3


def test_assembler_caps_record_size():
    asm = Assembler()
    out = asm.push("2026-12-16 12:00:00 ERROR x")
    for i in range(600):
        out += asm.push(f"  frame {i}")
    out += asm.flush()
    assert len(out) == 2 and out[0][0].count("\n") == 499


def test_service_from_path():
    cid = "a" * 64
    assert service_from_path(f"/var/lib/docker/containers/{cid}/{cid}-json.log") == "a" * 12
    assert service_from_path("/var/log/nginx/access.log") == "access"
    assert service_from_path("logs/billing.log.1") == "billing"


def test_sample_formats_parse_as_expected():
    rec, fmt = parse_record_with_format(nginx_line(0.0), "auto", "web")
    assert fmt == "nginx" and rec.level in ("info", "warn")
    lines = python_lines("billing", error_rate=1.0)
    logs = parse_lines(lines, "auto", "billing")
    assert len(logs) == 1 and logs[0].level == "error" and "Traceback" in logs[0].message


# ---- the agent's record reader -----------------------------------------

def test_record_reader_joins_and_commits_offset_of_last_line(tmp_path):
    log = tmp_path / "billing.log"
    log.write_text(PY_TRACE + "\n")
    st = log.stat()
    _, end, items = read_new_lines(str(log), st.st_ino, 0)
    assert items[2].line == "Traceback (most recent call last):"
    assert items[3].line.startswith("  File")  # indentation kept
    reader = RecordReader(str(log))
    ready = reader.feed(items)
    assert len(ready) == 2  # the WARNING line is still pending
    error = LogLine.from_json(ready[1].line)
    assert error.service == "billing" and error.level == "error" and "TimeoutError" in error.message
    assert ready[1].end_offset == items[5].end_offset  # last traceback line
    rest = reader.idle()
    assert len(rest) == 1 and rest[0].end_offset == end
    assert reader.idle() == []


def test_agent_ships_plain_text_instead_of_skipping_it(tmp_path):
    """Before parsers the ingest API answered 400 to plain text and the agent
    skipped the lines. Now every line arrives as valid JSON."""
    from app.ingest import _parse

    log = tmp_path / "access.log"
    log.write_text(nginx_line(0.5) + "\n" + "plain words\n")
    st = log.stat()
    _, _, items = read_new_lines(str(log), st.st_ino, 0)
    reader = RecordReader(str(log), "auto", "web")
    ready = reader.feed(items) + reader.idle()
    sent = []
    shipper = Shipper(lambda b: sent.append(b) or 202, OffsetStore(str(tmp_path / "s.json")))
    for it in ready:
        shipper.add(it)
    assert shipper.flush() and shipper.dropped == 0 and shipper.shipped == 2
    good, errors = _parse(sent[0])
    assert errors == [] and [l.service for l in good] == ["web", "web"]


def test_record_reader_rejects_unknown_format(tmp_path):
    with pytest.raises(ValueError):
        RecordReader(str(tmp_path / "a.log"), "xml")


def test_agent_cli_options(monkeypatch):
    monkeypatch.delenv("AGENT_FORMAT", raising=False)
    monkeypatch.delenv("AGENT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_MULTILINE", raising=False)
    o = parse_args(["--format", "nginx", "--service=web", "--no-multiline", "/var/log/a.log"])
    assert o == {"files": ["/var/log/a.log"], "fmt": "nginx", "service": "web", "multiline": False}
    d = parse_args([])
    assert d["fmt"] == "auto" and d["multiline"] and "logs/web.log" in d["files"]
    monkeypatch.setenv("AGENT_FORMAT", "docker")
    assert parse_args(["x.log"])["fmt"] == "docker"
    for bad in (["--format", "xml"], ["--bogus"], ["--service"]):
        with pytest.raises(ValueError):
            parse_args(bad)


def test_item_type_unchanged():
    # Offsets store still works with records produced by the reader.
    assert Item("p", "{}", 1, 2).end_offset == 2
