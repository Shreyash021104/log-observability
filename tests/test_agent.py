"""The agent's delivery guarantees, without a network: failed posts keep the
batch, offsets only advance after the ingest API accepted the lines, a restart
resumes from the saved offset, half-written lines wait, rotation restarts."""
import os

from app.agent import Item, OffsetStore, Shipper, read_new_lines, start_position


def _items(path, n):
    st = os.stat(path)
    _, _, items = read_new_lines(path, st.st_ino, 0)
    return items[:n]


def test_failed_post_keeps_batch_and_does_not_commit(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("one\ntwo\n")
    offsets = OffsetStore(str(tmp_path / "state.json"))
    calls = []

    def post(body):
        calls.append(body)
        if len(calls) == 1:
            raise ConnectionError("down")
        if len(calls) == 2:
            return 503
        return 202

    s = Shipper(post, offsets, sleep=lambda _: None)
    for it in _items(str(log), 2):
        s.add(it)
    assert s.flush() is False and len(s.buf) == 2 and s.backoff > 0
    assert offsets.get(str(log)) is None
    assert s.flush() is False and len(s.buf) == 2
    assert s.flush() is True and s.buf == [] and s.backoff == 0
    assert calls[-1] == b"one\ntwo" and s.shipped == 2
    assert offsets.get(str(log))["offset"] == len("one\ntwo\n")


def test_backoff_is_exponential_and_capped(tmp_path):
    s = Shipper(lambda b: 500, OffsetStore(str(tmp_path / "s.json")), sleep=lambda _: None)
    s.add(Item("x", "l", 1, 2))
    seen = []
    for _ in range(10):
        s.flush()
        seen.append(s.backoff)
    assert seen[:4] == [0.5, 1.0, 2.0, 4.0]
    assert max(seen) == 30.0


def test_client_error_skips_batch_instead_of_retrying_forever(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("garbage\n")
    offsets = OffsetStore(str(tmp_path / "s.json"))
    s = Shipper(lambda b: 400, offsets)
    for it in _items(str(log), 1):
        s.add(it)
    assert s.flush() is True and s.dropped == 1
    assert offsets.get(str(log))["offset"] == len("garbage\n")


def test_restart_resumes_from_saved_offset(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("one\ntwo\n")
    state = str(tmp_path / "s.json")
    s = Shipper(lambda b: 202, OffsetStore(state))
    for it in _items(str(log), 1):  # only "one" is shipped
        s.add(it)
    s.flush()
    with open(log, "a") as f:
        f.write("three\n")  # written while the agent is "down"

    fresh = OffsetStore(state)  # a new agent process
    inode, offset = start_position(str(log), fresh)
    _, _, items = read_new_lines(str(log), inode, offset)
    assert [i.line for i in items] == ["two", "three"]


def test_unknown_file_starts_at_end(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("old history\n")
    inode, offset = start_position(str(log), OffsetStore(str(tmp_path / "s.json")))
    assert offset == len("old history\n")


def test_partial_line_waits_for_newline(tmp_path):
    log = tmp_path / "a.log"
    log.write_text('{"a":1}\n{"b":')
    ino = os.stat(log).st_ino
    ino, off, items = read_new_lines(str(log), ino, 0)
    assert [i.line for i in items] == ['{"a":1}']
    with open(log, "a") as f:
        f.write("2}\n")
    _, _, items = read_new_lines(str(log), ino, off)
    assert [i.line for i in items] == ['{"b":2}']


def test_rotation_and_truncation_restart_from_zero(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("aaaa\nbbbb\n")
    ino = os.stat(log).st_ino
    ino, off, _ = read_new_lines(str(log), ino, 0)
    log.write_text("c\n")  # truncated in place, shorter than before
    _, _, items = read_new_lines(str(log), ino, off)
    assert [i.line for i in items] == ["c"]

    os.rename(log, tmp_path / "a.log.1")  # rotated
    log.write_text("new file\n")
    _, _, items = read_new_lines(str(log), ino, 2)
    assert [i.line for i in items] == ["new file"]
