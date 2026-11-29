"""
tests/test_apd_poller.py
~~~~~~~~~~~~~~~~~~~~~~~~
Unit test suite for modules/pollers/impl/apd_news.py.

Coverage:
  - Module-level constants and data structures
  - APDNewsPoller initialisation and BasePoller compliance
  - _apd_parse_rss()            — RSS parsing, dedup, malformed XML
  - _article_itype_from_title() — headline → itype classification
  - _resolve_article_url()      — URL resolution tiers (mocked network)
  - _pi_fetch()                 — Pi5 fetch agent wrapper (mocked network)
  - _apd_fetch_article()        — article fetch + address extraction (mocked)
  - _match_article_to_incident()— DB scoring logic (in-memory SQLite)
  - _store_article_link()       — DB write helpers (in-memory SQLite)
  - _prior_article_work()       — idempotency lookup for a retried article
  - the apd_article_identity ledger — claim/commit/lookup, its migration
    safety, and idempotency across a retry whose resolver returns a different
    URL (no duplicate incident, link, alert, Talk post or seed entry)
  - _post_to_talk()             — Talk posting (mocked urllib)
  - APDNewsPoller._poll_apd_press_releases() — full press-release sub-poll
  - APDNewsPoller._poll_traffic_news()       — traffic fatality sub-poll
  - APDNewsPoller._process_apd_article()      — idempotency across a
    post-insert failure (no duplicate incident, article link or DM alert)
  - Package __init__ re-exports

All network calls are monkey-patched / mocked — no real HTTP happens.
All DB operations use a fresh in-memory (or tmp-file) SQLite database.
"""

from __future__ import annotations

import builtins
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import unittest.mock as mock
from email.utils import formatdate
from pathlib import Path

# Ensure the project root is on sys.path so imports work in isolation
_HERE = Path(__file__).parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ---------------------------------------------------------------------------
# Lazy stub helpers — let us import apd_news without the full app env
# ---------------------------------------------------------------------------

def _stub_leaf(name: str, **attrs):
    """Register a lightweight stub for *name* in sys.modules without touching
    any parent packages.  The parent packages (modules, modules.config, …)
    must already be importable from disk OR must have been registered by a
    prior call; this helper only sets the leaf entry.

    Use this for modules that apd_news.py imports lazily inside methods so
    that we don't need the full application environment at test-collection
    time.
    """
    if name == "modules.config" and "resolve_homicide_seed_path" not in attrs:
        # apd_news._homicide_seed_path() defers to modules.config, so every
        # config stub in this suite carries the *real* resolver: the delegation
        # is then exercised against the shared precedence instead of a fake,
        # and a stub that omitted it would turn any seed write into an
        # ImportError rather than a seed result.
        attrs["resolve_homicide_seed_path"] = _real_homicide_seed_resolver()
    mod = type(sys)(name)
    mod.__name__    = name
    mod.__package__ = name.rsplit(".", 1)[0] if "." in name else name
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    _attach_to_parent(name, mod)
    return mod


_REAL_CONFIG_MODULE = None
_CONFIG_MODULE_INSTALL: dict = {}


def _real_config_module():
    """Load the real ``modules.config`` from disk, once.

    Loaded under a private module name so installing the ``modules.config``
    stub below can never displace it.
    """
    global _REAL_CONFIG_MODULE
    if _REAL_CONFIG_MODULE is None:
        import importlib.util as _ilu

        spec = _ilu.spec_from_file_location(
            "bb_apd_real_config", str(_ROOT / "modules" / "config.py")
        )
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _REAL_CONFIG_MODULE = mod
    return _REAL_CONFIG_MODULE


def _real_homicide_seed_resolver():
    """The real ``modules.config.resolve_homicide_seed_path``."""
    return _real_config_module().resolve_homicide_seed_path


def setUpModule():
    """Point ``modules.config`` at the real module for this file's tests.

    Other suites register minimal ``modules.config`` stubs at import time and
    never remove them (tests/test_apd_cad_poller.py), so which stub is in
    sys.modules when this file's tests run depends on collection order. The
    poller defers its seed lookup to
    ``modules.config.resolve_homicide_seed_path``, so this module installs the
    real one for the duration of its own run; individual test classes may still
    pin their own stub (those stubs carry the resolver too, see _stub_leaf).
    """
    pkg = sys.modules.get("modules")
    _CONFIG_MODULE_INSTALL.update(
        previous=sys.modules.get("modules.config"),
        pkg=pkg,
        pkg_attr=getattr(pkg, "config", None) if pkg is not None else None,
    )
    real = _real_config_module()
    sys.modules["modules.config"] = real
    if pkg is not None:
        pkg.config = real


def tearDownModule():
    prev = _CONFIG_MODULE_INSTALL.pop("previous", None)
    pkg = _CONFIG_MODULE_INSTALL.pop("pkg", None)
    pkg_attr = _CONFIG_MODULE_INSTALL.pop("pkg_attr", None)
    if prev is not None:
        sys.modules["modules.config"] = prev
    else:
        sys.modules.pop("modules.config", None)
    if pkg is not None:
        if pkg_attr is not None:
            pkg.config = pkg_attr
        elif hasattr(pkg, "config"):
            delattr(pkg, "config")


def _attach_to_parent(dotted_name: str, mod):
    """Expose a directly loaded/stubbed module on its parent package.

    importlib normally does this wiring for standard imports. These tests load
    a few modules from file to avoid the heavy pollers package import chain, so
    we need to add the same parent attribute for mock.patch dotted lookups.
    """
    if "." not in dotted_name:
        return
    parent_name, attr = dotted_name.rsplit(".", 1)
    parent = sys.modules.get(parent_name)
    if parent is None:
        try:
            parent = __import__(parent_name, fromlist=[attr])
        except ImportError:
            return
    setattr(parent, attr, mod)


# Pre-register stubs for modules that apd_news.py imports *lazily* inside
# run() / _poll_apd_press_releases() / _poll_traffic_news().
#
# apd_news.py itself only does ``from modules.pollers.base import BasePoller``
# at import time — all other imports are deferred inside methods.
#
# Strategy:
#   1. Register stub leaves for modules.config, modules.geocoding,
#      modules.incident_engine, and modules.pollers (send_dm_alert).
#      These are plain modules with no sub-packages so we can register them
#      as leaf stubs without disturbing the package hierarchy.
#   2. Import apd_news through the real package path so that
#      modules.pollers.base is loaded from disk.
#
# IMPORTANT: we do NOT pre-register any parent package ("modules",
# "modules.pollers", etc.) because those are real on-disk packages that the
# import machinery must traverse to reach impl/apd_news.py.

# ------------------------------------------------------------------
# Build the stub for modules.config (leaf module, not a sub-package)
# ------------------------------------------------------------------
_stub_leaf(
    "modules.config",
    DB_PATH="/tmp/_test_apd_news_unused.db",
    TALK_BASE="http://talk.test",
    TALK_USER="user",
    TALK_PASS="pass",
    TALK_ROOMS={"apd": "room_apd", "incidents": "room_inc"},
    GOOGLE_CSE_API_KEY="",
    GOOGLE_CSE_ID="",
    PI_FETCH_URL="",
    PI_FETCH_TOKEN="",
    _state={},
)
_stub_leaf(
    "modules.geocoding",
    _geocode_address=lambda addr: None,
)
_stub_leaf(
    "modules.incident_engine",
    _atak_post_marker=lambda *a, **kw: None,
)

# modules.pollers.__init__ does "from modules.pollers_legacy import *" which
# triggers a heavy chain of imports.  We stub the whole package as a leaf so
# the lazy "from modules.pollers import send_dm_alert" resolves cleanly.
# The real BasePoller lives in modules.pollers.base which we import directly.
_stub_leaf(
    "modules.pollers",
    send_dm_alert=lambda *a, **kw: None,
    _pi_command_queue=[],
)

# Now load modules.pollers.base and apd_news directly from disk, bypassing
# the heavy modules.pollers.__init__ (which pulls in pollers_legacy → full app).
import importlib.util as _ilu  # noqa: E402


def _load_from_file(dotted_name: str, rel_path: str):
    spec = _ilu.spec_from_file_location(dotted_name, str(_ROOT / rel_path))
    mod  = _ilu.module_from_spec(spec)
    sys.modules[dotted_name] = mod
    spec.loader.exec_module(mod)
    _attach_to_parent(dotted_name, mod)
    return mod

# Load BasePoller first (apd_news imports it at module level)
_load_from_file("modules.pollers.base", "modules/pollers/base.py")

# Stub impl __init__ so the impl package exists for attribute lookups
_stub_leaf("modules.pollers.impl")

# Load the module under test
apd_news = _load_from_file(
    "modules.pollers.impl.apd_news",
    "modules/pollers/impl/apd_news.py",
)

from modules.pollers.base import BasePoller  # noqa: E402
from modules.pollers.impl.apd_news import (  # noqa: E402
    _APD_HEADLINE_KW,
    _APD_NEWS_LOCK,
    _APD_SOURCE_RSS,
    _ARTICLE_MAX_AGE_SECS,
    _ARTICLE_STOP_WORDS,
    _IDENTITY_COLUMNS,
    _NEWS_ITYPE_COMPAT,
    APD_NEWS_INTERVAL,
    APD_NEWS_URL,
    TRAFFIC_NEWS_URL,
    APDNewsArticleError,
    APDNewsFetchError,
    APDNewsPoller,
    HomicideSeedError,
    _apd_fetch_article,
    _apd_parse_rss,
    _append_homicide_json,
    _article_itype_from_title,
    _claim_article_identity,
    _commit_article_identity,
    _homicide_seed_path,
    _identity_is_recorded,
    _lookup_article_identity,
    _match_article_to_incident,
    _pi_fetch,
    _post_to_talk,
    _prior_article_work,
    _resolve_article_url,
    _resume_recorded_seed_append,
    _store_article_link,
)

# ---------------------------------------------------------------------------
# Shared DB helpers
# ---------------------------------------------------------------------------

def _make_db(path: str) -> sqlite3.Connection:
    """Create the minimal schema tables required by apd_news."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS incidents (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_start    REAL,
            ts_updated  REAL,
            itype       TEXT,
            description TEXT,
            agencies    TEXT,
            tgids       TEXT,
            location    TEXT,
            lat         REAL,
            lon         REAL,
            article_url TEXT,
            status      TEXT
        );
        CREATE TABLE IF NOT EXISTS incident_articles (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER,
            ts          REAL,
            headline    TEXT,
            url         TEXT,
            source      TEXT,
            snippet     TEXT,
            match_score REAL
        );
        CREATE TABLE IF NOT EXISTS apd_seen (
            url TEXT PRIMARY KEY,
            ts  REAL
        );
    """)
    conn.commit()
    return conn


