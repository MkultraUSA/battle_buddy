"""
Unit tests for adsb_selfeed.py: the 429 cooldown state machine.

The 2026-11-30 prod incident: the once-a-minute selfeed cron kept hitting
api.adsb.lol after the host IP was rate-limited (26k consecutive 429s in the
log), which is what kept the quota exhausted. The cooldown turns the fixed
cron into exponential backoff.
"""

from __future__ import annotations

import importlib.util as _ilu
import json
import sys
import tempfile
import time
import unittest
import unittest.mock as mock
from pathlib import Path

_HERE = Path(__file__).parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _load_from_file(dotted_name: str, rel_path: str):
    spec = _ilu.spec_from_file_location(dotted_name, str(_ROOT / rel_path))
    mod = _ilu.module_from_spec(spec)
    sys.modules[dotted_name] = mod
    spec.loader.exec_module(mod)
    return mod


selfeed = _load_from_file("adsb_selfeed", "adsb_selfeed.py")


class ADSBSelfeedCooldownTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.state_path = tmp.name
        self.env = {
            "BB_ADSB_COOLDOWN_FILE": self.state_path,
            "BB_ADSB_INGEST_TOKEN": "test-token",
        }

    def tearDown(self):
        Path(self.state_path).unlink(missing_ok=True)

    def _write_state(self, deadline: float, penalty: float):
        with open(self.state_path, "w") as fh:
            json.dump({"deadline": deadline, "penalty": penalty}, fh)

    def _read_state(self) -> dict:
        with open(self.state_path) as fh:
            return json.load(fh)

    @mock.patch.object(selfeed.urllib.request, "urlopen")
    def test_active_cooldown_skips_run_without_fetching(self, mock_urlopen):
        self._write_state(time.time() + 600, 600.0)
        with mock.patch.dict(selfeed.os.environ, self.env):
            selfeed.main()

        mock_urlopen.assert_not_called()

    @mock.patch.object(selfeed.urllib.request, "urlopen")
    def test_first_429_starts_cooldown_at_initial_penalty(self, mock_urlopen):
        mock_urlopen.side_effect = selfeed.urllib.error.HTTPError(
            "url", 429, "Too Many Requests", None, None
        )
        with mock.patch.dict(selfeed.os.environ, self.env):
            with self.assertRaises(SystemExit):
                selfeed.main()

        state = self._read_state()
        self.assertGreaterEqual(state["penalty"], selfeed.COOLDOWN_START_S)
        self.assertGreater(state["deadline"], time.time())

    @mock.patch.object(selfeed.urllib.request, "urlopen")
    def test_consecutive_429s_double_penalty(self, mock_urlopen):
        self._write_state(time.time() - 1, 600.0)
        mock_urlopen.side_effect = selfeed.urllib.error.HTTPError(
            "url", 429, "Too Many Requests", None, None
        )
        with mock.patch.dict(selfeed.os.environ, self.env):
            with self.assertRaises(SystemExit):
                selfeed.main()

        state = self._read_state()
        self.assertEqual(state["penalty"], 1200.0)

    @mock.patch.object(selfeed.urllib.request, "urlopen")
    def test_penalty_capped_at_maximum(self, mock_urlopen):
        self._write_state(time.time() - 1, selfeed.COOLDOWN_MAX_S)
        mock_urlopen.side_effect = selfeed.urllib.error.HTTPError(
            "url", 429, "Too Many Requests", None, None
        )
        with mock.patch.dict(selfeed.os.environ, self.env):
            with self.assertRaises(SystemExit):
                selfeed.main()

        state = self._read_state()
        self.assertEqual(state["penalty"], selfeed.COOLDOWN_MAX_S)

    @mock.patch.object(selfeed.urllib.request, "urlopen")
    def test_success_clears_cooldown_state(self, mock_urlopen):
        self._write_state(time.time() - 1, 900.0)
        fetch_resp = mock.MagicMock()
        fetch_resp.__enter__ = mock.Mock(return_value=mock.MagicMock(
            read=lambda: b'{"now": 5, "ac": []}'
        ))
        fetch_resp.__exit__ = mock.Mock(return_value=False)
        post_resp = mock.MagicMock()
        post_resp.__enter__ = mock.Mock(return_value=mock.MagicMock(
            read=lambda: b'{"ok": true}'
        ))
        post_resp.__exit__ = mock.Mock(return_value=False)
        mock_urlopen.side_effect = [fetch_resp, post_resp]

        with mock.patch.dict(selfeed.os.environ, self.env):
            selfeed.main()

        self.assertFalse(Path(self.state_path).exists())


if __name__ == "__main__":
    unittest.main()
