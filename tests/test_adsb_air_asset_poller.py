"""
Unit tests for modules/pollers/impl/adsb_air_asset.py.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from pathlib import Path

_HERE = Path(__file__).parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _stub_leaf(name: str, **attrs):
    mod = type(sys)(name)
    mod.__name__ = name
    mod.__package__ = name.rsplit(".", 1)[0] if "." in name else name
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


_stub_leaf(
    "modules.config",
    DB_PATH=":memory:",
    TALK_BASE="http://talk.test",
    TALK_USER="user",
    TALK_PASS="pass",
    TALK_ROOMS={"apd": "room_apd", "incidents": "room_incidents"},
)
_CONFIG = sys.modules["modules.config"]
_stub_leaf("modules.incident_engine", _atak_post_marker=lambda *a, **kw: None)
_INCIDENT = sys.modules["modules.incident_engine"]
_stub_leaf("modules.pollers", _pi_command_queue=[], send_dm_alert=lambda *a, **kw: None)
_stub_leaf("modules.pollers_legacy", send_dm_alert=lambda *a, **kw: None)
_LEGACY = sys.modules["modules.pollers_legacy"]

import importlib.util as _ilu  # noqa: E402


def _load_from_file(dotted_name: str, rel_path: str):
    spec = _ilu.spec_from_file_location(dotted_name, str(_ROOT / rel_path))
    mod = _ilu.module_from_spec(spec)
    sys.modules[dotted_name] = mod
    spec.loader.exec_module(mod)
    return mod


_load_from_file("modules.pollers.base", "modules/pollers/base.py")
_stub_leaf("modules.pollers.impl")
adsb = _load_from_file(
    "modules.pollers.impl.adsb_air_asset",
    "modules/pollers/impl/adsb_air_asset.py",
)

from modules.pollers.base import BasePoller  # noqa: E402
from modules.pollers.impl.adsb_air_asset import (  # noqa: E402
    ADSB_INTERVAL,
    ADSBAirAssetPoller,
    check_orbit,
)


class ADSBAirAssetPollerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        ADSBAirAssetPoller.ensure_schema(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE incidents (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "ts_start REAL, ts_updated REAL, itype TEXT, description TEXT, "
            "agencies TEXT, tgids TEXT, location TEXT, lat REAL, lon REAL, status TEXT)",
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        Path(self.db_path).unlink(missing_ok=True)
        # The fallback refractory is class-level state; a test that trips it
        # must not leak into the next one.
        with ADSBAirAssetPoller._fallback_lock:
            ADSBAirAssetPoller._fallback_failed_at = 0.0

    def _unknown_helo(self, icao="abc123"):
        return {
            "hex": icao,
            "flight": "TEST1",
            "lat": 30.25,
            "lon": -97.75,
            "alt_baro": 1200,
            "track": 90,
            "gs": 80,
            "category": "A7",
        }

    def _leo(self):
        ac = self._unknown_helo("a820f8")
        ac["flight"] = "AIR1"
        ac["category"] = "A1"
        return ac

    def _insert_adsb_point(
        self,
        conn,
        ts,
        lat,
        lon,
        heading,
        speed=70,
        alt=1200,
        icao="a820f8",
        is_leo=1,
    ):
        conn.execute(
            "INSERT INTO aircraft_positions "
            "(ts,icao24,callsign,lat,lon,alt_ft,heading,speed_kts,is_leo,label) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, icao, "AIR1", lat, lon, alt, heading, speed, is_leo, "APD Air1"),
        )

    def test_is_base_poller_with_expected_interval(self):
        poller = ADSBAirAssetPoller()
        self.assertIsInstance(poller, BasePoller)
        self.assertEqual(poller.interval, ADSB_INTERVAL)

    def test_run_propagates_fetch_error_after_logging(self):
        poller = ADSBAirAssetPoller()
        runtime_modules = {
            "modules.config": _CONFIG,
            "modules.incident_engine": _INCIDENT,
            "modules.pollers_legacy": _LEGACY,
        }

        with mock.patch.dict(sys.modules, runtime_modules), \
             mock.patch.dict(_CONFIG.__dict__, {"DB_PATH": self.db_path}), \
             mock.patch.object(
                 poller,
                 "fetch_aircraft",
                 side_effect=RuntimeError("network down"),
             ), \
             self.assertLogs("ADSBAirAssetPoller", level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "network down"):
                poller.run()

        self.assertIn("[adsb] fetch error: network down", logs.output[0])

    def _stub_aircraft_module(self, snapshot):
        """Stub modules.aircraft for snapshot_aircraft(), bypassing any real import.

        The stubs are plain module objects here; mock.patch.dict(sys.modules,
        ...) inserts and removes them, so nothing leaks into other test
        modules (a leaked spec-less "modules" stub breaks later imports).
        The attribute is set on a stubbed parent package so `from modules
        import aircraft` resolves to the stub even when the real
        modules.aircraft was already imported by another test module.
        """
        aircraft_mod = type(sys)("modules.aircraft")
        aircraft_mod.__package__ = "modules"
        aircraft_mod._snapshot_lock = threading.Lock()
        aircraft_mod._snapshot = snapshot
        package = type(sys)("modules")
        package.__path__ = []
        package.aircraft = aircraft_mod
        return {"modules": package, "modules.aircraft": aircraft_mod}

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_fetch_aircraft_prefers_fresh_selfeed_snapshot(self, mock_urlopen):
        now = time.time()
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": now - 10,
            "received_at": now,
            "aircraft": [{"hex": "a820f8", "lat": 30.25, "lon": -97.75}],
        })):
            data = ADSBAirAssetPoller.fetch_aircraft()

        self.assertEqual(data["ac"], [{"hex": "a820f8", "lat": 30.25, "lon": -97.75}])
        self.assertEqual(data["now"], now - 10)
        mock_urlopen.assert_not_called()

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_fetch_aircraft_falls_back_to_remote_when_snapshot_stale(self, mock_urlopen):
        mock_urlopen.return_value = mock.MagicMock(
            read=lambda: b'{"now": 5, "ac": [{"hex": "abc"}]}'
        )
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": 0,
            "received_at": time.time() - adsb.ADSB_SNAPSHOT_MAX_AGE - 1,
            "aircraft": [{"hex": "stale"}],
        })):
            data = ADSBAirAssetPoller.fetch_aircraft()

        self.assertEqual(data["ac"], [{"hex": "abc"}])
        mock_urlopen.assert_called_once()

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_fetch_aircraft_respects_fallback_refractory(self, mock_urlopen):
        """A recent fallback failure must raise locally, not re-hit the API.

        The 2026-11-30 prod incident: with the selfeed snapshot stale, the
        poller called api.adsb.lol on every attempt and kept the rate-limited
        host IP pinned in 429s.
        """
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": 0,
            "received_at": time.time() - adsb.ADSB_SNAPSHOT_MAX_AGE - 1,
            "aircraft": [{"hex": "stale"}],
        })), mock.patch.object(
            ADSBAirAssetPoller, "_fallback_failed_at", time.time() - 30.0,
        ):
            with self.assertRaisesRegex(RuntimeError, "fallback in cooldown"):
                ADSBAirAssetPoller.fetch_aircraft()

        mock_urlopen.assert_not_called()

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_failed_fallback_sets_refractory_timestamp(self, mock_urlopen):
        mock_urlopen.side_effect = OSError("429-like failure")
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": 0,
            "received_at": time.time() - adsb.ADSB_SNAPSHOT_MAX_AGE - 1,
            "aircraft": [{"hex": "stale"}],
        })):
            with self.assertRaises(OSError):
                ADSBAirAssetPoller.fetch_aircraft()

        with ADSBAirAssetPoller._fallback_lock:
            failed_at = ADSBAirAssetPoller._fallback_failed_at
        self.assertGreater(failed_at, time.time() - 5.0)

        # A later attempt inside the refractory must not reach the API.
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": 0,
            "received_at": time.time() - adsb.ADSB_SNAPSHOT_MAX_AGE - 1,
            "aircraft": [{"hex": "stale"}],
        })):
            mock_urlopen.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "fallback in cooldown"):
                ADSBAirAssetPoller.fetch_aircraft()
        mock_urlopen.assert_not_called()

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_successful_fallback_clears_refractory(self, mock_urlopen):
        mock_urlopen.return_value = mock.MagicMock(
            read=lambda: b'{"now": 5, "ac": [{"hex": "abc"}]}'
        )
        with mock.patch.dict(sys.modules, self._stub_aircraft_module({
            "now": 0,
            "received_at": time.time() - adsb.ADSB_SNAPSHOT_MAX_AGE - 1,
            "aircraft": [{"hex": "stale"}],
        })), mock.patch.object(
            ADSBAirAssetPoller, "_fallback_failed_at",
            time.time() - adsb.ADSB_FALLBACK_REFRACTORY - 1,
        ):
            data = ADSBAirAssetPoller.fetch_aircraft()

        self.assertEqual(data["ac"], [{"hex": "abc"}])
        with ADSBAirAssetPoller._fallback_lock:
            self.assertEqual(ADSBAirAssetPoller._fallback_failed_at, 0.0)

    def test_snapshot_aircraft_returns_none_when_empty(self):
        with mock.patch.dict(sys.modules, self._stub_aircraft_module(
            {"now": 0.0, "received_at": 0.0, "aircraft": []},
        )):
            self.assertIsNone(ADSBAirAssetPoller.snapshot_aircraft())

    def test_normalize_filters_ground_high_and_non_helo_unknowns(self):
        self.assertIsNone(ADSBAirAssetPoller.normalize_aircraft({"hex": "abc", "lat": 1, "lon": 2, "alt_baro": "ground"}))
        self.assertIsNone(ADSBAirAssetPoller.normalize_aircraft({**self._unknown_helo(), "alt_baro": 6000}))
        self.assertIsNone(ADSBAirAssetPoller.normalize_aircraft({**self._unknown_helo(), "category": "A1"}))

        normalized = ADSBAirAssetPoller.normalize_aircraft(self._unknown_helo())
        self.assertEqual(normalized["icao24"], "abc123")
        self.assertFalse(normalized["is_leo"])
        self.assertEqual(normalized["display_label"], "Unknown Helicopter")

    def test_store_position_for_unknown_helo_and_post_marker(self):
        poller = ADSBAirAssetPoller()
        marker = mock.Mock()

        with mock.patch.object(adsb.threading.Thread, "start", lambda self: self._target(*self._args)):
            result = poller.process_aircraft(
                self._unknown_helo(),
                10_000.0,
                self.db_path,
                "http://talk.test",
                "user",
                "pass",
                {"apd": "room_apd", "incidents": "room_incidents"},
                marker,
            )

        self.assertEqual(result, "non-leo")
        marker.assert_called_once()
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT icao24, is_leo, label FROM aircraft_positions").fetchone()
        conn.close()
        self.assertEqual(row, ("abc123", 0, "TEST1"))

    def test_refractory_suppresses_duplicate_alert_but_stores_position(self):
        poller = ADSBAirAssetPoller()
        marker = mock.Mock()

        with mock.patch.object(adsb.threading.Thread, "start", lambda self: self._target(*self._args)):
            self.assertEqual(
                poller.process_aircraft(
                    self._unknown_helo(),
                    10_000.0,
                    self.db_path,
                    "",
                    "",
                    "",
                    {},
                    marker,
                ),
                "non-leo",
            )
            self.assertEqual(
                poller.process_aircraft(
                    self._unknown_helo(),
                    10_100.0,
                    self.db_path,
                    "",
                    "",
                    "",
                    {},
                    marker,
                ),
                "refractory",
            )

        self.assertEqual(marker.call_count, 1)
        conn = sqlite3.connect(self.db_path)
        count = conn.execute("SELECT COUNT(*) FROM aircraft_positions").fetchone()[0]
        conn.close()
        self.assertEqual(count, 2)

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_leo_aircraft_creates_incident_and_marker(self, mock_urlopen):
        poller = ADSBAirAssetPoller()
        marker = mock.Mock()

        with mock.patch.object(adsb.threading.Thread, "start", lambda self: self._target(*self._args)):
            result = poller.process_aircraft(
                self._leo(),
                10_000.0,
                self.db_path,
                "http://talk.test",
                "user",
                "pass",
                {"apd": "room_apd", "incidents": "room_incidents"},
                marker,
            )

        self.assertEqual(result, "leo")
        marker.assert_called_once()
        self.assertTrue(mock_urlopen.called)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT itype, location FROM incidents").fetchone()
        pos = conn.execute("SELECT icao24, is_leo, label FROM aircraft_positions").fetchone()
        conn.close()
        self.assertEqual(row, ("AIR ASSET ACTIVE", "Austin airspace"))
        self.assertEqual(pos, ("a820f8", 1, "APD Air1 (N6227)"))

    def test_check_orbit_detects_sustained_tight_turning_track(self):
        now = 10_000.0
        conn = sqlite3.connect(self.db_path)
        points = [
            (now - 360, 30.2500, -97.7500, 0),
            (now - 315, 30.2540, -97.7475, 45),
            (now - 270, 30.2550, -97.7425, 90),
            (now - 225, 30.2525, -97.7385, 135),
            (now - 180, 30.2485, -97.7380, 180),
            (now - 135, 30.2455, -97.7415, 225),
            (now - 90, 30.2450, -97.7465, 270),
            (now - 45, 30.2475, -97.7505, 315),
            (now, 30.2505, -97.7510, 20),
        ]
        for point in points:
            self._insert_adsb_point(conn, *point)
        conn.commit()
        conn.close()

        self.assertTrue(check_orbit(self.db_path, "a820f8", now))

    def test_check_orbit_rejects_straight_pass(self):
        now = 10_000.0
        conn = sqlite3.connect(self.db_path)
        for idx in range(9):
            self._insert_adsb_point(
                conn,
                now - 360 + idx * 45,
                30.2200 + idx * 0.01,
                -97.8000 + idx * 0.01,
                45,
                speed=95,
            )
        conn.commit()
        conn.close()

        self.assertFalse(check_orbit(self.db_path, "a820f8", now))

    def test_check_orbit_rejects_short_hover_sample(self):
        now = 10_000.0
        conn = sqlite3.connect(self.db_path)
        for idx, heading in enumerate([0, 45, 90, 135, 180, 225, 270, 315]):
            self._insert_adsb_point(
                conn,
                now - 140 + idx * 20,
                30.2500 + idx * 0.0001,
                -97.7500 - idx * 0.0001,
                heading,
                speed=45,
            )
        conn.commit()
        conn.close()

        self.assertFalse(check_orbit(self.db_path, "a820f8", now))

    def test_check_orbit_rejects_airport_pattern(self):
        now = 10_000.0
        conn = sqlite3.connect(self.db_path)
        points = [
            (now - 360, 30.1910, -97.6730, 0),
            (now - 315, 30.1960, -97.6725, 45),
            (now - 270, 30.1985, -97.6675, 90),
            (now - 225, 30.1965, -97.6635, 135),
            (now - 180, 30.1920, -97.6630, 180),
            (now - 135, 30.1890, -97.6665, 225),
            (now - 90, 30.1885, -97.6710, 270),
            (now - 45, 30.1905, -97.6740, 315),
            (now, 30.1930, -97.6745, 20),
        ]
        for point in points:
            self._insert_adsb_point(conn, *point)
        conn.commit()
        conn.close()

        self.assertFalse(check_orbit(self.db_path, "a820f8", now))

    @mock.patch.object(adsb.urllib.request, "urlopen")
    def test_detect_orbits_creates_orbit_incident_and_notifications(self, mock_urlopen):
        poller = ADSBAirAssetPoller()
        marker = mock.Mock()
        send_alert = mock.Mock()
        now = 10_000.0
        conn = sqlite3.connect(self.db_path)
        points = [
            (now - 360, 30.2500, -97.7500, 0),
            (now - 315, 30.2540, -97.7475, 45),
            (now - 270, 30.2550, -97.7425, 90),
            (now - 225, 30.2525, -97.7385, 135),
            (now - 180, 30.2485, -97.7380, 180),
            (now - 135, 30.2455, -97.7415, 225),
            (now - 90, 30.2450, -97.7465, 270),
            (now - 45, 30.2475, -97.7505, 315),
            (now, 30.2505, -97.7510, 20),
        ]
        for point in points:
            self._insert_adsb_point(conn, *point)
        conn.commit()
        conn.close()

        with mock.patch.object(adsb.threading.Thread, "start", lambda self: self._target(*self._args)):
            poller.detect_orbits(
                self.db_path,
                now,
                "http://talk.test",
                "user",
                "pass",
                {"apd": "room_apd", "incidents": "room_incidents"},
                marker,
                send_alert,
            )

        self.assertEqual(mock_urlopen.call_count, 2)
        marker.assert_called_once()
        send_alert.assert_called_once()
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT itype FROM incidents").fetchone()
        conn.close()
        self.assertEqual(row, ("AIR ASSET ORBIT",))


if __name__ == "__main__":
    unittest.main()