def _tmp_db() -> str:
    """Return a path to a fresh temp DB file (caller responsible for cleanup)."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    _make_db(path).close()
    return path


# ---------------------------------------------------------------------------
# RSS fixture helpers
# ---------------------------------------------------------------------------

def _make_rss(items: list[dict]) -> str:
    """Build a minimal Google News RSS XML string from a list of item dicts."""
    def _item(d: dict) -> str:
        pub = d.get("pubDate", formatdate(usegmt=True))
        src = d.get("source", "kxan.com")
        return textwrap.dedent(f"""
            <item>
              <title>{d['title']}</title>
              <link>{d['link']}</link>
              <pubDate>{pub}</pubDate>
              <source url="https://{src}">{src}</source>
            </item>
        """)
    body = "\n".join(_item(i) for i in items)
    return f"<?xml version=\"1.0\"?><rss version=\"2.0\"><channel>{body}</channel></rss>"


# ===========================================================================
# 1. Module-level constants
# ===========================================================================

class TestConstants(unittest.TestCase):
    def test_apd_news_url_contains_google_news(self):
        self.assertIn("news.google.com", APD_NEWS_URL)

    def test_apd_news_url_contains_press_release_keyword(self):
        self.assertIn("press+release", APD_NEWS_URL)

    def test_traffic_news_url_contains_google_news(self):
        self.assertIn("news.google.com", TRAFFIC_NEWS_URL)

    def test_traffic_news_url_contains_fatal(self):
        self.assertIn("fatal", TRAFFIC_NEWS_URL.lower())

    def test_apd_news_interval_is_300(self):
        self.assertEqual(APD_NEWS_INTERVAL, 300.0)

    def test_article_max_age_is_72_hours(self):
        self.assertAlmostEqual(_ARTICLE_MAX_AGE_SECS, 72 * 3600, delta=1)

    def test_news_itype_compat_shooting_includes_shooting(self):
        self.assertIn("SHOOTING", _NEWS_ITYPE_COMPAT["SHOOTING"])

    def test_news_itype_compat_homicide_is_broad(self):
        # HOMICIDE should match SHOOTING, STABBING, OFFICER DOWN, WEAPONS
        self.assertTrue(len(_NEWS_ITYPE_COMPAT["HOMICIDE"]) >= 3)

    def test_apd_source_rss_has_kxan(self):
        self.assertIn("kxan.com", _APD_SOURCE_RSS)

    def test_apd_headline_kw_has_homicide(self):
        self.assertIn("homicide", _APD_HEADLINE_KW)

    def test_article_stop_words_is_frozenset(self):
        self.assertIsInstance(_ARTICLE_STOP_WORDS, frozenset)

    def test_lock_is_threading_lock(self):
        # threading.Lock() returns _thread.lock, not RLock
        self.assertTrue(hasattr(_APD_NEWS_LOCK, "acquire"))


# ===========================================================================
# 2. APDNewsPoller initialisation & BasePoller compliance
# ===========================================================================

class TestAPDNewsPolllerInit(unittest.TestCase):
    def setUp(self):
        self.poller = APDNewsPoller()

    def test_startup_log_reports_seed(self):
        tmpdir = _install_seed_sandbox(self)
        seed_path = os.path.join(tmpdir, _SEED_BASENAME)
        with open(seed_path, "w") as f:
            json.dump([{"n": 1}, {"n": 2}, {"n": 3}], f)
        with self.assertLogs("APDNewsPoller", level="INFO") as logs:
            APDNewsPoller()
        joined = "\n".join(logs.output)
        self.assertIn("[apd-news] started:", joined)
        self.assertIn(f"seed={seed_path}", joined)
        self.assertIn("entries=3", joined)

    def test_startup_bad_seed_logs_warning_and_does_not_raise(self):
        tmpdir = _install_seed_sandbox(self)
        with open(os.path.join(tmpdir, _SEED_BASENAME), "w") as f:
            f.write("{not json at all")
        with self.assertLogs("APDNewsPoller", level="WARNING") as logs:
            poller = APDNewsPoller()  # must not raise
        self.assertIn("seed not loaded", "\n".join(logs.output))
        self.assertIsInstance(poller, BasePoller)

    def test_is_base_poller_subclass(self):
        self.assertIsInstance(self.poller, BasePoller)

    def test_default_interval(self):
        self.assertEqual(self.poller.interval, int(APD_NEWS_INTERVAL))

    def test_has_stop_event(self):
        self.assertIsInstance(self.poller.stop_event, threading.Event)

    def test_has_thread(self):
        self.assertIsInstance(self.poller.thread, threading.Thread)

    def test_thread_not_started_on_init(self):
        self.assertFalse(self.poller.thread.is_alive())

    def test_lock_is_threading_lock(self):
        self.assertTrue(hasattr(self.poller._lock, "acquire"))

    def test_has_run_method(self):
        self.assertTrue(callable(getattr(self.poller, "run", None)))

    def test_has_poll_apd_method(self):
        self.assertTrue(callable(getattr(self.poller, "_poll_apd_press_releases", None)))

    def test_has_poll_traffic_method(self):
        self.assertTrue(callable(getattr(self.poller, "_poll_traffic_news", None)))

    def test_name_attribute(self):
        self.assertEqual(APDNewsPoller.NAME, "apd_news")


# ===========================================================================
# 3. _apd_parse_rss()
# ===========================================================================

_PUB_DATE = formatdate(time.time() - 3600, usegmt=True)  # 1 hour ago

_SIMPLE_RSS = _make_rss([
    {"title": "APD Press Release: Homicide Investigation", "link": "https://kxan.com/homicide1", "pubDate": _PUB_DATE},
    {"title": "APD Shooting update on South Congress", "link": "https://kvue.com/shooting1", "pubDate": _PUB_DATE},
])


class TestParseRSS(unittest.TestCase):
    def test_returns_two_items(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        self.assertEqual(len(items), 2)

    def test_first_item_title(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        self.assertIn("Homicide", items[0]["title"])

    def test_first_item_link(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        self.assertTrue(items[0]["link"].startswith("https://"))

    def test_pub_ts_is_float(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        self.assertIsInstance(items[0]["pub_ts"], float)

    def test_pub_ts_approximate_time(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        # pub_ts should be within the last hour
        self.assertAlmostEqual(items[0]["pub_ts"], time.time() - 3600, delta=60)

    def test_deduplicates_identical_links(self):
        dup_rss = _make_rss([
            {"title": "Story A", "link": "https://kxan.com/dup", "pubDate": _PUB_DATE},
            {"title": "Story B", "link": "https://kxan.com/dup", "pubDate": _PUB_DATE},
        ])
        items = _apd_parse_rss(dup_rss)
        self.assertEqual(len(items), 1)

    def test_returns_empty_on_malformed_xml(self):
        items = _apd_parse_rss("<<not valid XML>>")
        self.assertEqual(items, [])

    def test_returns_empty_on_missing_channel(self):
        items = _apd_parse_rss("<rss version='2.0'></rss>")
        self.assertEqual(items, [])

    def test_source_url_extracted(self):
        items = _apd_parse_rss(_SIMPLE_RSS)
        self.assertIn("kxan.com", items[0].get("source_url", ""))

    def test_missing_pubdate_gives_none_pub_ts(self):
        no_date_rss = (
            "<?xml version=\"1.0\"?>"
            "<rss version=\"2.0\"><channel>"
            "<item>"
            "<title>Some Story</title>"
            "<link>https://kxan.com/nodatestory</link>"
            "</item>"
            "</channel></rss>"
        )
        items = _apd_parse_rss(no_date_rss)
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0]["pub_ts"])


# ===========================================================================
# 4. _article_itype_from_title()
# ===========================================================================

class TestClassifyItype(unittest.TestCase):
    def _c(self, title: str) -> str:
        return _article_itype_from_title(title)

    def test_homicide(self):
        self.assertEqual(self._c("APD Homicide investigation on Rundberg Ln"), "HOMICIDE")

    def test_murder(self):
        self.assertEqual(self._c("Man charged with murder in downtown Austin"), "HOMICIDE")

    def test_fatal_crash(self):
        self.assertEqual(self._c("Fatal crash on IH-35 leaves one dead"), "FATAL CRASH")

    def test_fatal_pedestrian(self):
        # "killed" alone without "fatal" in title resolves to CRASH/COLLISION
        # per the implementation: fatal+crash/accident/hit/pedestrian → FATAL CRASH
        self.assertEqual(self._c("APD: pedestrian killed in hit-and-run"), "CRASH/COLLISION")

    def test_fatal_pedestrian_with_fatal_keyword(self):
        self.assertEqual(self._c("APD: fatal hit-and-run kills pedestrian"), "FATAL CRASH")

    def test_shooting(self):
        self.assertEqual(self._c("APD: shooting reported on Slaughter Lane"), "SHOOTING")

    def test_shot(self):
        self.assertEqual(self._c("Man shot at East Austin apartment complex"), "SHOOTING")

    def test_stabbing(self):
        self.assertEqual(self._c("APD Press Release: stabbing at 6th St bar"), "STABBING")

    def test_weapons(self):
        self.assertEqual(self._c("Aggravated assault reported near Barton Springs"), "WEAPONS")

    def test_robbery(self):
        self.assertEqual(self._c("Robbery at North Austin gas station"), "WEAPONS")

    def test_crash_collision(self):
        self.assertEqual(self._c("Major collision blocks Lamar Blvd traffic"), "CRASH/COLLISION")

    def test_pedestrian_no_fatal(self):
        self.assertEqual(self._c("Pedestrian struck near UT campus"), "CRASH/COLLISION")

    def test_default_fallback(self):
        # Unknown headline → SHOOTING (default)
        self.assertEqual(self._c("APD issues press release"), "SHOOTING")

    def test_dead_word_alone_not_homicide(self):
        # "dead" widens the headline gate only, never the HOMICIDE classifier.
        self.assertNotEqual(self._c("Man dead after downtown wreck"), "HOMICIDE")

    def test_killed_word_alone_not_homicide(self):
        self.assertNotEqual(self._c("Woman killed in north Austin crash"), "HOMICIDE")


# ===========================================================================
# 5. _resolve_article_url()
# ===========================================================================

class TestResolveArticleUrl(unittest.TestCase):
    """Test URL resolution with mocked HTTP responses."""

    def _call(self, source_url="", title="APD: Shooting on Congress Ave", gnews_link="https://news.google.com/rss/articles/CBMi123",
              cse_key="", cse_id=""):
        return _resolve_article_url(source_url, title, gnews_link, cse_key, cse_id)

    def test_fallback_strips_rss_articles_prefix(self):
        url = self._call(gnews_link="https://news.google.com/rss/articles/CBMi123")
        self.assertIn("/articles/", url)
        self.assertNotIn("/rss/articles/", url)

    def test_no_source_url_falls_back_to_gnews_link(self):
        url = self._call(source_url="", title="Short")
        # Should be a google news URL (fallback)
        self.assertIn("news.google.com", url)

    @mock.patch("urllib.request.urlopen")
    def test_source_rss_tier_resolves_when_title_matches(self, mock_urlopen):
        """When source RSS contains a matching headline, return its link."""
        kxan_rss = _make_rss([
            {"title": "APD: Shooting on Congress Ave - KXAN", "link": "https://kxan.com/real-story-1", "pubDate": _PUB_DATE},
        ])
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = kxan_rss.encode()
        mock_urlopen.return_value.__enter__ = lambda s: mock_resp
        mock_urlopen.return_value.__exit__ = mock.MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        url = _resolve_article_url(
            "https://kxan.com/feed/",
            "APD: Shooting on Congress Ave - KXAN",
            "https://news.google.com/rss/articles/CBMi_kxan",
            "", "",
        )
        self.assertEqual(url, "https://kxan.com/real-story-1")

    @mock.patch("urllib.request.urlopen")
    def test_cse_tier_used_when_source_rss_fails(self, mock_urlopen):
        """When source RSS lookup raises, fall through to CSE tier."""
        mock_urlopen.side_effect = Exception("network error")
        # With no CSE key, should fall back to gnews link transformation
        url = _resolve_article_url(
            "https://kxan.com/feed/",
            "APD: Shooting on Congress Ave",
            "https://news.google.com/rss/articles/CBMi_x",
            "", "",
        )
        self.assertIn("news.google.com", url)

    @mock.patch("urllib.request.urlopen")
    def test_cse_returns_link_when_configured(self, mock_urlopen):
        """CSE tier returns the first item link when API key+ID are set."""
        cse_response = json.dumps({"items": [{"link": "https://kvue.com/cse-article"}]}).encode()
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = cse_response
        mock_urlopen.return_value = mock_resp

        url = _resolve_article_url(
            "https://unknown.example.com/",  # not in _APD_SOURCE_RSS → skip tier 1
            "Some Unique Headline About A Shooting Event - KVUE",
            "https://news.google.com/rss/articles/CBMi_cse",
            "my_api_key",
            "my_cse_id",
        )
        self.assertEqual(url, "https://kvue.com/cse-article")

    def test_oc_param_stripped_from_fallback(self):
        url = self._call(gnews_link="https://news.google.com/rss/articles/CBMi123?oc=5")
        self.assertNotIn("oc=", url)


# ===========================================================================
# 6. _pi_fetch()
# ===========================================================================

class TestPiFetch(unittest.TestCase):
    def test_returns_empty_dict_when_no_url_configured(self):
        result = _pi_fetch("https://kxan.com/story", "", "", "")
        self.assertEqual(result, {})

    def test_returns_empty_dict_when_no_token_configured(self):
        result = _pi_fetch("https://kxan.com/story", "http://pi5.local:9090", "", "")
        self.assertEqual(result, {})

    @mock.patch("urllib.request.urlopen")
    def test_returns_empty_on_non_200_status(self, mock_urlopen):
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = json.dumps({"status": 403, "text": ""}).encode()
        mock_urlopen.return_value = mock_resp
        result = _pi_fetch("https://kxan.com/story", "http://pi5.local:9090", "tok", "")
        self.assertEqual(result, {})

    @mock.patch("urllib.request.urlopen")
    def test_extracts_address_from_article_text(self, mock_urlopen):
        body_text = (
            "The incident occurred at 1234 South Congress Ave near a grocery store. "
            "APD responded to the scene."
        )
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = json.dumps({"status": 200, "text": body_text, "final_url": "https://kxan.com/s"}).encode()
        mock_urlopen.return_value = mock_resp
        result = _pi_fetch("https://kxan.com/story", "http://pi5.local:9090", "tok", "")
        self.assertIn("address", result)
        self.assertIn("Congress", result["address"])

    @mock.patch("urllib.request.urlopen")
    def test_returns_empty_on_network_error(self, mock_urlopen):
        mock_urlopen.side_effect = Exception("connection refused")
        result = _pi_fetch("https://kxan.com/story", "http://pi5.local:9090", "tok", "")
        self.assertEqual(result, {})


# ===========================================================================
# 7. _apd_fetch_article()
# ===========================================================================

class TestFetchArticle(unittest.TestCase):
    @mock.patch("modules.pollers.impl.apd_news._pi_fetch")
    def test_pi_fetch_result_used_when_available(self, mock_pi):
        mock_pi.return_value = {"url": "https://kxan.com/real", "address": "100 Main St", "summary": "Details..."}
        result = _apd_fetch_article("https://kxan.com/story", "http://pi5:9090", "token")
        self.assertEqual(result["address"], "100 Main St")
        mock_pi.assert_called_once()

    @mock.patch("modules.pollers.impl.apd_news._pi_fetch")
    @mock.patch("urllib.request.urlopen")
    def test_falls_back_to_direct_fetch(self, mock_urlopen, mock_pi):
        mock_pi.return_value = {}  # Pi unavailable
        html = b"<html><body>Case Number: 2026-12345 Suspect arrested near 500 Riverside Dr. Contact Crime Stoppers.</body></html>"
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = html
        mock_resp.url = "https://kxan.com/story"
        mock_urlopen.return_value = mock_resp
        result = _apd_fetch_article("https://kxan.com/story", "", "")
        self.assertIn("summary", result)

    @mock.patch("modules.pollers.impl.apd_news._pi_fetch")
    @mock.patch("urllib.request.urlopen")
    def test_returns_empty_on_fetch_failure(self, mock_urlopen, mock_pi):
        mock_pi.return_value = {}
        mock_urlopen.side_effect = Exception("timeout")
        result = _apd_fetch_article("https://kxan.com/story", "", "")
        self.assertEqual(result, {})

    @mock.patch("modules.pollers.impl.apd_news._pi_fetch")
    @mock.patch("urllib.request.urlopen")
    def test_extracts_address_from_direct_html(self, mock_urlopen, mock_pi):
        mock_pi.return_value = {}
        html = b"<html><body>Police responded to 1500 block of Airport Blvd. The victim was transported.</body></html>"
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = html
        mock_resp.url = "https://kvue.com/story"
        mock_urlopen.return_value = mock_resp
        result = _apd_fetch_article("https://kvue.com/story", "", "")
        self.assertIn("address", result)
        self.assertIn("Airport", result.get("address", ""))


# ===========================================================================
# 8. _match_article_to_incident()
# ===========================================================================

class TestMatchArticleToIncident(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        self._conn = sqlite3.connect(self.db_path)

    def tearDown(self):
        self._conn.close()
        os.unlink(self.db_path)

    def _insert_incident(self, itype: str, description: str, location: str, ts_start: float) -> int:
        cur = self._conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (ts_start, ts_start, itype, description, '["APD"]', "[]", location),
        )
        self._conn.commit()
        return cur.lastrowid

    def test_returns_none_when_no_incidents(self):
        inc_id, score = _match_article_to_incident("Homicide at 6th St", "HOMICIDE", time.time(), self.db_path)
        self.assertIsNone(inc_id)
        self.assertEqual(score, 0)

    def test_returns_single_candidate_with_score_ge_1(self):
        ts = time.time() - 1800  # 30 min ago
        # HOMICIDE articles look for incidents with SHOOTING/STABBING/OFFICER DOWN/WEAPONS
        # per _NEWS_ITYPE_COMPAT; insert a SHOOTING incident so the query finds it
        self._insert_incident("SHOOTING", "Shooting victim found", "6th St", ts)
        inc_id, score = _match_article_to_incident(
            "APD Press Release: Homicide at 6th Street", "HOMICIDE", time.time(), self.db_path
        )
        self.assertIsNotNone(inc_id)
        self.assertGreaterEqual(score, 1.0)

    def test_location_token_boosts_score(self):
        ts = time.time() - 3600
        id1 = self._insert_incident("SHOOTING", "Shooting near Lamar", "Lamar Blvd", ts)  # noqa: F841
        id2 = self._insert_incident("SHOOTING", "Shooting near Congress", "Congress Ave", ts)
        inc_id, score = _match_article_to_incident(
            "Man shot on Congress Avenue near downtown", "SHOOTING", time.time(), self.db_path
        )
        self.assertEqual(inc_id, id2)
        self.assertGreaterEqual(score, 1.0)

    def test_skips_existing_press_release_incidents(self):
        ts = time.time() - 1000
        self._conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (ts, ts, "SHOOTING", "[APD Press Release] Prior release", '["APD"]', "[]", "Congress Ave"),
        )
        self._conn.commit()
        inc_id, score = _match_article_to_incident(
            "Shooting on Congress Ave", "SHOOTING", time.time(), self.db_path
        )
        self.assertIsNone(inc_id)

    def test_itype_mismatch_reduces_match_probability(self):
        ts = time.time() - 500
        self._insert_incident("STRUCTURE FIRE", "Fire on 6th Street", "6th Street", ts)
        # SHOOTING itype doesn't match STRUCTURE FIRE → no match expected
        inc_id, score = _match_article_to_incident(
            "Shooting at 6th Street", "SHOOTING", time.time(), self.db_path
        )
        self.assertIsNone(inc_id)

    def test_old_incident_outside_window_not_matched(self):
        old_ts = time.time() - 60 * 3600  # 60 hours ago, outside 48h window
        self._insert_incident("SHOOTING", "Old shooting", "Congress Ave", old_ts)
        inc_id, score = _match_article_to_incident(
            "Shooting on Congress Ave", "SHOOTING", time.time(), self.db_path
        )
        self.assertIsNone(inc_id)


# ===========================================================================
# 9. _store_article_link()
# ===========================================================================

class TestStoreArticleLink(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        self._conn = sqlite3.connect(self.db_path)
        cur = self._conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (time.time(), time.time(), "SHOOTING", "desc", '["APD"]', "[]", "Congress Ave"),
        )
        self._conn.commit()
        self.inc_id = cur.lastrowid

    def tearDown(self):
        self._conn.close()
        os.unlink(self.db_path)

    def test_inserts_row_in_incident_articles(self):
        _store_article_link(self.inc_id, time.time(), "Headline", "https://kxan.com/a", "apd_pr", "snippet", 1.5, self.db_path)
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT * FROM incident_articles").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)

    def test_sets_article_url_on_incident(self):
        url = "https://kxan.com/article-url"
        _store_article_link(self.inc_id, time.time(), "Headline", url, "apd_pr", "snippet", 2.0, self.db_path)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT article_url FROM incidents WHERE id=?", (self.inc_id,)).fetchone()
        conn.close()
        self.assertEqual(row[0], url)

    def test_does_not_overwrite_existing_article_url(self):
        existing = "https://kvue.com/first"
        self._conn.execute("UPDATE incidents SET article_url=? WHERE id=?", (existing, self.inc_id))
        self._conn.commit()
        _store_article_link(self.inc_id, time.time(), "New Headline", "https://kxan.com/second", "apd_pr", "", 1.0, self.db_path)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT article_url FROM incidents WHERE id=?", (self.inc_id,)).fetchone()
        conn.close()
        self.assertEqual(row[0], existing)

    def test_stores_row_with_none_incident_id(self):
        """Unmatched articles (incident_id=None) should still be stored."""
        _store_article_link(None, time.time(), "Headline", "https://kxan.com/unmatched", "apd_pr", "snip", 0.0, self.db_path)
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT * FROM incident_articles WHERE incident_id IS NULL").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)

    def test_snippet_truncated_to_300_chars(self):
        long_snip = "x" * 500
        _store_article_link(self.inc_id, time.time(), "H", "https://kxan.com/t", "apd_pr", long_snip, 1.0, self.db_path)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT snippet FROM incident_articles").fetchone()
        conn.close()
        self.assertLessEqual(len(row[0]), 300)


# ===========================================================================
# 10. _post_to_talk()
# ===========================================================================

class TestPostToTalk(unittest.TestCase):
    @mock.patch("urllib.request.urlopen")
    def test_posts_to_each_room(self, mock_urlopen):
        mock_urlopen.return_value = mock.MagicMock()
        _post_to_talk("Test message", ["roomA", "roomB"], "http://talk.test", "user", "pass")
        self.assertEqual(mock_urlopen.call_count, 2)

    @mock.patch("urllib.request.urlopen")
    def test_includes_message_in_payload(self, mock_urlopen):
        mock_urlopen.return_value = mock.MagicMock()
        _post_to_talk("Hello World", ["roomX"], "http://talk.test", "user", "pass")
        call_args = mock_urlopen.call_args
        req = call_args[0][0]
        payload = json.loads(req.data.decode())
        self.assertEqual(payload["message"], "Hello World")

    @mock.patch("urllib.request.urlopen")
    def test_uses_basic_auth(self, mock_urlopen):
        mock_urlopen.return_value = mock.MagicMock()
        _post_to_talk("msg", ["room1"], "http://talk.test", "myuser", "mypass")
        req = mock_urlopen.call_args[0][0]
        self.assertIn("Authorization", req.headers)
        self.assertTrue(req.headers["Authorization"].startswith("Basic "))

    @mock.patch("urllib.request.urlopen")
    def test_does_not_raise_on_network_error(self, mock_urlopen):
        mock_urlopen.side_effect = Exception("connection failed")
        # Should not propagate the exception
        try:
            _post_to_talk("msg", ["roomA"], "http://talk.test", "u", "p")
        except Exception as exc:
            self.fail(f"_post_to_talk raised unexpectedly: {exc}")

    @mock.patch("urllib.request.urlopen")
    def test_no_rooms_makes_no_requests(self, mock_urlopen):
        _post_to_talk("msg", [], "http://talk.test", "u", "p")
        mock_urlopen.assert_not_called()

    @mock.patch("urllib.request.urlopen")
    def test_missing_talk_base_makes_no_requests(self, mock_urlopen):
        _post_to_talk("msg", ["roomA"], "", "u", "p")
        mock_urlopen.assert_not_called()

    @mock.patch("urllib.request.urlopen")
    def test_empty_room_token_is_skipped(self, mock_urlopen):
        _post_to_talk("msg", ["", "roomA"], "http://talk.test", "u", "p")
        self.assertEqual(mock_urlopen.call_count, 1)


# ===========================================================================
# 11. APDNewsPoller._poll_apd_press_releases() — integration (mocked I/O)
# ===========================================================================

class TestPollAPDPressReleases(unittest.TestCase):
    """Integration tests for the APD press-release sub-poll.

    All network I/O (urlopen) is mocked; real SQLite operations use a
    temporary on-disk database.
    """

    def setUp(self):
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()

    def tearDown(self):
        os.unlink(self.db_path)

    def _run_poll(self, rss_xml: str, *, geocode_fn=None, atak_fn=None, send_dm=None):
        """Run _poll_apd_press_releases with mocked network and stubs."""
        if geocode_fn is None:
            geocode_fn = lambda addr: None  # noqa: E731
        if atak_fn is None:
            atak_fn = mock.MagicMock()
        if send_dm is None:
            send_dm = mock.MagicMock()

        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss_xml.encode()
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article", return_value={}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda su, t, link, k, cid: link), \
             mock.patch("modules.pollers.impl.apd_news._append_homicide_json"), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert", new=send_dm):
            self.poller._poll_apd_press_releases(
                db_path=self.db_path,
                talk_base="http://talk.test",
                talk_user="u",
                talk_pass="p",
                talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=geocode_fn,
                atak_post_fn=atak_fn,
            )

    def test_new_article_inserted_into_apd_seen(self):
        rss = _make_rss([{"title": "APD: Homicide on 6th St", "link": "https://kxan.com/hom1", "pubDate": _PUB_DATE}])
        self._run_poll(rss)
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT url FROM apd_seen").fetchall()
        conn.close()
        self.assertTrue(any("hom1" in r[0] for r in rows))

    def test_already_seen_article_not_reprocessed(self):
        link = "https://kxan.com/seen_before"
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO apd_seen (url, ts) VALUES (?, ?)", (link, time.time()))
        conn.commit()
        conn.close()
        rss = _make_rss([{"title": "APD: Shooting update", "link": link, "pubDate": _PUB_DATE}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        # DM alert should NOT have been sent (already seen)
        send_dm.assert_not_called()

    def test_headline_without_keyword_is_skipped(self):
        rss = _make_rss([{"title": "APD awards ceremony downtown", "link": "https://kxan.com/awards", "pubDate": _PUB_DATE}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        conn = sqlite3.connect(self.db_path)
        inc_rows = conn.execute("SELECT * FROM incidents").fetchall()
        conn.close()
        self.assertEqual(len(inc_rows), 0)
        send_dm.assert_not_called()

    # "dead"/"killed" headlines no longer pass the headline gate at all
    # (PR #214 review: the gate admitted crash and wreck stories).
    def test_headline_dead_word_is_skipped(self):
        rss = _make_rss([{"title": "APD: Man dead after downtown wreck", "link": "https://kxan.com/dead1", "pubDate": _PUB_DATE}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        conn = sqlite3.connect(self.db_path)
        inc_rows = conn.execute("SELECT * FROM incidents").fetchall()
        conn.close()
        self.assertEqual(len(inc_rows), 0)
        send_dm.assert_not_called()

    def test_headline_killed_word_is_skipped(self):
        rss = _make_rss([{"title": "APD: Woman killed in north Austin wreck", "link": "https://kxan.com/killed1", "pubDate": _PUB_DATE}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        conn = sqlite3.connect(self.db_path)
        inc_rows = conn.execute("SELECT * FROM incidents").fetchall()
        conn.close()
        self.assertEqual(len(inc_rows), 0)
        send_dm.assert_not_called()

    def test_no_pub_ts_article_is_skipped(self):
        """Articles with no pubDate should be skipped (no pub_ts)."""
        no_date_rss = (
            "<?xml version=\"1.0\"?>"
            "<rss version=\"2.0\"><channel>"
            "<item>"
            "<title>APD: Homicide investigation opens</title>"
            "<link>https://kxan.com/nodate</link>"
            "</item>"
            "</channel></rss>"
        )
        send_dm = mock.MagicMock()
        self._run_poll(no_date_rss, send_dm=send_dm)
        send_dm.assert_not_called()

    def test_stale_article_is_skipped(self):
        """Articles older than _ARTICLE_MAX_AGE_SECS should be skipped."""
        stale_date = formatdate(time.time() - (_ARTICLE_MAX_AGE_SECS + 3600), usegmt=True)
        rss = _make_rss([{"title": "APD: Homicide from last week", "link": "https://kxan.com/stale1", "pubDate": stale_date}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        conn = sqlite3.connect(self.db_path)
        inc_rows = conn.execute("SELECT * FROM incidents").fetchall()
        conn.close()
        self.assertEqual(len(inc_rows), 0)
        send_dm.assert_not_called()

    def test_unmatched_article_creates_new_incident(self):
        rss = _make_rss([{"title": "APD: Shooting on Slaughter Lane", "link": "https://kxan.com/slt1", "pubDate": _PUB_DATE}])
        self._run_poll(rss)
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT * FROM incidents").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)

    def test_unmatched_incident_description_contains_press_release_tag(self):
        rss = _make_rss([{"title": "APD: Shooting on Slaughter Lane", "link": "https://kxan.com/slt2", "pubDate": _PUB_DATE}])
        self._run_poll(rss)
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT description FROM incidents").fetchone()
        conn.close()
        self.assertIn("[APD Press Release]", row[0])

    def test_unmatched_article_sends_dm_alert(self):
        rss = _make_rss([{"title": "APD: Fatal shooting near UT", "link": "https://kxan.com/ut1", "pubDate": _PUB_DATE}])
        send_dm = mock.MagicMock()
        self._run_poll(rss, send_dm=send_dm)
        send_dm.assert_called_once()

    def test_matched_article_links_to_existing_incident(self):
        ts_event = time.time() - 1800
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (ts_event, ts_event, "SHOOTING", "Shooting on Congress Ave", '["AFD"]', "[]", "Congress Ave"),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()

        rss = _make_rss([{"title": "APD Press Release: Shooting on Congress Avenue", "link": "https://kxan.com/congr1", "pubDate": _PUB_DATE}])
        self._run_poll(rss)

        conn = sqlite3.connect(self.db_path)
        linked = conn.execute("SELECT * FROM incident_articles WHERE incident_id=?", (inc_id,)).fetchall()
        conn.close()
        self.assertTrue(len(linked) >= 1, "Article should be linked to existing incident")

    def test_atak_marker_posted_when_coords_available(self):
        def _geocode_with_coords(addr):
            return (30.27, -97.74)

        rss = _make_rss([{"title": "APD: Stabbing at 800 Cesar Chavez", "link": "https://kxan.com/stab1", "pubDate": _PUB_DATE}])
        atak_fn = mock.MagicMock()
        send_dm = mock.MagicMock()

        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss.encode()
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                        return_value={"address": "800 Cesar Chavez St", "summary": "APD stabbing"}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda su, t, link, k, cid: link), \
             mock.patch("modules.pollers.impl.apd_news._append_homicide_json"), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert", new=send_dm):
            self.poller._poll_apd_press_releases(
                db_path=self.db_path,
                talk_base="http://talk.test",
                talk_user="u",
                talk_pass="p",
                talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=_geocode_with_coords,
                atak_post_fn=atak_fn,
            )

        # Give daemon threads a moment to run
        time.sleep(0.2)
        atak_fn.assert_called()

    def test_rss_fetch_error_propagates(self):
        """Network errors during RSS fetch must reach run() so BasePoller backs off."""
        with mock.patch("urllib.request.urlopen", side_effect=Exception("timeout")):
            with self.assertRaises(Exception) as ctx:
                self.poller._poll_apd_press_releases(
                    db_path=self.db_path,
                    talk_base="http://talk.test",
                    talk_user="u", talk_pass="p",
                    talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                    google_cse_api_key="", google_cse_id="",
                    pi_fetch_url="", pi_fetch_token="",
                    geocode_fn=lambda a: None,
                    atak_post_fn=mock.MagicMock(),
                )
        self.assertIn("timeout", str(ctx.exception))

    def test_rss_fetch_error_marks_nothing_seen(self):
        """A failed fetch must not mark articles as seen and suppress them later."""
        link = "https://kxan.com/never_seen"
        with mock.patch("urllib.request.urlopen", side_effect=Exception("timeout")):
            with self.assertRaises(Exception):
                self.poller._poll_apd_press_releases(
                    db_path=self.db_path,
                    talk_base="http://talk.test",
                    talk_user="u", talk_pass="p",
                    talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                    google_cse_api_key="", google_cse_id="",
                    pi_fetch_url="", pi_fetch_token="",
                    geocode_fn=lambda a: None,
                    atak_post_fn=mock.MagicMock(),
                )
        conn = sqlite3.connect(self.db_path)
        seen = conn.execute("SELECT url FROM apd_seen WHERE url=?", (link,)).fetchall()
        conn.close()
        self.assertEqual(seen, [])


# ===========================================================================
# 12. APDNewsPoller._poll_traffic_news() — integration (mocked I/O)
# ===========================================================================

class TestPollTrafficNews(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()

    def tearDown(self):
        os.unlink(self.db_path)

    def _run_poll(self, rss_xml: str, geocode_fn=None):
        if geocode_fn is None:
            geocode_fn = lambda addr: None  # noqa: E731

        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss_xml.encode()
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article", return_value={}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link):
            self.poller._poll_traffic_news(
                db_path=self.db_path,
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=geocode_fn,
            )

    def test_already_seen_traffic_article_not_reprocessed(self):
        link = "https://kvue.com/traffic_seen"
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO apd_seen (url, ts) VALUES (?, ?)", (link, time.time()))
        conn.commit()
        conn.close()
        rss = _make_rss([{"title": "Fatal crash on IH-35", "link": link, "pubDate": _PUB_DATE}])
        # Should not create new incidents or raise
        self._run_poll(rss)
        conn = sqlite3.connect(self.db_path)
        arts = conn.execute("SELECT * FROM incident_articles").fetchall()
        conn.close()
        self.assertEqual(len(arts), 0)

    def test_traffic_article_without_fatal_keyword_skipped(self):
        rss = _make_rss([{"title": "Minor fender-bender on Lamar", "link": "https://kvue.com/fender1", "pubDate": _PUB_DATE}])
        self._run_poll(rss)
        conn = sqlite3.connect(self.db_path)
        arts = conn.execute("SELECT * FROM incident_articles").fetchall()
        conn.close()
        self.assertEqual(len(arts), 0)

    def test_traffic_article_with_no_pub_ts_is_skipped(self):
        no_date_rss = (
            "<?xml version=\"1.0\"?>"
            "<rss version=\"2.0\"><channel>"
            "<item>"
            "<title>Fatal crash on 183</title>"
            "<link>https://kvue.com/crash_nodate</link>"
            "</item>"
            "</channel></rss>"
        )
        self._run_poll(no_date_rss)
        conn = sqlite3.connect(self.db_path)
        arts = conn.execute("SELECT * FROM incident_articles").fetchall()
        conn.close()
        self.assertEqual(len(arts), 0)

    def test_matched_traffic_article_stored_as_incident_article(self):
        ts_event = time.time() - 1800
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (ts_event, ts_event, "FATAL CRASH", "Fatal crash on IH-35", '["AFD"]', "[]", "IH-35 near 183"),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()

        rss = _make_rss([{"title": "Person killed in fatal crash on IH-35", "link": "https://kvue.com/fatal1", "pubDate": _PUB_DATE}])
        self._run_poll(rss)

        conn = sqlite3.connect(self.db_path)
        linked = conn.execute("SELECT * FROM incident_articles WHERE incident_id=?", (inc_id,)).fetchall()
        conn.close()
        self.assertTrue(len(linked) >= 1)

    def test_traffic_rss_fetch_error_propagates(self):
        """Network errors during traffic RSS fetch must reach run()."""
        with mock.patch("urllib.request.urlopen", side_effect=Exception("timeout")):
            with self.assertRaises(Exception) as ctx:
                self.poller._poll_traffic_news(
                    db_path=self.db_path,
                    google_cse_api_key="", google_cse_id="",
                    pi_fetch_url="", pi_fetch_token="",
                    geocode_fn=lambda a: None,
                )
        self.assertIn("timeout", str(ctx.exception))

    def test_traffic_coordinates_update_incident_location(self):
        ts_event = time.time() - 900
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, tgids, location, lat, lon, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,'active')",
            (ts_event, ts_event, "FATAL CRASH", "Crash on 183", '["AFD"]', "[]", None, None, None),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()

        rss = _make_rss([{"title": "Deadly crash on 183 freeway", "link": "https://kvue.com/dead1", "pubDate": _PUB_DATE}])

        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss.encode()
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                        return_value={"address": "183 Freeway at Airport Blvd", "summary": "Fatal crash"}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link):
            self.poller._poll_traffic_news(
                db_path=self.db_path,
                google_cse_api_key="", google_cse_id="",
                pi_fetch_url="", pi_fetch_token="",
                geocode_fn=lambda addr: (30.27, -97.73),
            )

        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT lat, lon, location FROM incidents WHERE id=?", (inc_id,)).fetchone()
        conn.close()
        self.assertIsNotNone(row[0])
        self.assertIsNotNone(row[1])
        self.assertIn("183", row[2])


# ---------------------------------------------------------------------------
# Homicide seed sandbox
# ---------------------------------------------------------------------------
# The seed used to be a hardcoded "/opt/battlebuddy/homicides_2026.json".  On a
# clean clone that path does not exist, so any test that reached
# _append_homicide_json tried to create /opt/battlebuddy/homicides_2026.json.tmp
# and failed -- and on the production host the same write would have clobbered
# the curated seed with a single new entry.  _install_seed_sandbox() points the
# seed at a temp file and restores every global it touches, so a test run can
# never read or write the production tree.

_PROD_TREE = "/opt/battlebuddy"
_SEED_BASENAME = "homicides_2026.json"


def _assert_seed_stays_in_sandbox(tmpdir):
    """Cleanup guard: the resolved seed path must never leave *tmpdir*.

    Registered via addCleanup so a test that redirects the seed to a different
    location (e.g. a read-only fixture dir) is still checked for containment
    rather than exact equality.
    """
    resolved = os.path.realpath(_homicide_seed_path())
    if resolved.startswith(_PROD_TREE):
        raise AssertionError(
            f"seed path points into the production tree: {resolved}")
    if not (resolved == os.path.realpath(tmpdir)
            or resolved.startswith(os.path.realpath(tmpdir) + os.sep)):
        raise AssertionError(
            f"seed path escaped the sandbox {tmpdir!r}: {_homicide_seed_path()!r}")


def _install_seed_sandbox(testcase):
    """Redirect the homicide seed into a fresh temp dir for *testcase*.

    Returns the temp dir. Registers cleanups that restore os.environ, remove
    the temp dir, and assert the resolved seed path stayed inside the sandbox
    and outside the production tree.
    """
    tmpdir = tempfile.mkdtemp(prefix="apd-seed-")
    env_patch = mock.patch.dict(
        os.environ, {"HOMICIDE_SEED_PATH": os.path.join(tmpdir, _SEED_BASENAME)},
        clear=False,
    )
    env_patch.start()
    testcase.addCleanup(env_patch.stop)
    testcase.addCleanup(shutil.rmtree, tmpdir, True)
    testcase.addCleanup(_assert_seed_stays_in_sandbox, tmpdir)
    return tmpdir


# ===========================================================================
# 12b. APDNewsPoller.run() — feed-failure aggregation
# ===========================================================================

class TestRunFeedFailureAggregation(unittest.TestCase):
    """run() must attempt both feeds, then surface every failure to BasePoller."""

    def setUp(self):
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()
        # run() reads the full modules.config surface, unlike the sub-polls which
        # take their config as arguments. Other test modules in this suite
        # register their own minimal sys.modules["modules.config"] (e.g. the CAD
        # suite installs DB_PATH only), so pin a complete stub for the duration
        # of each test and restore whatever was there afterwards.
        self._prev_config = sys.modules.get("modules.config")
        _pkg = sys.modules.get("modules")
        self._prev_pkg_attr = getattr(_pkg, "config", None) if _pkg is not None else None
        self._has_pkg_attr = _pkg is not None and hasattr(_pkg, "config")
        _stub_leaf(
            "modules.config",
            DB_PATH=self.db_path,
            TALK_BASE="http://talk.test",
            TALK_USER="user",
            TALK_PASS="pass",
            TALK_ROOMS={"apd": "room_apd", "incidents": "room_inc"},
            GOOGLE_CSE_API_KEY="",
            GOOGLE_CSE_ID="",
            PI_FETCH_URL="",
            PI_FETCH_TOKEN="",
        )

        # The homicide press-release path appends to the seed. Give it a valid
        # temp seed so these tests exercise feed aggregation, not seed faults.
        self._seed_tmpdir = _install_seed_sandbox(self)
        with open(os.path.join(self._seed_tmpdir, _SEED_BASENAME), "w") as f:
            json.dump([], f)

    def tearDown(self):
        if self._prev_config is None:
            sys.modules.pop("modules.config", None)
        else:
            sys.modules["modules.config"] = self._prev_config
        _pkg = sys.modules.get("modules")
        if _pkg is not None:
            if self._has_pkg_attr:
                _pkg.config = self._prev_pkg_attr
            elif hasattr(_pkg, "config"):
                del _pkg.config
        os.unlink(self.db_path)

    def _urlopen_for(self, *, apd_ok: bool, traffic_ok: bool, rss: str = ""):
        """Build a urlopen stub that fails or serves *rss* per feed."""
        def _fake_urlopen(req, timeout=None):
            url = getattr(req, "full_url", req)
            if url == TRAFFIC_NEWS_URL:
                if not traffic_ok:
                    raise Exception("traffic upstream down")
                resp = mock.MagicMock()
                resp.read.return_value = rss.encode()
                return resp
            if not apd_ok:
                raise Exception("apd upstream down")
            resp = mock.MagicMock()
            resp.read.return_value = rss.encode()
            return resp
        return _fake_urlopen

    def _insert_incident(self, itype: str, description: str) -> int:
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, "
            "agencies, tgids, location, lat, lon, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,'active')",
            (time.time() - 900, time.time() - 900, itype, description,
             '["APD"]', "[]", None, None, None),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()
        return inc_id

    def test_both_feeds_failing_raises_aggregate_naming_both(self):
        with mock.patch("urllib.request.urlopen",
                        side_effect=self._urlopen_for(apd_ok=False, traffic_ok=False)):
            with self.assertRaises(APDNewsFetchError) as ctx:
                self.poller.run()

        names = [name for name, _exc in ctx.exception.errors]
        self.assertEqual(names, ["apd-news", "traffic-news"])
        self.assertIn("2 news feed(s) failed", str(ctx.exception))
        self.assertIn("apd upstream down", str(ctx.exception))
        self.assertIn("traffic upstream down", str(ctx.exception))

    def test_single_feed_failure_still_runs_the_other_feed(self):
        """A failing press-release feed must not starve the traffic feed."""
        inc_id = self._insert_incident("FATAL CRASH", "Fatal crash on IH-35")
        rss = _make_rss([
            {"title": "Person killed in fatal crash on IH-35",
             "link": "https://kvue.com/fatal_run1", "pubDate": _PUB_DATE},
        ])

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=self._urlopen_for(apd_ok=False, traffic_ok=True, rss=rss),
        ), mock.patch(
            "modules.pollers.impl.apd_news._apd_fetch_article", return_value={},
        ), mock.patch(
            "modules.pollers.impl.apd_news._resolve_article_url",
            side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link,
        ):
            with self.assertRaises(APDNewsFetchError) as ctx:
                self.poller.run()

        # Only the press-release feed is reported as failed...
        names = [name for name, _exc in ctx.exception.errors]
        self.assertEqual(names, ["apd-news"])

        # ...but the healthy traffic feed was still fully processed and committed.
        conn = sqlite3.connect(self.db_path)
        linked = conn.execute(
            "SELECT incident_id FROM incident_articles WHERE source='traffic-news'"
        ).fetchall()
        seen = conn.execute(
            "SELECT url FROM apd_seen WHERE url=?", ("https://kvue.com/fatal_run1",)
        ).fetchall()
        conn.close()
        self.assertEqual(linked, [(inc_id,)])
        self.assertEqual(len(seen), 1)

    def test_traffic_failure_still_runs_press_release_feed(self):
        rss = _make_rss([
            {"title": "APD Press Release: Homicide Investigation",
             "link": "https://kxan.com/pr_run1", "pubDate": _PUB_DATE},
        ])

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=self._urlopen_for(apd_ok=True, traffic_ok=False, rss=rss),
        ):
            with self.assertRaises(APDNewsFetchError) as ctx:
                self.poller.run()

        names = [name for name, _exc in ctx.exception.errors]
        self.assertEqual(names, ["traffic-news"])

        conn = sqlite3.connect(self.db_path)
        seen = conn.execute(
            "SELECT url FROM apd_seen WHERE url=?", ("https://kxan.com/pr_run1",)
        ).fetchall()
        conn.close()
        self.assertEqual(len(seen), 1)

    def test_all_feeds_healthy_does_not_raise(self):
        rss = _make_rss([
            {"title": "APD Press Release: Homicide Investigation",
             "link": "https://kxan.com/pr_ok", "pubDate": _PUB_DATE},
        ])
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=self._urlopen_for(apd_ok=True, traffic_ok=True, rss=rss),
        ):
            self.poller.run()  # must not raise

    def test_fetch_error_class_is_runtime_error_for_backoff_loop(self):
        """BasePoller._loop catches Exception; the aggregate must be one."""
        self.assertTrue(issubclass(APDNewsFetchError, RuntimeError))
        self.assertTrue(issubclass(APDNewsFetchError, Exception))

    def test_run_failure_marks_cycle_failed_for_base_poller(self):
        """End-to-end: a failing run() drives BasePoller's failure counter."""
        poller = APDNewsPoller()

        def _fail_once():
            poller.stop_event.set()  # stop after this single cycle
            raise APDNewsFetchError([("apd-news", Exception("apd upstream down"))])

        poller.run = _fail_once
        poller._loop()

        self.assertEqual(poller.consecutive_failures, 1)
        self.assertEqual(poller.last_success_ts, 0.0)

    def test_successful_run_clears_failure_counter(self):
        """A healthy cycle after failures must reset the counter and stamp success."""
        poller = APDNewsPoller()
        poller._record_failure()
        self.assertEqual(poller.consecutive_failures, 1)

        def _succeed_once():
            poller.stop_event.set()  # stop after this single cycle

        poller.run = _succeed_once
        poller._loop()

        self.assertEqual(poller.consecutive_failures, 0)
        self.assertGreater(poller.last_success_ts, 0.0)


