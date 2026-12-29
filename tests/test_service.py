from __future__ import annotations

import threading
from datetime import date, datetime

import pytest

from newstrade import service
from newstrade.feeds import IST


def at(text):
    return datetime.fromisoformat(f"2026-12-{text}").replace(tzinfo=IST)


@pytest.mark.parametrize(
    "now, collected, day_done, expected",
    [
        ("30T07:59", "30T06:00", None, "wait"),
        ("30T08:00", "30T06:00", None, "day"),
        ("30T11:00", None, None, "day"),  # started late: go straight to the market
        ("30T15:29", "30T06:00", 30, "wait"),
        ("30T15:31", "30T06:00", 30, "wait"),
        ("30T18:00", "30T06:00", 30, "collect"),
        ("30T18:01", "30T18:00", 30, "wait"),
        ("30T23:55", "30T21:00", 30, "collect"),
        ("31T04:30", "30T23:55", 30, "collect"),  # asleep at 3:00
        ("25T10:00", "25T06:00", None, "wait"),  # holiday
        ("26T10:00", "26T06:00", None, "wait"),  # Saturday
        ("26T18:00", "26T06:00", None, "collect"),
    ],
)
def test_next_step(now, collected, day_done, expected):
    done = date(2026, 12, day_done) if day_done else None
    assert service.next_step(at(now), {date(2026, 12, 25)}, at(collected) if collected else None, done) == expected


def test_second_copy_is_refused(tmp_path):
    first = service.only_one(tmp_path)
    with pytest.raises(SystemExit):
        service.only_one(tmp_path)
    first.close()
    service.only_one(tmp_path).close()


def test_evening_after_a_trading_day_still_collects(tmp_path, monkeypatch):
    """One run carries on from the live session to the evening collection."""
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    stop, did = threading.Event(), []
    clock = [at("30T09:00")]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def day(*args):
        did.append("day")
        clock[0] = at("30T15:31")

    class FakeCollector:
        def __init__(self, *args, **kwargs): ...

        def run(self, stop, once):
            did.append("collect")
            stop.set()

    def wait(seconds):
        clock[0] = max(clock[0], at("30T18:00"))
        return stop.is_set()

    stop_like = type("Stop", (), {"is_set": stop.is_set, "set": stop.set, "wait": staticmethod(wait)})()
    monkeypatch.setattr(service, "datetime", Clock)
    monkeypatch.setattr(service.live, "run", day)
    monkeypatch.setattr(service, "Collector", FakeCollector)
    service.run(tmp_path, lambda d: None, lambda: set(), stop_like)
    assert did == ["day", "collect"]
