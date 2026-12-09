from app.model import LogLine, normalize_level


def _line(level):
    return LogLine(service="s", message="m", level=level)


def test_common_spellings_map_to_canonical_levels():
    assert _line("ERROR").level == "error"
    assert _line("Warning").level == "warn"
    assert _line("fatal").level == "error"
    assert _line("CRIT").level == "error"
    assert _line("trace").level == "debug"
    assert _line("notice").level == "info"
    assert _line(" info ").level == "info"


def test_unknown_level_is_kept_but_never_counts_as_error():
    line = _line("verbose-ish")
    assert line.level == "info"
    assert line.fields["original_level"] == "verbose-ish"


def test_normalize_level_unknown_is_none():
    assert normalize_level("nope") is None
    assert normalize_level("") is None