# ===========================================================================
# 13. Package __init__ re-exports
# ===========================================================================

class TestExportedFromInit(unittest.TestCase):
    def test_import_from_package(self):
        """APDNewsPoller must be importable from modules.pollers (the package)."""
        # modules.pollers is already loaded via the stubs above; we can also
        # test the impl package directly.
        from modules.pollers.impl.apd_news import APDNewsPoller as _P
        self.assertIs(_P, APDNewsPoller)

    def test_in_all(self):
        """APDNewsPoller should appear in the pollers package __all__ (if defined)."""
        # __init__.py defines __all__ including APDNewsPoller
        import importlib
        pkg = importlib.import_module("modules.pollers")
        if hasattr(pkg, "__all__"):
            self.assertIn("APDNewsPoller", pkg.__all__)


# ===========================================================================
# 14. Thread-safety — concurrent apd_seen dedup
# ===========================================================================

class TestConcurrentDedup(unittest.TestCase):
    """Verify that the _APD_NEWS_LOCK prevents race conditions when multiple
    pollers (or threads) write to apd_seen simultaneously."""

    def setUp(self):
        self.db_path = _tmp_db()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_concurrent_inserts_do_not_corrupt_db(self):
        link = "https://kxan.com/concurrent_test"
        results = []
        errors = []

        def _try_insert():
            try:
                with _APD_NEWS_LOCK:
                    conn = sqlite3.connect(self.db_path)
                    existing = {row[0] for row in conn.execute("SELECT url FROM apd_seen")}
                    if link not in existing:
                        conn.execute("INSERT OR IGNORE INTO apd_seen (url, ts) VALUES (?,?)", (link, time.time()))
                        conn.commit()
                        results.append("inserted")
                    else:
                        results.append("skipped")
                    conn.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_try_insert) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Unexpected errors: {errors}")
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT url FROM apd_seen WHERE url=?", (link,)).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1, "URL should be inserted exactly once")
        self.assertEqual(results.count("inserted"), 1)
        self.assertEqual(results.count("skipped"), 9)


