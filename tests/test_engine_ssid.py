"""A person who is an SSID (people.<name>.ssids): any station on it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from openwrt_presence.config import Config
from openwrt_presence.domain import (
    AwayState,
    HomeState,
    Mac,
    NodeName,
    PersonName,
    StationReading,
)
from openwrt_presence.engine import PresenceEngine

GUEST = PersonName("guest")


@pytest.fixture
def config() -> Config:
    return Config.from_dict(
        {
            "mqtt": {"host": "localhost", "port": 1883, "topic_prefix": "t"},
            "nodes": {
                "ap-garden": {"room": "garden", "exit": True},
                "ap-living": {"room": "livingroom"},
            },
            "departure_timeout": 120,
            "away_timeout": 64800,
            "people": {
                "alice": {"macs": ["aa:bb:cc:dd:ee:01"]},
                "guest": {"ssids": ["GuestNet"]},
            },
        }
    )


def _r(mac: str, ap: str, rssi: int, ssid: str | None) -> StationReading:
    return StationReading(mac=Mac(mac), ap=NodeName(ap), rssi=rssi, ssid=ssid)


def _ts(seconds: float = 0) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)


def _guest(changes: list) -> list:
    return [c for c in changes if c.person == GUEST]


class TestSsidPerson:
    def test_any_station_on_the_ssid_marks_them_home(self, config):
        engine = PresenceEngine(config)
        changes = engine.process_snapshot(
            _ts(0), [_r("02:00:00:00:00:07", "ap-living", -60, "GuestNet")]
        )
        assert len(changes) == 1
        assert isinstance(changes[0], HomeState)
        assert changes[0].person == GUEST
        assert changes[0].room == "livingroom"

    def test_station_on_another_ssid_ignored(self, config):
        engine = PresenceEngine(config)
        changes = engine.process_snapshot(
            _ts(0), [_r("02:00:00:00:00:07", "ap-living", -60, "Mercury")]
        )
        assert changes == []

    def test_station_without_ssid_ignored(self, config):
        engine = PresenceEngine(config)
        changes = engine.process_snapshot(
            _ts(0), [_r("02:00:00:00:00:07", "ap-living", -60, None)]
        )
        assert changes == []

    def test_a_known_mac_on_the_ssid_stays_its_owner(self, config):
        engine = PresenceEngine(config)
        changes = engine.process_snapshot(
            _ts(0), [_r("aa:bb:cc:dd:ee:01", "ap-living", -50, "GuestNet")]
        )
        assert [c.person for c in changes] == ["alice"]
        assert engine.get_person_state(GUEST).home is False

    def test_empty_ssid_departs_after_departure_timeout_on_interior_node(self, config):
        """The guest SSID empty for departure_timeout = the guest left, whatever AP
        it was on: not the 18h interior-node safety net."""
        engine = PresenceEngine(config)
        engine.process_snapshot(
            _ts(0), [_r("02:00:00:00:00:07", "ap-living", -60, "GuestNet")]
        )
        assert engine.process_snapshot(_ts(10), []) == []
        assert engine.process_snapshot(_ts(129), []) == []
        changes = engine.process_snapshot(_ts(131), [])
        assert len(changes) == 1
        assert isinstance(changes[0], AwayState)
        assert changes[0].person == GUEST
        assert changes[0].last_mac == "02:00:00:00:00:07"

    def test_home_until_the_last_station_leaves(self, config):
        engine = PresenceEngine(config)
        engine.process_snapshot(
            _ts(0),
            [
                _r("02:00:00:00:00:07", "ap-living", -60, "GuestNet"),
                _r("02:00:00:00:00:08", "ap-garden", -70, "GuestNet"),
            ],
        )
        engine.process_snapshot(
            _ts(10), [_r("02:00:00:00:00:08", "ap-garden", -70, "GuestNet")]
        )
        assert (
            _guest(
                engine.process_snapshot(
                    _ts(200),
                    [
                        _r("02:00:00:00:00:08", "ap-garden", -70, "GuestNet"),
                    ],
                )
            )
            == []
        )
        assert engine.get_person_state(GUEST).home is True
        engine.process_snapshot(_ts(210), [])
        changes = engine.process_snapshot(_ts(331), [])
        assert [type(c) for c in changes] == [AwayState]

    def test_a_new_mac_keeps_them_home(self, config):
        """A phone that changes its random MAC: the old one departs,
        the new one is on the guest SSID, the guest never leaves."""
        engine = PresenceEngine(config)
        engine.process_snapshot(
            _ts(0), [_r("2a:00:00:00:00:01", "ap-living", -60, "GuestNet")]
        )
        for t in (10, 200, 400):
            changes = engine.process_snapshot(
                _ts(t), [_r("2a:00:00:00:00:02", "ap-living", -58, "GuestNet")]
            )
            assert changes == []
        assert engine.get_person_state(GUEST).home is True

    def test_comes_back_after_leaving(self, config):
        engine = PresenceEngine(config)
        on = [_r("02:00:00:00:00:07", "ap-garden", -60, "GuestNet")]
        engine.process_snapshot(_ts(0), on)
        engine.process_snapshot(_ts(10), [])
        engine.process_snapshot(_ts(200), [])
        assert engine.get_person_state(GUEST).home is False
        changes = engine.process_snapshot(_ts(300), on)
        assert [type(c) for c in changes] == [HomeState]
