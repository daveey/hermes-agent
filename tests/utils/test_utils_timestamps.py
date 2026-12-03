"""Unit tests for ``utils.timestamps``."""

from datetime import UTC, datetime, timedelta, timezone

from utils.timestamps import parse_iso_datetime, parse_iso_epoch


def test_parse_iso_datetime_offsets_and_z_suffix():
    dt_z = parse_iso_datetime("2026-04-13T17:02:06Z")
    assert dt_z == datetime(2026, 4, 13, 17, 2, 6, tzinfo=UTC)

    dt_plus = parse_iso_datetime("2026-04-13T17:02:06+00:00")
    assert dt_plus == datetime(2026, 4, 13, 17, 2, 6, tzinfo=UTC)

    dt_offset = parse_iso_datetime(" 2026-04-13T17:02:06+02:00 ")
    assert dt_offset == datetime(2026, 4, 13, 17, 2, 6, tzinfo=timezone(timedelta(hours=2)))

    dt_compact = parse_iso_datetime("2026-04-13T17:02:06+0200")
    assert dt_compact == datetime(2026, 4, 13, 17, 2, 6, tzinfo=timezone(timedelta(hours=2)))


def test_parse_iso_datetime_naive_default_tz():
    naive = parse_iso_datetime("2026-04-13T17:02:06")
    assert naive == datetime(2026, 4, 13, 17, 2, 6)
    assert naive.tzinfo is None

    utc_filled = parse_iso_datetime("2026-04-13T17:02:06", default_tz=UTC)
    assert utc_filled == datetime(2026, 4, 13, 17, 2, 6, tzinfo=UTC)

    # Explicit offset is preserved even when default_tz is provided.
    explicit = parse_iso_datetime("2026-04-13T17:02:06+02:00", default_tz=UTC)
    assert explicit == datetime(2026, 4, 13, 17, 2, 6, tzinfo=timezone(timedelta(hours=2)))


def test_parse_iso_invalid_inputs():
    for bad in (None, "", "   ", "not-a-date", 12345, datetime(2026, 1, 1, tzinfo=UTC)):
        assert parse_iso_datetime(bad) is None
        assert parse_iso_datetime(bad, default_tz=UTC) is None
        assert parse_iso_epoch(bad) is None
        assert parse_iso_epoch(bad, default_tz=UTC) is None


def test_parse_iso_epoch_utc_and_naive():
    expected = datetime(2026, 4, 13, 17, 2, 6, tzinfo=UTC).timestamp()
    assert parse_iso_epoch("2026-04-13T17:02:06Z") == expected
    assert parse_iso_epoch("2026-04-13T17:02:06+00:00") == expected
    assert parse_iso_epoch("2026-04-13T17:02:06", default_tz=UTC) == expected

    # Naive without default_tz matches datetime.fromisoformat(...).timestamp() (local time).
    naive_str = "2026-04-13T17:02:06"
    assert parse_iso_epoch(naive_str) == datetime.fromisoformat(naive_str).timestamp()