# ===========================================================================
# 14. Homicide seed path isolation + valid/missing seed behaviour
# ===========================================================================
# Every test below redirects HOMICIDE_SEED_PATH into its own temp dir (see
# _install_seed_sandbox) and audits that nothing under /opt/battlebuddy is
# touched.


class _WriteAuditor:
    """Record every path opened for writing or renamed inside the block.

    Used to prove that a test run cannot read or write the production seed,
    which is the property the hardcoded path violated.
    """

    def __init__(self) -> None:
        self.paths: list[str] = []

    def _record(self, target) -> None:
        try:
            self.paths.append(os.fspath(target))
        except TypeError:
            self.paths.append(str(target))

    def __enter__(self) -> "_WriteAuditor":
        self._real_open = builtins.open
        self._real_replace = os.replace

        def _open_spy(file, mode="r", *args, **kwargs):
            if any(flag in str(mode) for flag in ("w", "a", "x", "+")):
                self._record(file)
            return self._real_open(file, mode, *args, **kwargs)

        def _replace_spy(src, dst, *args, **kwargs):
            self._record(src)
            self._record(dst)
            return self._real_replace(src, dst, *args, **kwargs)

        builtins.open = _open_spy
        os.replace = _replace_spy
        return self

    def __exit__(self, *exc_info) -> None:
        builtins.open = self._real_open
        os.replace = self._real_replace

    @property
    def production_writes(self) -> list[str]:
        return [p for p in self.paths if p.startswith(_PROD_TREE)]


class _SeedSandboxTest(unittest.TestCase):
    """Base: point the seed at a temp file, then restore every global touched."""

    def setUp(self):
        self._tmpdir = _install_seed_sandbox(self)
        self.seed_path = os.path.join(self._tmpdir, _SEED_BASENAME)
        self.assertEqual(_homicide_seed_path(), self.seed_path)

    def _write_seed(self, entries) -> None:
        with open(self.seed_path, "w") as f:
            json.dump(entries, f, indent=4)

    def _write_raw_seed(self, text: str) -> None:
        with open(self.seed_path, "w") as f:
            f.write(text)

    def _read_seed(self) -> list:
        with open(self.seed_path) as f:
            return json.load(f)

    def _append(self, url: str, **overrides):
        kwargs = {
            "inc_id": 1,
            "date": "2026-03-01",
            "address": "100 Main St",
            "victim": "",
            "summary": "APD Press Release: Homicide Investigation",
            "url": url,
            "lat": None,
            "lon": None,
        }
        kwargs.update(overrides)
        return _append_homicide_json(**kwargs)


class TestHomicideSeedPathResolution(unittest.TestCase):
    """The seed path must follow the configured data/home directory."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        for key in ("HOMICIDE_SEED_PATH", "BATTLE_BUDDY_DATA_DIR", "BATTLE_BUDDY_HOME"):
            os.environ.pop(key, None)
        self.addCleanup(patcher.stop)

    def test_production_default_is_preserved(self):
        # No env at all must still resolve to the production seed path.
        self.assertEqual(
            _homicide_seed_path(), f"{_PROD_TREE}/homicides_2026.json"
        )

    def test_home_override_redirects_seed_into_sandbox(self):
        os.environ["BATTLE_BUDDY_HOME"] = "/tmp/bb-sandbox"
        self.assertEqual(
            _homicide_seed_path(), "/tmp/bb-sandbox/homicides_2026.json"
        )
        self.assertFalse(_homicide_seed_path().startswith(_PROD_TREE))

    def test_data_dir_override_wins_over_home(self):
        os.environ["BATTLE_BUDDY_HOME"] = "/tmp/bb-sandbox"
        os.environ["BATTLE_BUDDY_DATA_DIR"] = "/tmp/bb-sandbox/data"
        self.assertEqual(
            _homicide_seed_path(), "/tmp/bb-sandbox/data/homicides_2026.json"
        )

    def test_explicit_seed_env_override_wins(self):
        os.environ["BATTLE_BUDDY_HOME"] = "/tmp/bb-sandbox"
        os.environ["BATTLE_BUDDY_DATA_DIR"] = "/tmp/bb-sandbox/data"
        os.environ["HOMICIDE_SEED_PATH"] = "/tmp/bb-sandbox/custom_seed.json"
        self.assertEqual(_homicide_seed_path(), "/tmp/bb-sandbox/custom_seed.json")

    def test_empty_seed_env_falls_back_to_home(self):
        os.environ["BATTLE_BUDDY_HOME"] = "/tmp/bb-sandbox"
        os.environ["HOMICIDE_SEED_PATH"] = ""
        self.assertEqual(
            _homicide_seed_path(), "/tmp/bb-sandbox/homicides_2026.json"
        )

    def test_module_source_has_no_hardcoded_production_seed_path(self):
        """Regression guard: the literal seed path must not come back."""
        source = Path(apd_news.__file__).read_text()
        self.assertNotIn(f'"{_PROD_TREE}/homicides_2026.json"', source)
        self.assertNotIn(f"'{_PROD_TREE}/homicides_2026.json'", source)


class TestAppendHomicideJson(_SeedSandboxTest):
    """Valid and missing seed behaviour, and sandbox-only writes."""

    def setUp(self):
        super().setUp()
        self._write_seed([
            {"n": 1, "date": "2026-01-01", "address": "A", "victim": "",
             "summary": "first", "url": "https://kxan.com/first"},
            {"n": 2, "date": "2026-01-02", "address": "B", "victim": "",
             "summary": "second", "url": "https://kxan.com/second"},
        ])

    def test_appends_with_next_sequence_number(self):
        self._append("https://kxan.com/third")
        data = self._read_seed()
        self.assertEqual(len(data), 3)
        self.assertEqual(data[-1]["n"], 3)
        self.assertEqual(data[-1]["url"], "https://kxan.com/third")
        self.assertEqual(data[-1]["date"], "2026-03-01")

    def test_append_preserves_existing_entries(self):
        self._append("https://kxan.com/third")
        data = self._read_seed()
        self.assertEqual([e["url"] for e in data[:2]],
                         ["https://kxan.com/first", "https://kxan.com/second"])

    def test_coordinates_only_included_when_given(self):
        self._append("https://kxan.com/with-geo", lat=30.27, lon=-97.74)
        entry = self._read_seed()[-1]
        self.assertEqual(entry["lat"], 30.27)
        self.assertEqual(entry["lon"], -97.74)

        # Different address AND date: the date+address dedupe must not fire.
        self._append("https://kxan.com/no-geo", date="2026-03-02",
                     address="200 Oak Ave")
        entry = self._read_seed()[-1]
        self.assertNotIn("lat", entry)
        self.assertNotIn("lon", entry)

    def test_duplicate_url_is_deduped(self):
        self._append("https://kxan.com/first")
        self.assertEqual(len(self._read_seed()), 2)

    def test_duplicate_url_with_tracking_params_is_deduped(self):
        self._append("https://kxan.com/first?utm_source=rss&utm_medium=feed")
        self.assertEqual(len(self._read_seed()), 2)

    def test_duplicate_url_fragment_and_slash_is_deduped(self):
        self._append("https://kxan.com/second/?utm_campaign=x#section")
        self.assertEqual(len(self._read_seed()), 2)

    def test_same_case_two_urls_appends_once(self):
        """Same date + same named victim from two different URLs = one case."""
        self._append("https://kxan.com/alt-outlet",
                     victim="John Doe, 30")
        self.assertEqual(len(self._read_seed()), 3)
        self._append("https://kvue.com/other-outlet",
                     victim="John Doe, 30")
        self.assertEqual(len(self._read_seed()), 3)

    def test_same_date_unknown_victim_appends(self):
        """'Unknown' is a placeholder: never a victim dedupe key."""
        self._append("https://kxan.com/unk1", victim="Unknown")
        self.assertEqual(len(self._read_seed()), 3)
        self._append("https://kvue.com/unk2", victim="Unknown",
                     address="200 Oak Ave")
        self.assertEqual(len(self._read_seed()), 4)

    def test_same_date_empty_victim_appends(self):
        """Empty victim + empty address = no key at all: date alone never dedupes."""
        self._append("https://kxan.com/empty1", victim="", address="")
        self.assertEqual(len(self._read_seed()), 3)
        self._append("https://kvue.com/empty2", victim="", address="")
        self.assertEqual(len(self._read_seed()), 4)

    def test_same_date_address_dedupes(self):
        """Same date + same specific address = duplicate even with a new URL."""
        self._append("https://kxan.com/addr1", victim="Unknown",
                     address="100 Main St")
        self.assertEqual(len(self._read_seed()), 3)
        self._append("https://kvue.com/addr2", victim="",
                     address="100 Main St")
        self.assertEqual(len(self._read_seed()), 3)

    def test_two_victims_same_date_append_twice(self):
        """Two distinct named victims on one date are two cases."""
        self._append("https://kxan.com/v1", victim="Jane Roe, 22")
        self._append("https://kvue.com/v2", victim="John Moe, 44",
                     address="200 Oak Ave")
        self.assertEqual(len(self._read_seed()), 4)

    def test_two_named_victims_same_date_address_append_twice(self):
        """Address dedupe applies only when a victim is a placeholder:
        two named victims at the same date and address are two cases."""
        self._append("https://kxan.com/dup-addr1", victim="Jane Roe, 22",
                     address="100 Main St")
        self._append("https://kvue.com/dup-addr2", victim="John Moe, 44",
                     address="100 Main St")
        self.assertEqual(len(self._read_seed()), 4)

    def test_two_unidentified_victims_same_date_append_twice(self):
        """'Unidentified' is a placeholder: never a victim dedupe key, even
        at different addresses on the same date."""
        self._append("https://kxan.com/unid1", victim="Unidentified")
        self._append("https://kvue.com/unid2", victim="Unidentified",
                     address="200 Oak Ave")
        self.assertEqual(len(self._read_seed()), 4)

    def test_placeholder_address_is_not_a_dedupe_key(self):
        """'Unknown'/'Unidentified' addresses never dedupe, even when the
        victim is a placeholder too."""
        self._append("https://kxan.com/phaddr1", victim="Unknown",
                     address="Unknown")
        self._append("https://kvue.com/phaddr2", victim="",
                     address="Unidentified")
        self.assertEqual(len(self._read_seed()), 4)

    def test_dedupe_skips_are_logged(self):
        with self.assertLogs("APDNewsPoller", level="INFO") as logs:
            self._append("https://kxan.com/first")
            self._append("")
        joined = "\n".join(logs.output)
        self.assertIn("duplicate url", joined)
        self.assertIn("empty url", joined)

    def test_empty_url_is_dropped_without_writing(self):
        with _WriteAuditor() as auditor:
            self._append("")
        self.assertEqual(len(self._read_seed()), 2)
        self.assertNotIn(self.seed_path, auditor.paths)

    def test_write_stays_inside_sandbox(self):
        with _WriteAuditor() as auditor:
            self._append("https://kxan.com/third")
        self.assertEqual(auditor.production_writes, [])
        self.assertIn(self.seed_path, auditor.paths)

    def test_no_tmp_file_left_behind(self):
        self._append("https://kxan.com/third")
        self.assertFalse(os.path.exists(self.seed_path + ".tmp"))

    def test_missing_seed_raises_and_creates_nothing(self):
        os.unlink(self.seed_path)
        with self.assertRaises(HomicideSeedError) as ctx:
            self._append("https://kxan.com/third")
        self.assertIn("not found", str(ctx.exception))
        # A missing seed must NOT be silently recreated from an empty list.
        self.assertFalse(os.path.exists(self.seed_path))
        self.assertFalse(os.path.exists(self.seed_path + ".tmp"))

    def test_corrupt_seed_raises_and_is_not_overwritten(self):
        self._write_raw_seed("{not json at all")
        with self.assertRaises(HomicideSeedError):
            self._append("https://kxan.com/third")
        with open(self.seed_path) as f:
            self.assertEqual(f.read(), "{not json at all")

    def test_non_list_seed_raises(self):
        self._write_raw_seed('{"n": 1}')
        with self.assertRaises(HomicideSeedError) as ctx:
            self._append("https://kxan.com/third")
        self.assertIn("must be a JSON list", str(ctx.exception))

    def test_seed_error_is_runtime_error_for_backoff_loop(self):
        # BasePoller only backs off on RuntimeError-derived failures.
        self.assertTrue(issubclass(HomicideSeedError, RuntimeError))

    def test_seed_path_that_is_a_directory_raises_unreadable(self):
        """Deterministic OSError branch (root cannot be blocked by chmod)."""
        os.unlink(self.seed_path)
        os.mkdir(self.seed_path)
        os.environ["HOMICIDE_SEED_PATH"] = self.seed_path
        with self.assertRaises(HomicideSeedError) as ctx:
            self._append("https://kxan.com/third")
        self.assertIn("unreadable", str(ctx.exception))
        # A directory at the seed path must not be replaced by a fresh file.
        self.assertTrue(os.path.isdir(self.seed_path))
        self.assertFalse(os.path.exists(self.seed_path + ".tmp"))

    def test_seed_under_a_non_directory_raises_not_found(self):
        """The parent not being a directory is a fault, not an empty seed."""
        blocker = os.path.join(self._tmpdir, "blocker")
        with open(blocker, "w") as f:
            f.write("i am a file, not a directory")
        os.environ["HOMICIDE_SEED_PATH"] = os.path.join(blocker, _SEED_BASENAME)
        with self.assertRaises(HomicideSeedError) as ctx:
            self._append("https://kxan.com/third")
        self.assertIn("not found", str(ctx.exception))

    def test_unwritable_seed_raises_instead_of_succeeding(self):
        ro_dir = os.path.join(self._tmpdir, "ro")
        os.makedirs(ro_dir)
        ro_seed = os.path.join(ro_dir, "homicides_2026.json")
        self._write_seed([])
        shutil.move(self.seed_path, ro_seed)
        os.chmod(ro_dir, 0o500)
        self.addCleanup(os.chmod, ro_dir, 0o700)
        os.environ["HOMICIDE_SEED_PATH"] = ro_seed
        if os.access(ro_dir, os.W_OK):
            self.skipTest("running with write access to a read-only dir")
        with self.assertRaises(HomicideSeedError) as ctx:
            self._append("https://kxan.com/third")
        self.assertIn("unwritable", str(ctx.exception))


class TestHomicideSeedAggregationIsolation(_SeedSandboxTest):
    """The press-release sub-poll must use the sandbox seed, never /opt."""

    def setUp(self):
        super().setUp()
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()
        self._write_seed([])
        self._rss = _make_rss([{
            "title": "APD Press Release: Homicide Investigation on 6th St",
            "link": "https://kxan.com/sandbox-hom1",
            "pubDate": _PUB_DATE,
        }])

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _mocked_article_fetch(self):
        return mock.patch(
            "modules.pollers.impl.apd_news._apd_fetch_article",
            return_value={"address": "600 6th St", "summary": "APD homicide"},
        )

    def _run_poll(self):
        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = self._rss.encode()
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             self._mocked_article_fetch(), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert",
                               new=mock.MagicMock()):
            self.poller._poll_apd_press_releases(
                db_path=self.db_path,
                talk_base="http://talk.test",
                talk_user="u",
                talk_pass="p",
                talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=lambda addr: None,
                atak_post_fn=mock.MagicMock(),
            )

    def test_homicide_press_release_appends_to_sandbox_seed(self):
        with _WriteAuditor() as auditor:
            self._run_poll()
        self.assertEqual(auditor.production_writes, [])
        data = self._read_seed()
        self.assertEqual(len(data), 1, "homicide press release must reach the seed")
        self.assertEqual(data[0]["n"], 1)

    def test_missing_seed_fails_the_cycle_instead_of_succeeding(self):
        os.unlink(self.seed_path)
        with self.assertRaises(HomicideSeedError):
            self._run_poll()
        # The curated file must not be recreated behind the operator's back.
        self.assertFalse(os.path.exists(self.seed_path))

    def test_run_reports_missing_seed_as_a_failed_cycle(self):
        """A missing seed must reach BasePoller as a failure, not a clean run."""
        os.unlink(self.seed_path)
        prev_config = sys.modules.get("modules.config")
        pkg = sys.modules.get("modules")
        prev_attr = getattr(pkg, "config", None)
        _stub_leaf(
            "modules.config",
            DB_PATH=self.db_path,
            TALK_BASE="http://talk.test",
            TALK_USER="user",
            TALK_PASS="pass",
            TALK_ROOMS={"apd": "room_apd", "incidents": "room_inc"},
            GOOGLE_CSE_API_KEY="",
            GOOGLE_CSE_ID="",
            PI_FETCH_URL="",
            PI_FETCH_TOKEN="",
        )

        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = self._rss.encode()
            return resp

        try:
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
                 mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                            return_value={}), \
                 mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                            side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link):
                with self.assertRaises(APDNewsFetchError) as ctx:
                    self.poller.run()
        finally:
            if prev_config is None:
                sys.modules.pop("modules.config", None)
            else:
                sys.modules["modules.config"] = prev_config
            if pkg is not None and hasattr(pkg, "config"):
                pkg.config = prev_attr

        names = [name for name, _ in ctx.exception.errors]
        self.assertIn("apd-news", names)
        self.assertIn("not found", str(ctx.exception))
        self.assertFalse(os.path.exists(self.seed_path))


# ===========================================================================
# 15. apd_seen write-after-outcome — no silent article loss
# ===========================================================================
# Regression coverage for the data-loss bug: the sub-polls used to bulk-insert
# every new URL into apd_seen and commit *before* processing, so an exception
# part-way through a cycle permanently swallowed the unprocessed articles.
# The contract is now: read unseen -> process -> mark seen, and anything that
# raises stays unseen so the next cycle retries exactly that article.

_LOST_MARKER = "on 12th St"
_LOST_TITLE  = f"APD Press Release: Homicide Investigation {_LOST_MARKER}"
_LOST_LINK   = "https://kxan.com/lost_article_1"
_OK_TITLE    = "APD Press Release: Homicide Investigation on 6th St"
_OK_LINK     = "https://kxan.com/ok_article_1"


class TestSeenMarkedOnlyAfterOutcome(unittest.TestCase):
    """apd_seen must record an article only once its outcome is handled."""

    def setUp(self):
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()
        self._seed_dir = _install_seed_sandbox(self)
        self.seed_path = os.path.join(self._seed_dir, _SEED_BASENAME)
        with open(self.seed_path, "w") as f:
            json.dump([], f)

    def tearDown(self):
        os.unlink(self.db_path)

    # -- helpers ----------------------------------------------------------

    def _seen(self) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        rows = [r[0] for r in conn.execute("SELECT url FROM apd_seen")]
        conn.close()
        return rows

    def _incident_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        n = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        conn.close()
        return n

    def _insert_incident(self, itype: str, description: str) -> int:
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, "
            "agencies, tgids, location, lat, lon, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,'active')",
            (time.time() - 900, time.time() - 900, itype, description,
             '["APD"]', "[]", None, None, None),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()
        return inc_id

    def _cycle(self, rss_xml: str, *, fail_titles: tuple = ()):
        """Run one press-release cycle; fail processing for *fail_titles*.

        Returns the sub-poll return value (None) so a healthy cycle can be
        asserted to be silent.
        """
        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss_xml.encode()
            return resp

        def _match(title, itype, ts, db_path):
            if any(marker in title for marker in fail_titles):
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return (None, 0.0)

        send_dm = mock.MagicMock()
        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article", return_value={}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link), \
             mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                        side_effect=_match), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert", new=send_dm):
            return self.poller._poll_apd_press_releases(
                db_path=self.db_path,
                talk_base="",
                talk_user="u",
                talk_pass="p",
                talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=lambda addr: None,
                atak_post_fn=mock.MagicMock(),
            )

    def _traffic_cycle(self, rss_xml: str, *, inc_id: int = 1, fail: bool = False):
        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss_xml.encode()
            return resp

        def _match(title, itype, ts, db_path):
            if fail:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return (inc_id, 9.0)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article", return_value={}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link), \
             mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                        side_effect=_match):
            return self.poller._poll_traffic_news(
                db_path=self.db_path,
                google_cse_api_key="",
                google_cse_id="",
                pi_fetch_url="",
                pi_fetch_token="",
                geocode_fn=lambda addr: None,
            )

    # -- regression: failure then successful retry ------------------------

    def test_failed_article_stays_unseen_and_retry_succeeds(self):
        """A processing failure must not lose the article: the retry sees it."""
        rss = _make_rss([{
            "title": _LOST_TITLE,
            "link": _LOST_LINK,
            "pubDate": _PUB_DATE,
        }])

        # Cycle 1: processing raises -> explicit failure, nothing marked seen.
        with self.assertRaises(APDNewsArticleError) as ctx:
            self._cycle(rss, fail_titles=(_LOST_MARKER,))
        self.assertEqual([u for u, _ in ctx.exception.errors], [_LOST_LINK])
        self.assertIn(_LOST_LINK, str(ctx.exception))
        self.assertEqual(self._seen(), [], "failed article must stay unseen")
        self.assertEqual(self._incident_count(), 0)

        # Cycle 2: healthy feed -> the same article is picked up again.
        self._cycle(rss)

        self.assertEqual(self._seen(), [_LOST_LINK])
        self.assertEqual(self._incident_count(), 1)
        with open(self.seed_path) as f:
            seed = json.load(f)
        self.assertEqual([e["url"] for e in seed], [_LOST_LINK])

        # Cycle 3: already handled, so no duplicate incident or seed entry.
        self._cycle(rss)
        self.assertEqual(self._incident_count(), 1)
        self.assertEqual(self._seen(), [_LOST_LINK])
        with open(self.seed_path) as f:
            self.assertEqual(len(json.load(f)), 1)

    def test_article_failure_is_aggregated_by_run(self):
        """run() must report an article failure so BasePoller backs off."""
        # run() reads the whole modules.config surface. Another suite in this
        # run may have left a partial stub behind (test_apd_cad_poller), so pin
        # a complete stub for the duration and restore whatever was there.
        prev_config = sys.modules.get("modules.config")
        pkg = sys.modules.get("modules")
        prev_attr = getattr(pkg, "config", None) if pkg is not None else None
        _stub_leaf(
            "modules.config",
            DB_PATH=self.db_path,
            TALK_BASE="",
            TALK_USER="user",
            TALK_PASS="pass",
            TALK_ROOMS={"apd": "room_apd", "incidents": "room_inc"},
            GOOGLE_CSE_API_KEY="",
            GOOGLE_CSE_ID="",
            PI_FETCH_URL="",
            PI_FETCH_TOKEN="",
        )
        try:
            with mock.patch.object(
                APDNewsPoller, "_poll_apd_press_releases",
                side_effect=APDNewsArticleError([(_LOST_LINK, RuntimeError("boom"))]),
            ), mock.patch.object(APDNewsPoller, "_poll_traffic_news"):
                with self.assertRaises(APDNewsFetchError) as ctx:
                    self.poller.run()
        finally:
            if prev_config is None:
                sys.modules.pop("modules.config", None)
            else:
                sys.modules["modules.config"] = prev_config
            if pkg is not None:
                if prev_attr is not None:
                    pkg.config = prev_attr
                elif hasattr(pkg, "config"):
                    delattr(pkg, "config")

        names = [name for name, _ in ctx.exception.errors]
        self.assertIn("apd-news", names)
        self.assertIn(_LOST_LINK, str(ctx.exception))
        self.assertTrue(issubclass(APDNewsArticleError, RuntimeError))

    def test_partial_failure_marks_only_handled_articles_seen(self):
        """A healthy article is committed; only the failed one is retried."""
        rss = _make_rss([
            {"title": _OK_TITLE, "link": _OK_LINK, "pubDate": _PUB_DATE},
            {"title": _LOST_TITLE, "link": _LOST_LINK, "pubDate": _PUB_DATE},
        ])

        with self.assertRaises(APDNewsArticleError) as ctx:
            self._cycle(rss, fail_titles=(_LOST_MARKER,))

        self.assertEqual([u for u, _ in ctx.exception.errors], [_LOST_LINK])
        self.assertEqual(self._seen(), [_OK_LINK])
        self.assertEqual(self._incident_count(), 1)

        # Next cycle retries only the article that failed.
        self._cycle(rss)
        self.assertEqual(sorted(self._seen()), sorted([_OK_LINK, _LOST_LINK]))
        self.assertEqual(self._incident_count(), 2)

    def test_healthy_single_cycle_marks_every_article_seen(self):
        """Normal feed processing stays single-cycle: no lost, no duplicates."""
        links = [f"https://kxan.com/hom_{i}" for i in range(3)]
        rss = _make_rss([
            {"title": f"APD Press Release: Homicide Investigation on {i}th St",
             "link": link, "pubDate": _PUB_DATE}
            for i, link in enumerate(links)
        ])

        self.assertIsNone(self._cycle(rss))

        self.assertEqual(sorted(self._seen()), sorted(links))
        self.assertEqual(self._incident_count(), 3)

    def test_deliberate_skip_is_a_handled_outcome(self):
        """A keyword-filtered article is decided, so it is marked seen once."""
        link = "https://kxan.com/awards_ceremony"
        rss = _make_rss([{"title": "APD awards ceremony downtown",
                          "link": link, "pubDate": _PUB_DATE}])

        self.assertIsNone(self._cycle(rss))

        self.assertEqual(self._seen(), [link])
        self.assertEqual(self._incident_count(), 0)

    def test_traffic_failure_stays_unseen_and_retry_links(self):
        """The traffic sub-poll follows the same write-after-outcome contract."""
        self._insert_incident("FATAL CRASH", "Fatal crash on IH-35")
        link = "https://kvue.com/fatal_retry_1"
        rss = _make_rss([{"title": "Person killed in fatal crash on IH-35",
                          "link": link, "pubDate": _PUB_DATE}])

        with self.assertRaises(APDNewsArticleError) as ctx:
            self._traffic_cycle(rss, fail=True)
        self.assertEqual([u for u, _ in ctx.exception.errors], [link])
        self.assertEqual(self._seen(), [])

        self._traffic_cycle(rss, inc_id=1)

        self.assertEqual(self._seen(), [link])
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT incident_id FROM incident_articles WHERE source='traffic-news'"
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)

        # Already handled: a further cycle neither re-links nor duplicates.
        self._traffic_cycle(rss, inc_id=1)
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT incident_id FROM incident_articles WHERE source='traffic-news'"
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self._seen(), [link])


# ===========================================================================
# 16. Idempotency across a post-insert failure
# ===========================================================================
# apd_seen write-after-outcome keeps a failed article unseen so the next cycle
# retries it. The root cause of the duplication this covers: a press-release
# incident carries the "[APD Press Release]" tag, which
# _match_article_to_incident() excludes from matching — so a retry could never
# recognise the incident the interrupted cycle had already created, and inserted
# a second one (plus a second incident_articles row and a second DM alert).
#
# Processing is now idempotent by article URL: the recorded link/incident is
# found before anything is inserted or alerted, and only the URL-deduped seed
# append is re-attempted. A failure *before* the insert still records nothing,
# so write-after-outcome (nothing lost) is unchanged.

_IDEM_TITLE  = "APD Press Release: Homicide Investigation on 6th St"
_IDEM_LINK   = "https://kxan.com/idem_post_insert_1"
_IDEM_MATCH  = "APD Press Release: Shooting on Congress Avenue"
_IDEM_MATCH_LINK = "https://kxan.com/idem_matched_1"


class _SyncThread:
    """Inline stand-in for threading.Thread inside the poller.

    _process_apd_article fires the DM alert and the ATAK marker on daemon
    threads, so "was the alert sent?" would otherwise be a race. Patching
    threading.Thread inside the poller's namespace runs them inline and makes
    those assertions exact.
    """

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        return None


class TestPostInsertFailureIsIdempotent(_SeedSandboxTest):
    """A retry after a post-insert failure must not duplicate the work."""

    def setUp(self):
        super().setUp()
        self.db_path = _tmp_db()
        self.poller = APDNewsPoller()
        self._write_seed([])
        self.alerts: list[tuple] = []

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _rss(self, title=_IDEM_TITLE, link=_IDEM_LINK) -> str:
        return _make_rss([{"title": title, "link": link, "pubDate": _PUB_DATE}])

    def _cycle(self, rss: str, *, match=None):
        """Run one press-release cycle with network, alert and atak stubbed.

        *match* optionally pins ``_match_article_to_incident`` to
        ``(incident_id, score)`` — used to prove the idempotency guard, not the
        matcher, is what prevents a duplicate.
        """
        def _fake_urlopen(req, timeout=None):
            resp = mock.MagicMock()
            resp.read.return_value = rss.encode()
            return resp

        def _send_dm(*args, **kwargs):
            self.alerts.append(args)

        patches = [
            mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen),
            mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                       return_value={"address": "600 6th St", "summary": "APD homicide"}),
            mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                       side_effect=lambda _su, _t, gnews_link, _k, _cid: gnews_link),
            mock.patch("modules.pollers.impl.apd_news.threading.Thread", _SyncThread),
            mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert", new=_send_dm),
        ]
        if match is not None:
            patches.append(
                mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                           return_value=match)
            )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return self.poller._poll_apd_press_releases(
            db_path=self.db_path,
            talk_base="",
            talk_user="u",
            talk_pass="p",
            talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
            google_cse_api_key="",
            google_cse_id="",
            pi_fetch_url="",
            pi_fetch_token="",
            geocode_fn=lambda addr: None,
            atak_post_fn=mock.MagicMock(),
        )

    def _db_state(self) -> tuple[int, int, list[str]]:
        conn = sqlite3.connect(self.db_path)
        try:
            incidents = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
            links = conn.execute("SELECT COUNT(*) FROM incident_articles").fetchone()[0]
            seen = [r[0] for r in conn.execute("SELECT url FROM apd_seen")]
        finally:
            conn.close()
        return incidents, links, seen

    def _insert_radio_incident(self) -> int:
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, ts_updated, itype, description, agencies, "
            "tgids, location, status) VALUES (?,?,?,?,?,?,?, 'active')",
            (time.time() - 1800, time.time() - 1800, "SHOOTING",
             "Shots fired on Congress Ave", '["AFD"]', "[]", "Congress Ave"),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()
        return inc_id

    @staticmethod
    def _failing_mark_seen():
        """A _mark_seen that fails on its first call, then behaves normally.

        The seen-marker write is the last thing a cycle does, so a failure there
        is the realistic post-insert fault: the incident, the article link, the
        seed entry and the alert are all already committed, yet the article
        stays unseen and the next cycle retries it.
        """
        real = sys.modules["modules.pollers.impl.apd_news"]._mark_seen
        state = {"calls": 0}

        def _mark_seen(db_path, urls):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return real(db_path, urls)

        return _mark_seen

    # -- regression: outcome committed, seen-marker write failed ----------

    def test_retry_after_seen_write_failure_does_not_duplicate_or_realert(self):
        rss = self._rss()
        mark_seen = self._failing_mark_seen()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", mark_seen):
            with self.assertRaises(RuntimeError):
                self._cycle(rss)

        # Everything was committed; only the seen marker was lost.
        self.assertEqual(self._db_state(), (1, 1, []))
        self.assertEqual([e["url"] for e in self._read_seed()], [_IDEM_LINK])
        self.assertEqual(len(self.alerts), 1)

        # The retry must recognise the recorded work and do nothing again.
        self._cycle(rss)

        self.assertEqual(self._db_state(), (1, 1, [_IDEM_LINK]),
                         "retry must not add an incident, a link or a second seen row")
        self.assertEqual([e["url"] for e in self._read_seed()], [_IDEM_LINK],
                         "the seed append must stay idempotent by article URL")
        self.assertEqual(len(self.alerts), 1, "retry must not re-send the DM alert")

    def test_repeated_retries_after_seen_write_failure_stay_idempotent(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                self._cycle(rss)
        self._cycle(rss)
        self._cycle(rss)

        self.assertEqual(self._db_state(), (1, 1, [_IDEM_LINK]))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self._read_seed()), 1)

    def test_matched_article_is_not_relinked_on_retry(self):
        """The matched branch stores its link too — a retry must not re-store it."""
        inc_id = self._insert_radio_incident()
        rss = self._rss(_IDEM_MATCH, _IDEM_MATCH_LINK)
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                # The matcher is pinned, so it "matches" again on the retry:
                # only the idempotency guard can prevent a second link row.
                self._cycle(rss, match=(inc_id, 9.0))
        self.assertEqual(self._db_state(), (1, 1, []))

        self._cycle(rss, match=(inc_id, 9.0))

        conn = sqlite3.connect(self.db_path)
        links = conn.execute(
            "SELECT incident_id FROM incident_articles WHERE url=?",
            (_IDEM_MATCH_LINK,),
        ).fetchall()
        conn.close()
        self.assertEqual(links, [(inc_id,)], "retry must not re-link the article")
        self.assertEqual(self._db_state()[0], 1)

    # -- regression: seed write failed after the insert --------------------

    def test_seed_failure_after_insert_leaves_no_duplicates_on_retry(self):
        rss = self._rss()
        os.unlink(self.seed_path)
        with self.assertRaises(HomicideSeedError):
            self._cycle(rss)

        # The incident and the link are committed; the seed append is not.
        self.assertEqual(self._db_state(), (1, 1, []))
        self.assertFalse(os.path.exists(self.seed_path),
                         "a failed append must not recreate the curated seed")

        # Operator restores the seed; the retry finishes the append only.
        self._write_seed([])
        self._cycle(rss)

        self.assertEqual(self._db_state(), (1, 1, [_IDEM_LINK]))
        self.assertEqual([e["url"] for e in self._read_seed()], [_IDEM_LINK],
                         "the interrupted seed append must complete exactly once")
        # Deliberate trade-off: the alert is never re-sent. The interrupted
        # cycle had not reached it, so responders see the incident (already
        # committed and visible on the public map) exactly once rather than
        # risking a duplicate alert for the same press release.
        self.assertEqual(self.alerts, [])

    # -- write-after-outcome is preserved for pre-insert failures ----------

    def test_pre_insert_failure_still_retries_from_scratch(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                        side_effect=RuntimeError("sqlite3.OperationalError: database is locked")):
            with self.assertRaises(APDNewsArticleError):
                self._cycle(rss)

        self.assertEqual(self._db_state(), (0, 0, []),
                         "nothing may be recorded before the insert")
        self.assertEqual(self.alerts, [])
        self.assertEqual(self._read_seed(), [])

        # The retry starts from scratch and completes the whole outcome once.
        self._cycle(rss)
        self.assertEqual(self._db_state(), (1, 1, [_IDEM_LINK]))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual([e["url"] for e in self._read_seed()], [_IDEM_LINK])


# ===========================================================================
# 17. _prior_article_work — the idempotency lookup
# ===========================================================================

class TestPriorArticleWork(unittest.TestCase):
    """Both durable markers an interrupted article leaves must be found."""

    def setUp(self):
        self.db_path = _tmp_db()
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))

    def _incident(self, article_url=None) -> int:
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO incidents (ts_start, itype, description, agencies, tgids, "
            "status, article_url) VALUES (?,?,?,?,?, 'active', ?)",
            (time.time(), "HOMICIDE", "[APD Press Release] x", '["APD"]', "[]", article_url),
        )
        conn.commit()
        inc_id = cur.lastrowid
        conn.close()
        return inc_id

    def _link(self, incident_id, url) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO incident_articles (incident_id, ts, headline, url, source) "
            "VALUES (?,?,?,?, 'apd_pr')",
            (incident_id, time.time(), "headline", url),
        )
        conn.commit()
        conn.close()

    def test_unknown_article_reports_no_prior_work(self):
        self.assertEqual(
            _prior_article_work(self.db_path, "https://kxan.com/unknown"), (False, 0)
        )

    def test_empty_url_reports_no_prior_work(self):
        self.assertEqual(_prior_article_work(self.db_path, ""), (False, 0))

    def test_recorded_link_is_found(self):
        inc_id = self._incident()
        self._link(inc_id, "https://kxan.com/linked")
        self.assertEqual(
            _prior_article_work(self.db_path, "https://kxan.com/linked"), (True, inc_id)
        )

    def test_incident_article_url_is_found_without_a_link_row(self):
        """An insert that committed but never stored the link is still found."""
        inc_id = self._incident(article_url="https://kxan.com/half_done")
        self.assertEqual(
            _prior_article_work(self.db_path, "https://kxan.com/half_done"), (True, inc_id)
        )

    def test_orphaned_link_row_still_counts_as_recorded(self):
        """A link row with no incident id must not be processed a second time."""
        self._link(None, "https://kxan.com/orphan")
        self.assertEqual(
            _prior_article_work(self.db_path, "https://kxan.com/orphan"), (True, 0)
        )


# ===========================================================================
# 18. apd_article_identity — the durable, RSS-link-keyed identity ledger
# ===========================================================================
# The idempotency guard used to be keyed on the *resolved* article URL, which is
# not stable: the source-RSS tier, the Google CSE tier and the Google News
# /articles/ fallback can each return a different URL on a later cycle (feed
# rotation, CSE reshuffle, a tier that has since started failing). A retry that
# resolved a different URL therefore missed its own prior work and inserted a
# second incident, a second article link, a second DM alert, a second Talk post
# and a second seed entry for one press release.
#
# The ledger is keyed on the stable RSS link (article['link']) and holds the
# association: the resolved URL the work was recorded with, the incident it
# produced, and the values its seed entry is keyed on. It is written *before*
# the first side effect; apd_seen keeps its own write-after-outcome contract, so
# a failure before the claim records nothing and the article is retried whole.

_LEDGER_TITLE = "APD Press Release: Homicide Investigation on 12th St"
_LEDGER_RSS_LINK = "https://news.google.com/rss/articles/LEDGER0001"
_LEDGER_URL_A = "https://www.kxan.com/news/local/ledger-1"
_LEDGER_URL_B = "https://www.kvue.com/news/local/ledger-1-via-cse"


class TestArticleIdentityLedger(unittest.TestCase):
    """The ledger primitives: one row per RSS link, written before effects."""

    def setUp(self):
        self.db_path = _tmp_db()
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        APDNewsPoller.ensure_schema(self.db_path)

    def _claim(self, **overrides):
        kwargs = {
            "rss_link": _LEDGER_RSS_LINK,
            "resolved_url": _LEDGER_URL_A,
            "source": "apd_pr",
            "itype": "HOMICIDE",
            "address": "600 6th St, Austin, TX",
            "lat": 30.26,
            "lon": -97.74,
            "ts": 1_800_000_000.0,
        }
        kwargs.update(overrides)
        return _claim_article_identity(self.db_path, **kwargs)

    # -- lookup -----------------------------------------------------------

    def test_unknown_link_has_no_identity(self):
        self.assertIsNone(_lookup_article_identity(self.db_path, "https://news.google.com/nope"))

    def test_empty_link_has_no_identity(self):
        self.assertIsNone(_lookup_article_identity(self.db_path, ""))

    def test_lookup_finds_the_claimed_row(self):
        self._claim()
        row = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertEqual(row["resolved_url"], _LEDGER_URL_A)
        self.assertEqual(row["itype"], "HOMICIDE")
        self.assertEqual(row["address"], "600 6th St, Austin, TX")
        self.assertEqual((row["lat"], row["lon"]), (30.26, -97.74))
        self.assertEqual(row["state"], "claimed")
        self.assertIsNone(row["incident_id"])

    # -- claim ------------------------------------------------------------

    def test_first_claim_is_reported_as_fresh(self):
        _row, claimed_now = self._claim()
        self.assertTrue(claimed_now)

    def test_second_claim_is_not_fresh_and_keeps_the_first_association(self):
        self._claim()
        row, claimed_now = self._claim(resolved_url=_LEDGER_URL_B, address="nowhere")
        self.assertFalse(claimed_now, "the second attempt is not the first")
        self.assertEqual(row["resolved_url"], _LEDGER_URL_A,
                         "a later resolver result must not rewrite the identity")
        self.assertEqual(row["address"], "600 6th St, Austin, TX")

    def test_claim_is_keyed_by_the_rss_link_not_the_resolved_url(self):
        """Two press releases may legitimately resolve to different URLs."""
        self._claim()
        other, claimed_now = self._claim(rss_link="https://news.google.com/rss/articles/OTHER")
        self.assertTrue(claimed_now, "a different RSS link is a different identity")
        self.assertEqual(other["rss_link"], "https://news.google.com/rss/articles/OTHER")

    # -- commit / recorded state ------------------------------------------

    def test_a_claim_alone_is_not_a_recorded_outcome(self):
        self._claim()
        self.assertFalse(_identity_is_recorded(_lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)))

    def test_commit_records_the_incident(self):
        self._claim()
        row = _commit_article_identity(self.db_path, _LEDGER_RSS_LINK, 42)
        self.assertEqual(row["incident_id"], 42)
        self.assertEqual(row["state"], "committed")
        self.assertTrue(_identity_is_recorded(row))
        self.assertEqual(
            _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)["incident_id"], 42
        )

    def test_commit_without_an_incident_still_counts_as_recorded(self):
        """An orphaned link row is a recorded outcome too, not work to redo."""
        self._claim()
        row = _commit_article_identity(self.db_path, _LEDGER_RSS_LINK, None)
        self.assertIsNone(row["incident_id"])
        self.assertEqual(row["state"], "committed")
        self.assertTrue(_identity_is_recorded(row))

    def test_recorded_predicate_is_false_for_no_row(self):
        self.assertFalse(_identity_is_recorded(None))

    def test_commit_keeps_the_recorded_url_and_values(self):
        self._claim()
        row = _commit_article_identity(self.db_path, _LEDGER_RSS_LINK, 7)
        self.assertEqual(row["resolved_url"], _LEDGER_URL_A)
        self.assertEqual(row["address"], "600 6th St, Austin, TX")


class TestIdentityLedgerMigrationSafety(_SeedSandboxTest):
    """The ledger is created on the poller's own path, without touching data."""

    def setUp(self):
        super().setUp()
        # _make_db is the pre-ledger schema: no apd_article_identity table.
        self.db_path = _tmp_db()
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))

    def _table_names(self) -> set:
        conn = sqlite3.connect(self.db_path)
        try:
            return {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()

    def _seed_legacy_rows(self) -> None:
        """Populate the pre-existing tables as an older deployment would have."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO incidents (ts_start, itype, description, agencies, tgids, "
                "location, status, article_url) "
                "VALUES (1.0, 'HOMICIDE', '[APD Press Release] legacy', '[\"APD\"]', "
                "'[]', '700 W 6th St', 'active', ?)", (_LEDGER_URL_A,))
            conn.execute(
                "INSERT INTO incident_articles (incident_id, ts, headline, url, source) "
                "VALUES (1, 1.0, 'legacy headline', ?, 'apd_pr')", (_LEDGER_URL_A,))
            conn.execute("INSERT INTO apd_seen (url, ts) VALUES (?, 1.0)",
                         ("https://news.google.com/rss/articles/LEGACY",))
            conn.commit()
        finally:
            conn.close()

    def _snapshot(self) -> dict:
        """Every row of the pre-existing tables, plus their column lists."""
        conn = sqlite3.connect(self.db_path)
        try:
            out = {}
            for table in ("incidents", "incident_articles", "apd_seen"):
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
                out[table] = (cols, rows)
            return out
        finally:
            conn.close()

    def test_ledger_is_absent_before_and_present_after_ensure_schema(self):
        self.assertNotIn("apd_article_identity", self._table_names())
        APDNewsPoller.ensure_schema(self.db_path)
        self.assertIn("apd_article_identity", self._table_names())

    def test_ensure_schema_creates_no_alter_and_loses_no_row(self):
        self._seed_legacy_rows()
        before = self._snapshot()
        self.assertTrue(before["incidents"][1], "the fixture must have rows to protect")
        APDNewsPoller.ensure_schema(self.db_path)
        self.assertEqual(self._snapshot(), before,
                         "an existing deployment's rows and columns must be untouched")

    def test_ensure_schema_is_idempotent(self):
        APDNewsPoller.ensure_schema(self.db_path)
        APDNewsPoller.ensure_schema(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            ddl = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='table' AND name='apd_article_identity'").fetchone()[0]
            idx = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='index' AND name='idx_apd_article_identity_incident'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((ddl, idx), (1, 1))

    def test_a_legacy_database_keeps_working_and_earns_the_ledger(self):
        """An article processed before the ledger existed is still deduped."""
        self._seed_legacy_rows()
        self._write_seed([])
        poller = APDNewsPoller()
        rss = _make_rss([{"title": _LEDGER_TITLE, "link": _LEDGER_RSS_LINK,
                          "pubDate": _PUB_DATE}])

        def _resolve(_su, _t, _gnews_link, _k, _cid):
            return _LEDGER_URL_A

        with mock.patch("urllib.request.urlopen",
                        return_value=mock.MagicMock(read=lambda: rss.encode())), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                        return_value={"address": "600 6th St", "summary": "APD homicide"}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=_resolve), \
             mock.patch("modules.pollers.impl.apd_news.threading.Thread", _SyncThread), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert",
                               new=mock.MagicMock()):
            poller._poll_apd_press_releases(
                db_path=self.db_path, talk_base="", talk_user="u", talk_pass="p",
                talk_rooms={"apd": "a", "incidents": "i"}, google_cse_api_key="",
                google_cse_id="", pi_fetch_url="", pi_fetch_token="",
                geocode_fn=lambda addr: None, atak_post_fn=mock.MagicMock(),
            )

        conn = sqlite3.connect(self.db_path)
        incidents = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        conn.close()
        self.assertEqual(incidents, 1, "the legacy article must not be inserted twice")
        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A])
        row = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertEqual(row["state"], "committed")
        self.assertEqual(row["incident_id"], 1)

    def test_the_runtime_ddl_matches_the_shipped_schema(self):
        """schema.sql (the normal schema path) and the poller must agree."""
        schema = (_ROOT / "schema.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS apd_article_identity", schema)
        self.assertIn("idx_apd_article_identity_incident", schema)

        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(schema)
            shipped = [(r[1], r[2], r[3], r[4]) for r in conn.execute(
                "PRAGMA table_info(apd_article_identity)")]
        finally:
            conn.close()
        self.assertEqual([c[0] for c in shipped], list(_IDENTITY_COLUMNS))

        # And the same shape as a database built by the poller itself.
        runtime = _tmp_db()
        self.addCleanup(lambda: os.path.exists(runtime) and os.unlink(runtime))
        APDNewsPoller.ensure_schema(runtime)
        conn = sqlite3.connect(runtime)
        try:
            built = [(r[1], r[2], r[3], r[4]) for r in conn.execute(
                "PRAGMA table_info(apd_article_identity)")]
        finally:
            conn.close()
        self.assertEqual(built, shipped)


class TestRetryWithADifferentResolvedUrl(_SeedSandboxTest):
    """A retry whose resolver returns a different URL must not duplicate work.

    Every assertion here is about the *stable* RSS link: the resolved URL is
    allowed to change between cycles, and none of the side effects may follow
    it.
    """

    def setUp(self):
        super().setUp()
        self.db_path = _tmp_db()
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self._write_seed([])
        self.alerts: list[tuple] = []
        self.talks: list[str] = []

    def _rss(self, title=_LEDGER_TITLE, link=_LEDGER_RSS_LINK) -> str:
        return _make_rss([{"title": title, "link": link, "pubDate": _PUB_DATE}])

    def _cycle(self, rss: str, *, resolved_url: str):
        """Run one press-release cycle resolving every article to *resolved_url*.

        A fresh APDNewsPoller per cycle, so nothing is carried over in instance
        state — only the database survives, which is the point of the ledger.
        """
        def _fake_urlopen(req, timeout=None):
            return mock.MagicMock(read=lambda: rss.encode())

        def _send_dm(*args, **kwargs):
            self.alerts.append(args)

        def _post_to_talk(message, room_tokens, *_a, **_kw):
            self.talks.append(message)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                        return_value={"address": "600 6th St", "summary": "APD homicide"}), \
             mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        return_value=resolved_url), \
             mock.patch("modules.pollers.impl.apd_news._post_to_talk",
                        side_effect=_post_to_talk), \
             mock.patch("modules.pollers.impl.apd_news.threading.Thread", _SyncThread), \
             mock.patch.object(sys.modules["modules.pollers"], "send_dm_alert", new=_send_dm):
            return APDNewsPoller()._poll_apd_press_releases(
                db_path=self.db_path, talk_base="", talk_user="u", talk_pass="p",
                talk_rooms={"apd": "room_apd", "incidents": "room_inc"},
                google_cse_api_key="", google_cse_id="", pi_fetch_url="",
                pi_fetch_token="", geocode_fn=lambda addr: None,
                atak_post_fn=mock.MagicMock(),
            )

    def _counts(self) -> tuple:
        conn = sqlite3.connect(self.db_path)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM incident_articles").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM apd_article_identity").fetchone()[0],
            )
        finally:
            conn.close()

    def _failing_mark_seen(self):
        """A _mark_seen that fails once, so the article stays unseen."""
        real = sys.modules["modules.pollers.impl.apd_news"]._mark_seen
        state = {"calls": 0}

        def _mark_seen(db_path, urls):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return real(db_path, urls)

        return _mark_seen

    # -- the finding ------------------------------------------------------

    def test_changed_resolved_url_on_retry_creates_no_duplicates(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        self.assertEqual(self._counts(), (1, 1, 1))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.talks), 1)

        # The retry resolves to a *different* URL — the exact case the old
        # resolved-URL guard missed.
        self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual(self._counts(), (1, 1, 1),
                         "a changed resolved URL must not add an incident, link or identity")
        self.assertEqual(len(self.alerts), 1, "the DM alert must not be re-sent")
        self.assertEqual(len(self.talks), 1, "the Talk post must not be repeated")
        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A],
                         "the seed entry stays keyed on the URL the incident recorded")
        row = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertEqual(row["resolved_url"], _LEDGER_URL_A)
        self.assertEqual(row["state"], "committed")

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT article_url FROM incidents").fetchall(),
                [(_LEDGER_URL_A,)])
        finally:
            conn.close()

    def test_repeated_retries_with_moving_urls_stay_idempotent(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)
        self._cycle(rss, resolved_url=_LEDGER_URL_B)
        self._cycle(rss, resolved_url="https://www.kxan.com/news/local/ledger-1-third-try")

        self.assertEqual(self._counts(), (1, 1, 1))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.talks), 1)
        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A])

    def test_interrupted_seed_append_completes_with_the_recorded_url(self):
        """A changed resolver must not fork the seed entry either."""
        rss = self._rss()
        os.unlink(self.seed_path)
        with self.assertRaises(HomicideSeedError):
            self._cycle(rss, resolved_url=_LEDGER_URL_A)
        self.assertEqual(self._counts()[:2], (1, 1))

        self._write_seed([])
        self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A],
                         "the interrupted append completes under the recorded URL")
        self.assertEqual(self._counts(), (1, 1, 1))

    def test_recorded_article_needs_no_resolver_at_all(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        # Any network attempt on a fully recorded article is a bug: the ledger
        # is keyed by the stable RSS link, which the feed already gave us.
        with mock.patch("modules.pollers.impl.apd_news._resolve_article_url",
                        side_effect=AssertionError("resolver must not be called")), \
             mock.patch("modules.pollers.impl.apd_news._apd_fetch_article",
                        side_effect=AssertionError("article must not be fetched")):
            self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual(self._counts(), (1, 1, 1))

    def test_crash_between_the_link_insert_and_the_ledger_commit_is_adopted(self):
        """The one remaining window: inserted, but the outcome not yet committed."""
        rss = self._rss()
        real_commit = sys.modules["modules.pollers.impl.apd_news"]._commit_article_identity
        state = {"calls": 0}

        def _commit(db_path, rss_link, incident_id):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return real_commit(db_path, rss_link, incident_id)

        with mock.patch("modules.pollers.impl.apd_news._commit_article_identity",
                        side_effect=_commit):
            with self.assertRaises(APDNewsArticleError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        self.assertEqual(self._counts(), (1, 1, 1), "inserted, claimed, not yet committed")
        self.assertFalse(_identity_is_recorded(
            _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)))
        self.assertEqual(self.alerts, [])

        # The retry resolves elsewhere; the claimed row must be adopted.
        self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual(self._counts(), (1, 1, 1),
                         "the interrupted insert must be adopted, not repeated")
        row = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertEqual(row["state"], "committed")
        self.assertEqual(row["incident_id"], 1)
        self.assertEqual(row["resolved_url"], _LEDGER_URL_A)
        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A])
        self.assertEqual(self.alerts, [], "an adopted insert never re-alerts")

    def test_pre_insert_failure_leaves_a_claim_but_no_outcome(self):
        """write-after-outcome: nothing durable is created before the first effect.

        The claim itself is written before the insert (that is the point of the
        ledger), but it records no incident, no link and no alert, and the
        article is *not* in apd_seen — so the next cycle still processes it
        whole, from the matcher onwards.
        """
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                        side_effect=RuntimeError("sqlite3.OperationalError: database is locked")):
            with self.assertRaises(APDNewsArticleError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        claimed = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertFalse(_identity_is_recorded(claimed),
                         "a claim is not an outcome")
        self.assertEqual(self._counts()[:2], (0, 0), "no incident, no link")
        self.assertEqual(self.alerts, [])
        self.assertEqual(self._read_seed(), [])
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT url FROM apd_seen").fetchall(), [],
                             "a failed article must stay unseen")
        finally:
            conn.close()

        self._cycle(rss, resolved_url=_LEDGER_URL_A)

        self.assertEqual(self._counts(), (1, 1, 1))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual([e["url"] for e in self._read_seed()], [_LEDGER_URL_A])

    def test_claimed_but_uninserted_article_is_finished_with_the_recorded_url(self):
        """A claim that never reached its insert is completed, not re-resolved.

        The failure is the matcher — after the claim, before any insert.
        """
        rss = self._rss()
        state = {"calls": 0}
        real_match = sys.modules["modules.pollers.impl.apd_news"]._match_article_to_incident

        def _match(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return real_match(*args, **kwargs)

        with mock.patch("modules.pollers.impl.apd_news._match_article_to_incident",
                        side_effect=_match):
            with self.assertRaises(APDNewsArticleError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        claimed = _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)
        self.assertFalse(_identity_is_recorded(claimed))
        self.assertEqual(claimed["resolved_url"], _LEDGER_URL_A)
        self.assertEqual(self._counts()[:2], (0, 0))

        self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual(self._counts(), (1, 1, 1))
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT article_url FROM incidents").fetchall(),
                [(_LEDGER_URL_A,)],
                "the finished insert must use the URL the claim recorded")
        finally:
            conn.close()

    def test_insert_without_a_link_row_is_adopted_not_repeated(self):
        """A recorded incident is a recorded outcome, link row or not.

        Documents the deliberate limit of the recovery path (unchanged from
        ``_prior_article_work``): a crash between the incident insert and the
        link insert is adopted, so the incident is never duplicated, but the
        missing link row is not backfilled.
        """
        rss = self._rss()
        state = {"calls": 0}
        real_store = sys.modules["modules.pollers.impl.apd_news"]._store_article_link

        def _store(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("sqlite3.OperationalError: database is locked")
            return real_store(*args, **kwargs)

        with mock.patch("modules.pollers.impl.apd_news._store_article_link",
                        side_effect=_store):
            with self.assertRaises(APDNewsArticleError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)

        self.assertEqual(self._counts()[:2], (1, 0))

        self._cycle(rss, resolved_url=_LEDGER_URL_B)

        self.assertEqual(self._counts()[0], 1, "the inserted incident must not be repeated")
        self.assertTrue(_identity_is_recorded(
            _lookup_article_identity(self.db_path, _LEDGER_RSS_LINK)))

    def test_the_ledger_survives_a_restart(self):
        rss = self._rss()
        with mock.patch("modules.pollers.impl.apd_news._mark_seen", self._failing_mark_seen()):
            with self.assertRaises(RuntimeError):
                self._cycle(rss, resolved_url=_LEDGER_URL_A)
        # A brand new poller object == a restarted process.
        self._cycle(rss, resolved_url=_LEDGER_URL_B)
        self.assertEqual(self._counts(), (1, 1, 1))
        self.assertEqual(len(self.alerts), 1)


class TestRecordedSeedResume(_SeedSandboxTest):
    """_resume_recorded_seed_append finishes one entry, from the ledger alone."""

    def setUp(self):
        super().setUp()
        self._write_seed([])
        self.db_path = _tmp_db()
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        APDNewsPoller.ensure_schema(self.db_path)
        self.article = {"title": f"{_LEDGER_TITLE} - KXAN", "link": _LEDGER_RSS_LINK,
                        "pub_ts": 1_800_000_000.0}

    def _record(self, **overrides):
        kwargs = {
            "rss_link": _LEDGER_RSS_LINK,
            "resolved_url": _LEDGER_URL_A,
            "source": "apd_pr",
            "itype": "HOMICIDE",
            "address": "600 6th St, Austin, TX",
            "lat": 30.26,
            "lon": -97.74,
            "ts": self.article["pub_ts"],
        }
        kwargs.update(overrides)
        _claim_article_identity(self.db_path, **kwargs)
        return _commit_article_identity(self.db_path, _LEDGER_RSS_LINK, 11)

    def test_homicide_append_uses_the_recorded_values(self):
        row = self._record()
        _resume_recorded_seed_append(row, self.article)
        entry = self._read_seed()[0]
        self.assertEqual(entry["url"], _LEDGER_URL_A)
        self.assertEqual(entry["address"], "600 6th St, Austin, TX")
        self.assertEqual((entry["lat"], entry["lon"]), (30.26, -97.74))
        self.assertEqual(entry["n"], 1)
        self.assertEqual(entry["summary"], _LEDGER_TITLE)

    def test_repeating_the_resume_adds_one_entry(self):
        row = self._record()
        _resume_recorded_seed_append(row, self.article)
        _resume_recorded_seed_append(row, self.article)
        self.assertEqual(len(self._read_seed()), 1)

    def test_a_non_homicide_article_writes_nothing(self):
        row = self._record(itype="SHOOTING")
        _resume_recorded_seed_append(row, self.article)
        self.assertEqual(self._read_seed(), [])

    def test_a_record_without_a_url_writes_nothing(self):
        row = self._record(resolved_url="")
        _resume_recorded_seed_append(row, self.article)
        self.assertEqual(self._read_seed(), [])


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    unittest.main(verbosity=2)
