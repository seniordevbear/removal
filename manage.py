# manage.py — orchestrator for the PrivacyDuck removal pipeline.
#
# Spawns 5 worker threads:
#   0 — process_groups()              kind=0 (scan) + kind=3 (google_scan)
#   1 — placeholder (no-op)           kept for back-compat with executor.map
#   2 — process_groups_removal()      kind=1 (removal)
#   3 — process_groups_face_removal() kind=4 (face removal)
#   4 — socketio.run()                Flask + Socket.IO server (blocking)
#
# Lifecycle invariants this rewrite enforces:
#   - Every MySQL connection acquired in a loop iteration is closed in a
#     try/finally. The previous version closed conns only on the happy
#     path; any exception inside the loop body leaked them, which after
#     ~hours of uptime exhausted the DO managed-MySQL connection budget.
#   - Cursors are explicitly closed (mysql-connector-python tracks cursors
#     per connection; orphaning them eats memory).
#   - All UPDATE statements use parameter substitution. Values come from the
#     DB so this isn't an injection risk per se, but it makes the queries
#     resilient against weird unicode in target_domain and gives prepared
#     statements a chance to cache.
#   - last_removal_processed_at is a bounded dict (~OrderedDict-as-LRU). The
#     old plain dict grew unbounded — one entry per user_id ever seen, never
#     evicted, costing real memory on the long-running process.
#   - upload_file_to_server has a request timeout, status-code check, and
#     stops trying to .json()-parse responses that aren't JSON.
#   - ModuleMissing from the dispatcher is caught distinctly and the row is
#     marked step=4 ("not implemented") instead of step=3 ("failed"), which
#     keeps the 376K unimplemented scan rows from polluting the failure
#     dashboards.
#
# step values used (results.step is an int, no enum constraint in the table):
#   0  queued
#   1  in_flight (claimed by a worker)
#   2  done
#   3  failed (broker module ran but errored)
#   4  not_implemented (no sites/<domain>.py file — informational, won't retry)
#   5  skipped_missing_pii (user record was incomplete; user must fix profile)
import os
import re
import sys
import time
import json
import logging
import threading
import contextlib
import concurrent.futures
import warnings

# The legacy broker scripts are full of Windows paths in plain strings
# ("\\PeekyouCom_..."), which Python 3.12 reports as SyntaxWarning on
# first import — ~300 harmless lines of noise in the log. Filter ONLY
# that specific message; real warnings still surface.
warnings.filterwarnings("ignore", category=SyntaxWarning,
                        message="invalid escape sequence")
from collections import OrderedDict

import mysql.connector
import requests
from flask import Flask, request
from flask_socketio import SocketIO, join_room

# 70 broker scripts call ChromiumOptions.add_extension("adblock"/"extension")
# at RUN time. After the server rebuild the adblock folder (378MB, not in
# git) was missing, and every one of those scripts crashed with
# FileNotFoundError before the browser even launched. An ad-blocker is an
# optimization, not a requirement — so patch add_extension to skip a missing
# folder (chainably) instead of killing the removal.
from DrissionPage import ChromiumOptions as _CO
_orig_add_extension = _CO.add_extension

def _safe_add_extension(self, path, *a, **kw):
    if not os.path.exists(path):
        log.warning("extension folder missing, running without it: %s", path)
        return self  # keep .add_extension(...) chains working
    return _orig_add_extension(self, path, *a, **kw)

_CO.add_extension = _safe_add_extension

from __scan import scan as scan_dispatch, ModuleMissing as ScanModuleMissing
from __scanGoogle import google_scan as google_scan_dispatch, ModuleMissing as GoogleScanModuleMissing
from __removal import (
    removal as removal_dispatch,
    ModuleMissing as RemovalModuleMissing,
    IncompletePII,
)
# --- .env, before any lib import -------------------------------------------
# 2026-11-09: this used to run at line 494, four hundred lines after
# `from lib.broker_helpers import ...` on line 86. broker_helpers reads
# CCPA_TOTAL_PER_DAY at import time, so the value was fixed before the file
# that sets it had been read: the cap sat on its 50 default no matter what
# .env said, and setting it to 150 changed nothing for days while the daily
# removals stayed at exactly 50, 52, 51. Any module-level os.getenv in a lib
# had the same problem. Loading here fixes all of them at once.
def _load_env_file(env_path):
    """KEY=value lines, # comments skipped, a real environment variable wins."""
    if not os.path.exists(env_path):
        return False
    with open(env_path, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'").strip('"')
            if key and key not in os.environ:
                os.environ[key] = value
    return True


_load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from lib.broker_helpers import (
    CCPA_TOTAL_PER_DAY,
    CCPADailyLimitReached,
    ccpa_global_quota_reached,
    direct_send_quota_reached,
    _US_STATE_FULL,
)
from __face_removal import face_removal
from lib.automation_delay import enable_automation_delays

# Logs go BOTH to the console and to logs/removal.log. The console alone was
# useless for postmortems: closing the window (or an RDP session ending) threw
# the history away, which is why the July outage had no trail to read.
# Rotation caps disk use at ~50MB — this machine already died once from an
# unbounded directory, so nothing here may grow forever.
# Where: PD_LOG_DIR if set, else <this dir>/logs. Two files, both rotated:
#   removal.log          size-rotated (10MB x 4) — the running tail
#   removal-YYYY-MM-DD.log  one file per calendar day, kept 14 days
# The per-day file exists because after a restart the size-rotated
# removal.log.1 looked like "today's log" but was the previous run's tail,
# and the new run had only written a few KB to removal.log (2026-09-21).
# With daily files, "what happened on the 20th" is always one file.
_LOG_DIR = os.getenv("PD_LOG_DIR", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs")
_ORIG_STDERR = sys.stderr   # the real console; error paths below must never go through the tee

# 2026-10-16: the whole process froze at 01:50 UTC - every loop silent, no
# DB connections, one row claimed and never settled, and the watchdog did
# not fire. Reconstructed cause: a file handler's emit() failed (on Windows
# a rollover rename fails whenever another program holds removal.log open),
# logging's default handleError() wrote the traceback to sys.stderr, which
# by then was the tee below, which logged it back into the same handler,
# which failed again... the tee's non-reentrant lock then deadlocked that
# thread, and every other thread blocked on the handler lock at its next
# log call - including the watchdog, whose log.critical() came before its
# os._exit(). Four changes, each sufficient on its own:
#   - rollover failures are swallowed and logging continues in the open file
#   - logging.raiseExceptions = False (the documented production setting)
#   - handleError writes to the ORIGINAL stderr, never the tee
#   - the tee's lock is re-entrant and it never re-logs its own error path
logging.raiseExceptions = False
import logging.handlers as _lh


class _SafeRotatingFileHandler(_lh.RotatingFileHandler):
    def doRollover(self):
        try:
            super().doRollover()
        except OSError as e:
            try:
                _ORIG_STDERR.write("WARNING: log rollover failed (%s); continuing in the current file\n" % e)
            except Exception:
                pass
            if self.stream is None:
                try:
                    self.stream = self._open()
                except OSError:
                    pass

    def handleError(self, record):
        try:
            _ORIG_STDERR.write("WARNING: log write failed for a record\n")
        except Exception:
            pass


class _SafeTimedRotatingFileHandler(_lh.TimedRotatingFileHandler):
    def doRollover(self):
        try:
            super().doRollover()
        except OSError as e:
            try:
                _ORIG_STDERR.write("WARNING: daily log rollover failed (%s); continuing in the current file\n" % e)
            except Exception:
                pass
            if self.stream is None:
                try:
                    self.stream = self._open()
                except OSError:
                    pass

    def handleError(self, record):
        try:
            _ORIG_STDERR.write("WARNING: daily log write failed for a record\n")
        except Exception:
            pass


_log_handlers = [logging.StreamHandler(sys.stderr)]
try:
    os.makedirs(_LOG_DIR, exist_ok=True)
    _log_handlers.append(_SafeRotatingFileHandler(
        os.path.join(_LOG_DIR, "removal.log"),
        maxBytes=10 * 1024 * 1024, backupCount=4, encoding="utf-8"))
    _daily = _SafeTimedRotatingFileHandler(
        os.path.join(_LOG_DIR, "removal-daily.log"),
        when="midnight", backupCount=14, encoding="utf-8", utc=False)
    _daily.suffix = "%Y-%m-%d.log"
    _log_handlers.append(_daily)
except OSError as _e:
    print("WARNING: file logging unavailable: %s" % _e, file=sys.stderr)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
    handlers=_log_handlers,
)
logging.getLogger("socketio").setLevel(logging.ERROR)
logging.getLogger("engineio").setLevel(logging.ERROR)
log = logging.getLogger("pd.removal")
log.info("log files: %s (removal.log size-rotated; removal-daily.log.YYYY-MM-DD.log per day)", _LOG_DIR)

# ----- environment patches (2026-09-18 log review: 2,340 failures / 85
# successes in six days, 70% ElementNotFoundError spread evenly over ~110
# unrelated brokers whose forms were verified unchanged) -------------------
#
# 1. PyAutoGUI's fail-safe aborts the run whenever the mouse sits in a screen
#    corner — which on an unattended RDP box is exactly where it parks after a
#    session drop (12 crashes every day at ~10:00, like clockwork). It exists
#    to let a human rescue a runaway script; there is no human here.
try:
    import pyautogui as _pyautogui
    _pyautogui.FAILSAFE = False
except Exception as _e:  # pyautogui is optional on non-desktop hosts
    log.warning("pyautogui fail-safe not disabled: %s", _e)

# 1b. A broker whose site is simply gone looked exactly like a broken script.
#    Chrome renders its own error page, the first page.ele() finds nothing,
#    and the row was recorded as "ElementNotFoundError: No element found."
#    Checked 19-20 Oct against 8.8.8.8 and 1.1.1.1 as well as the VPS:
#      clustrmaps.com   -> A 127.0.0.1 everywhere (owner pointed it at
#                          localhost; the site is deliberately dark)
#      contacts411.com  -> no A record anywhere
#      nuwber.com       -> no A record anywhere
#    Between them that is roughly 264 of the 854 element-not-found failures
#    in the 17-19 Oct logs, every one of them blamed on a selector.
#    ChromiumPage.get() now looks at what actually loaded and raises
#    SiteUnreachable, so the reason on the row names the site rather than a
#    field. Same guard as the other patches: if the installed
#    DrissionPage's get() does not look as expected, the patch stands down.


class SiteUnreachable(RuntimeError):
    """The browser never reached the broker: DNS failure, refused
    connection, or Chrome's own error page."""


_CHROME_ERROR_MARKERS = (
    "ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_TIMED_OUT",
    "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_ADDRESS_UNREACHABLE",
    "ERR_NAME_RESOLUTION_FAILED", "ERR_INTERNET_DISCONNECTED",
    "ERR_SSL_PROTOCOL_ERROR", "ERR_CERT_COMMON_NAME_INVALID",
    "ERR_EMPTY_RESPONSE", "ERR_TOO_MANY_REDIRECTS",
    "DNS_PROBE_FINISHED_NXDOMAIN", "DNS_PROBE_FINISHED_NO_INTERNET",
)


def _page_load_failure(page):
    """Return the Chrome error code if the tab is showing an error page.

    Deliberately narrow: the markers only appear on Chrome's interstitial,
    and the check also requires the page to be small and form-free so a
    broker page that merely MENTIONS one of these strings is not mistaken
    for a failure."""
    try:
        html = page.html or ""
    except Exception:
        return None
    if len(html) > 250000:
        return None
    for marker in _CHROME_ERROR_MARKERS:
        if marker in html:
            try:
                if page.ele("tag:form", timeout=0.2):
                    return None          # a real page that mentions the code
            except Exception:
                pass
            return marker
    return None


class BrowserLaunchTimeout(Exception):
    """Chrome did not start in time. A machine fault, not a broker result:
    the row goes back to the queue untouched (see _process_removal_row)."""


try:
    import inspect as _inspect_get
    from DrissionPage import ChromiumPage as _CPG
    _orig_cp_get = _CPG.get
    if "url" not in _inspect_get.signature(_orig_cp_get).parameters:
        raise RuntimeError("ChromiumPage.get has no 'url' parameter")

    def _cp_get_checked(self, url, *a, **kw):
        result = _orig_cp_get(self, url, *a, **kw)
        try:
            err = _page_load_failure(self)
        except Exception:
            err = None
        if err:
            raise SiteUnreachable("%s did not load: %s" % (url, err))
        return result

    _CPG.get = _cp_get_checked
    log.info("browser navigation now reports an unreachable site as SiteUnreachable")
except Exception as _e:
    log.warning("page-load check not installed (%s); a dead site will still "
                "look like a missing element", _e)


# 2. Every element lookup waited DrissionPage's default 10s. Pages that load
#    slowly through the proxy (privacy.deepsync.com still had id=first_name
#    when checked, yet 66 rows "could not find" it) blew that budget, so the
#    first field lookup of most forms failed identically across the fleet.
#    Sites build their own ChromiumPage, so the default is raised here for
#    all of them; a site passing an explicit timeout keeps it. Guarded: if
#    the installed DrissionPage's constructor differs, the patch stands down.
try:
    import inspect as _inspect
    from DrissionPage import ChromiumPage as _CP
    _orig_cp_init = _CP.__init__
    _PD_ELE_TIMEOUT = float(os.getenv("PD_ELEMENT_TIMEOUT", "20"))
    _PD_LAUNCH_TIMEOUT = float(os.getenv("PD_BROWSER_LAUNCH_TIMEOUT", "120"))
    # Only patch if this DrissionPage's constructor really takes `timeout`
    # (4.1.0.18: ChromiumPage(addr_or_opts=None, tab_id=None, timeout=None)).
    # Injecting an unknown kwarg would break EVERY browser launch, so verify
    # rather than assume.
    if "timeout" not in _inspect.signature(_orig_cp_init).parameters:
        raise RuntimeError("ChromiumPage.__init__ has no 'timeout' parameter")

    def _cp_init_with_timeout(self, *a, **kw):
        if "timeout" not in kw and len(a) < 3:
            kw["timeout"] = _PD_ELE_TIMEOUT
        # The `timeout` above is DrissionPage's ELEMENT timeout. It does
        # nothing for the launch, and _orig_cp_init blocks forever when
        # Chrome never answers on its debug port - a leftover browser holding
        # the profile, an exhausted machine, a wedged chromedriver. Five of
        # the eight stall dumps on 30 Nov / 1 Dec had every worker parked on
        # exactly this line across unrelated brokers, which is a machine
        # fault, not a broker fault. capture_forms.py already guards its own
        # launch at 120 s; the same guard belongs here, where 649 scripts
        # build their page. The thread still initialises THIS object, so a
        # launch that eventually succeeds is not wasted - it is just no
        # longer allowed to hold a worker slot while it tries.
        box = {}

        def _go():
            try:
                _orig_cp_init(self, *a, **kw)
                box["ok"] = True
            except BaseException as e:            # noqa: BLE001 - re-raised below
                box["err"] = e

        t = threading.Thread(target=_go, daemon=True, name="chrome-launch")
        t.start()
        t.join(_PD_LAUNCH_TIMEOUT)
        if t.is_alive():
            raise BrowserLaunchTimeout(
                "Chrome did not start within %.0fs" % _PD_LAUNCH_TIMEOUT)
        if "err" in box:
            raise box["err"]

    _CP.__init__ = _cp_init_with_timeout
    log.info("DrissionPage element timeout default raised to %ss", _PD_ELE_TIMEOUT)
except Exception as _e:
    log.warning("DrissionPage timeout patch skipped (default 10s stays): %s", _e)


# 2. Bound how long a captcha solve may hold a worker.
#    twocaptcha's own defaults are defaultTimeout=120 and recaptchaTimeout=600
#    — ten minutes for a single reCAPTCHA — and 122 broker scripts build their
#    own TwoCaptcha(key) rather than going through lib.captcha, so setting it
#    in one place would miss nearly all of them. Two or three solves at the
#    stock ceiling is most of the 30-minute worker budget, which is how a
#    worker ends up "stuck" without anything actually being wrong.
#    Patching the class covers every construction, however the script does it.
#    Same guard as above: if the installed client takes different kwargs, the
#    patch stands down rather than breaking every solve.
try:
    import inspect as _inspect2
    from twocaptcha import TwoCaptcha as _TC
    _orig_tc_init = _TC.__init__
    _TC_PARAMS = _inspect2.signature(_orig_tc_init).parameters
    _TC_KEY_ENV = "TWOCAPTCHA_API_KEY"
    _TC_DEFAULTS = {
        "defaultTimeout": float(os.getenv("CAPTCHA_TIMEOUT", "120")),
        "recaptchaTimeout": float(os.getenv("CAPTCHA_RECAPTCHA_TIMEOUT", "180")),
        "pollingInterval": float(os.getenv("CAPTCHA_POLL_INTERVAL", "5")),
    }
    _TC_APPLY = {k: v for k, v in _TC_DEFAULTS.items()
                 if k in _TC_PARAMS or any(p.kind == p.VAR_KEYWORD for p in _TC_PARAMS.values())}
    if not _TC_APPLY:
        raise RuntimeError("TwoCaptcha.__init__ takes none of the timeout kwargs")

    # The same 122 scripts also read the key themselves, almost all as
    #     os.getenv("TWOCAPTCHA_API_KEY", "")
    # so an unset variable hands TwoCaptcha an empty string. The client sends
    # it anyway and 2captcha answers ERROR_WRONG_USER_KEY, which from the
    # outside is indistinguishable from the solver being down - and when it
    # happens at startup it happens to all 122 at once. lib.captcha raises a
    # named error instead; patching it in here means a script does not have to
    # be migrated to benefit. A key that was passed explicitly is never
    # second-guessed.
    _TC_FIRST_PARAM = next((n for n in list(_TC_PARAMS)[1:]), None)
    _tc_key_warned = []

    def _tc_key_or_env(a, kw):
        """The key this construction would use, repaired from the env if blank."""
        if _TC_FIRST_PARAM != "apiKey":
            return a, kw          # unfamiliar client: change nothing
        passed = a[0] if a else kw.get("apiKey")
        if str(passed or "").strip():
            return a, kw
        from lib.captcha import get_api_key   # raises if genuinely unset
        key = get_api_key()
        if not _tc_key_warned:
            _tc_key_warned.append(True)
            log.warning("a broker built TwoCaptcha() with no key; using %s "
                        "from the environment", _TC_KEY_ENV)
        if a:
            return (key,) + tuple(a[1:]), kw
        kw["apiKey"] = key
        return a, kw

    def _tc_init_with_timeouts(self, *a, **kw):
        for _k, _v in _TC_APPLY.items():
            kw.setdefault(_k, _v)
        a, kw = _tc_key_or_env(a, kw)
        _orig_tc_init(self, *a, **kw)

    _TC.__init__ = _tc_init_with_timeouts

    # hCaptcha is slower than the image captchas defaultTimeout was sized for,
    # and the client does not give it the longer reCAPTCHA ceiling, so it ran
    # against the 120s default and lost: truepeoplesearchcom timed out fifteen
    # times on 12 Oct, every one at "timeout 120.0 exceeded", while ordinary
    # solves that night came back in eleven seconds. Raising defaultTimeout for
    # everything would hold workers on doomed image solves too, so the longer
    # ceiling is given to hCaptcha alone. Done by raising the attribute around
    # the call rather than passing a kwarg, so it does not depend on what
    # solve() happens to accept in the installed version.
    _HC_TIMEOUT = float(os.getenv("CAPTCHA_HCAPTCHA_TIMEOUT", "240"))
    # Only wrap when solve() really accepts a timeout argument to forward.
    _TC_SOLVE_TAKES_TIMEOUT = (
        hasattr(_TC, "solve")
        and "timeout" in _inspect2.signature(_TC.solve).parameters
    )
    if hasattr(_TC, "hcaptcha") and _TC_SOLVE_TAKES_TIMEOUT:
        _orig_hcaptcha = _TC.hcaptcha

        def _hcaptcha_with_longer_ceiling(self, *a, **kw):
            # 2026-12-07: this used to raise self.defaultTimeout around the
            # call. 2captcha-python 1.5.1 stores that value as
            # self.default_timeout - snake_case - so the getattr returned
            # None, the guard never fired, and the assignment created an
            # attribute nothing reads. The 240 s ceiling had therefore never
            # once applied: every hCaptcha ran at the stock 120 s, which is
            # exactly what this patch was written to prevent. 35 of the 42
            # solve timeouts in the 4-7 Dec logs are hCaptcha at "timeout
            # 120.0 exceeded".
            #
            # solve() takes the ceiling as an ordinary argument
            # (timeout = float(timeout or self.default_timeout)) and
            # hcaptcha() forwards **kwargs straight to it, so passing the
            # value cannot be defeated by an attribute rename later.
            kw.setdefault("timeout", _HC_TIMEOUT)
            return _orig_hcaptcha(self, *a, **kw)

        _TC.hcaptcha = _hcaptcha_with_longer_ceiling

    # NOT added to _TC_APPLY. 2026-10-13 put "hcaptchaTimeout" in there for the
    # log line, forgetting that _tc_init_with_timeouts injects every key of
    # _TC_APPLY into TwoCaptcha.__init__ - which does not take it. Every
    # construction then raised "TypeError: TwoCaptcha.__init__() got an
    # unexpected keyword argument", so every broker that solves a captcha
    # failed before opening the page: 11 of the 22 failures on the afternoon
    # of 14 Oct. The ceiling lives in _HC_TIMEOUT alone.
    log.info("captcha solve ceiling: %s (hcaptcha %.0fs, passed as an argument: %s)",
             _TC_APPLY, _HC_TIMEOUT, _TC_SOLVE_TAKES_TIMEOUT)
except Exception as _e:
    log.warning("twocaptcha timeout patch skipped (stock 600s reCAPTCHA ceiling stays): %s", _e)



# ----- mirror print()/traceback output into the log file --------------------
#
# The 400 broker scripts narrate via print(), and __removal.py writes
# tracebacks with traceback.print_exc() — none of which goes through logging,
# so the log file was a fraction of what the console showed. This tee wraps
# sys.stdout/sys.stderr: every write still reaches the real console
# unchanged, and each completed line is ALSO handed to a file-only logger.
#
# No recursion: the console StreamHandler above captured the ORIGINAL
# sys.stderr object before this swap, and the "pd.console" logger propagates
# to nothing — it owns only the file handler.
_file_only = logging.getLogger("pd.console")
_file_only.propagate = False
_file_only.setLevel(logging.INFO)
for _h in _log_handlers[1:]:          # the RotatingFileHandler(s), if any
    _file_only.addHandler(_h)


class _TeeToLog:
    _local = threading.local()

    def __init__(self, orig, tag):
        self._orig = orig
        self._tag = tag
        self._buf = ""
        self._lock = threading.RLock()   # re-entrant: logging may write back here on the same thread

    def write(self, text):
        try:
            self._orig.write(text)
        except Exception:
            pass
        if not _file_only.handlers:
            return
        # A write that happens INSIDE our own _file_only.info() call is
        # logging reporting an error back to stderr. The line is already on
        # the console; re-logging it is the recursion that froze the
        # process on 16 Oct.
        if getattr(self._local, "busy", False):
            return
        with self._lock:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    self._local.busy = True
                    try:
                        _file_only.info("[%s] %s", self._tag, line.rstrip())
                    except Exception:
                        pass
                    finally:
                        self._local.busy = False

    def flush(self):
        try:
            self._orig.flush()
        except Exception:
            pass

    def __getattr__(self, name):      # isatty, encoding, fileno, ...
        return getattr(self._orig, name)


if len(_log_handlers) > 1:            # only when file logging is up
    sys.stdout = _TeeToLog(sys.stdout, "out")
    sys.stderr = _TeeToLog(sys.stderr, "err")


# ----- env settings ---------------------------------------------------------
# (.env itself is loaded at the top of this file, before the lib imports.)
def _get_env_bool(key, default=False):
    value = os.getenv(key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _get_env_int(key, default):
    try:
        return int(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default


def _get_env_float(key, default):
    try:
        return float(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default


enable_automation_delays()


# ----- config ---------------------------------------------------------------

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
if not (DB_HOST and DB_USER and DB_PASSWORD):
    sys.exit("FATAL: DB_HOST / DB_USER / DB_PASSWORD env vars are required (check .env).")
DB_NAME = os.getenv("DB_NAME", "privacyduck")
DB_PORT = _get_env_int("DB_PORT", 25060)
DB_SSL_CA = os.getenv("DB_SSL_CA", "")
DB_SSL_VERIFY_CERT = _get_env_bool("DB_SSL_VERIFY_CERT", False)

REMOVAL_TARGET_DAYS_PER_USER = _get_env_float("REMOVAL_TARGET_DAYS_PER_USER", 7.0)
REMOVAL_TARGET_TOTAL_PER_USER = _get_env_int("REMOVAL_TARGET_TOTAL_PER_USER", 413)
REMOVAL_MIN_INTERVAL_SECONDS = _get_env_float("REMOVAL_MIN_INTERVAL_SECONDS", 0.0)
if REMOVAL_MIN_INTERVAL_SECONDS <= 0:
    REMOVAL_MIN_INTERVAL_SECONDS = max(
        1.0,
        (REMOVAL_TARGET_DAYS_PER_USER * 24 * 60 * 60) / max(1, REMOVAL_TARGET_TOTAL_PER_USER),
    )

# Cap on how many user_id->timestamp pairs we keep in last_removal_processed_at.
# Beyond this we evict oldest. At 10K entries the dict is ~1MB which is plenty
# of room without growing unbounded over weeks of uptime.
REMOVAL_INTERVAL_DICT_MAXSIZE = _get_env_int("REMOVAL_INTERVAL_DICT_MAXSIZE", 10000)

# How many removals run at once. Safe because every broker script builds its
# browser via ChromiumOptions().auto_port() (unique debug port + temp profile
# per instance), so parallel Chromes cannot collide. The two brokers that
# drive the ACTUAL desktop mouse/keyboard (pyautogui) run exclusively via
# _desktop_gate below — nothing else may open windows while they type.
# 12GB box: 3 removal browsers + the scan loops' browsers fits comfortably.
REMOVAL_CONCURRENCY = max(1, _get_env_int("REMOVAL_CONCURRENCY", 3))

# Removals are the PAID product. Audited 2026-08-20: 432,084 of 437,102
# pending rows (99%) belonged to users with no plan or an expired one —
# free signups and churn — because dashboard_bootstrap creates the full
# kind=1 task set for every account and selection never checked payment.
# The pipeline spent its browsers and the 50/day CCPA email budget on
# people who never paid while the 66 paying customers waited: the real
# backlog is ~5,000 rows, not 436,000. Scans (kind=0) are intentionally
# NOT gated — they power the "found on N sites" report that convinces a
# visitor to pay. Rows are left untouched: expire → they pause, renew →
# they resume, no data migration involved.
REMOVAL_PAID_USERS_ONLY = _get_env_bool("REMOVAL_PAID_USERS_ONLY", True)

UPLOAD_TIMEOUT_SECONDS = _get_env_float("UPLOAD_TIMEOUT_SECONDS", 30.0)
LOOP_IDLE_SLEEP_SECONDS = _get_env_float("LOOP_IDLE_SLEEP_SECONDS", 5.0)
PD_UPLOAD_SECRET = os.getenv("PD_UPLOAD_SECRET", "").strip()
if not PD_UPLOAD_SECRET:
    log.warning(
        "PD_UPLOAD_SECRET is not set in .env; PHP /…_api/upload endpoints "
        "will reject our uploads with 403 until both sides have the same "
        "secret. Set it on the web VPS first, then mirror here, then "
        "restart pd-removal."
    )

SCAN_UPLOAD_URL_TEMPLATE = os.getenv(
    "SCAN_UPLOAD_URL_TEMPLATE",
    "https://privacyduck.com/scan_api/upload?domain={domain}&user_id={user_id}",
)
GOOGLE_SCAN_UPLOAD_URL_TEMPLATE = os.getenv(
    "GOOGLE_SCAN_UPLOAD_URL_TEMPLATE",
    "https://privacyduck.com/googleScan_api/upload?domain={domain}&user_id={user_id}",
)
REMOVAL_UPLOAD_URL_TEMPLATE = os.getenv(
    "REMOVAL_UPLOAD_URL_TEMPLATE",
    "https://privacyduck.com/removal_api/upload?domain={domain}&user_id={user_id}",
)
FACE_REMOVAL_UPLOAD_URL_TEMPLATE = os.getenv(
    "FACE_REMOVAL_UPLOAD_URL_TEMPLATE",
    "https://privacyduck.com/faceremoval_api/upload?domain={domain}&user_id={user_id}",
)

SOCKET_SERVER_HOST = os.getenv("SOCKET_SERVER_HOST", "144.126.136.20")
SOCKET_SERVER_PORT = _get_env_int("SOCKET_SERVER_PORT", 443)
# 2026-11-09 audit: these defaulted to C:/Certbot/live/sayloapp.com/... —
# another project's domain, inherited with the codebase. If SOCKET_SERVER_USE_SSL
# is on and the env vars are unset, the server would try to serve PrivacyDuck
# traffic with a certificate for a site we do not own, or more likely fail to
# start on a missing file. No default is safer than a wrong one: set both in
# .env when SSL is wanted.
SOCKET_SERVER_SSL_CERT = os.getenv("SOCKET_SERVER_SSL_CERT", "")
SOCKET_SERVER_SSL_KEY = os.getenv("SOCKET_SERVER_SSL_KEY", "")
SOCKET_SERVER_USE_SSL = _get_env_bool("SOCKET_SERVER_USE_SSL", True)

log.info(
    "config removal_pacing min_interval_seconds=%s target_days=%s target_total=%s",
    REMOVAL_MIN_INTERVAL_SECONDS, REMOVAL_TARGET_DAYS_PER_USER, REMOVAL_TARGET_TOTAL_PER_USER,
)

# The cap sat on its 50 default for days while .env said 150, and nothing ever
# printed which value was live - the only clue was removals landing on the same
# number every night. Say it at startup.
log.info(
    "config e-mail budgets ccpa_per_day=%s direct_send_per_day=%s",
    CCPA_TOTAL_PER_DAY, _get_env_int("EMAIL_SENDER_TOTAL_PER_DAY", 250),
)


db_config = {
    "host": DB_HOST,
    "user": DB_USER,
    "password": DB_PASSWORD,
    "database": DB_NAME,
    "port": DB_PORT,
    # Force the pure-Python driver. mysql-connector-python 9.x defaults to a
    # compiled C extension whose TLS stack hangs indefinitely against the
    # managed database — it ignores connection_timeout, so it never even
    # errors. The pure-Python path connects normally.
    "use_pure": True,
    # 2026-10-10: socket timeout. On 8 Oct the removal loop blocked for 30+
    # hours inside a DB call after the managed database dropped connections
    # (18:15-18:49); the pure driver has no read timeout unless this is set.
    "connection_timeout": _get_env_int("DB_SOCKET_TIMEOUT", 120),
    # 2026-10-13: mysql.connector defaults to autocommit=False, so every SELECT
    # a worker ran opened a transaction that stayed open - holding its read view
    # and its locks - until the next explicit commit. _claim_row is a one-row
    # CAS by primary key, and it still hit "1205 Lock wait timeout exceeded"
    # seven times on 12 Oct, each one pinning a worker for the full 50-second
    # server default. Nothing here spans statements (one rollback in the whole
    # file, inside _set_step's fallback), so autocommit is simply correct.
    "autocommit": True,
}
# Only pass SSL options when a CA file is actually configured. Passing
# ssl_ca="" made mysql-connector-python 9.x treat the empty string as a real
# CA path, so the TLS handshake hung forever against the managed database.
# (The old 2.2.9 connector silently ignored it.)
if DB_SSL_CA:
    db_config["ssl_ca"] = DB_SSL_CA
    db_config["ssl_verify_cert"] = DB_SSL_VERIFY_CERT


# ----- Flask + SocketIO -----------------------------------------------------

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*")


@app.route("/")
def index():
    return "SocketIO Real-time Server"


@app.route("/health")
def health():
    """Simple liveness probe — useful for NSSM monitoring + load balancers."""
    return {"ok": True, "ts": int(time.time())}


@socketio.on("connect")
def handle_connect():
    log.info("client connected sid=%s", request.sid)


@socketio.on("join")
def handle_join(data):
    try:
        if isinstance(data, dict):
            user_id = data.get("user_id")
        else:
            user_id = str(data)
        if user_id:
            join_room(user_id)
            log.info("client joined user_id=%s", user_id)
        else:
            log.warning("join with no user_id")
    except Exception:
        log.exception("error handling join")


# ----- bounded LRU for per-user pacing --------------------------------------

class _BoundedDict(OrderedDict):
    """OrderedDict that drops the oldest entry once it exceeds maxsize."""

    def __init__(self, maxsize):
        super().__init__()
        self._maxsize = maxsize
        self._lock = threading.Lock()

    def set(self, key, value):
        with self._lock:
            if key in self:
                self.move_to_end(key)
            self[key] = value
            while len(self) > self._maxsize:
                self.popitem(last=False)

    def get_value(self, key):
        with self._lock:
            return self.get(key)


last_removal_processed_at = _BoundedDict(REMOVAL_INTERVAL_DICT_MAXSIZE)


# ----- shared DB helper -----------------------------------------------------

# Failure reasons are persisted into the existing `results.data` JSON column
# under a namespaced key rather than a new column, so no schema migration is
# needed against the shared production database. Query them with e.g.
#   SELECT target_domain, data->>'$.pipeline_last_error' AS err, COUNT(*)
#   FROM results WHERE kind=1 AND step=3 GROUP BY 1,2 ORDER BY 3 DESC;
# Previously the reason was only logged, so "why did 10,106 removals fail?"
# was unanswerable without grepping weeks of rotated service logs.
_ERR_KEY = "$.pipeline_last_error"
_ERR_AT_KEY = "$.pipeline_last_error_at"


def _db_connect(attempts=3, backoff=2.0):
    """mysql.connector.connect with retry. The managed DB occasionally drops
    the connection or times out (seen in the 24 Sep-2 Oct logs: 'Lost
    connection to MySQL server', 'connection attempt failed'); a whole tick
    used to die on the first hiccup."""
    last = None
    for i in range(attempts):
        try:
            conn = mysql.connector.connect(**db_config)
            # A worker waiting out the 50s server default is a worker doing
            # nothing. These statements are single-row writes; if one is
            # contended, giving up quickly and retrying is strictly better.
            try:
                cur = conn.cursor()
                cur.execute("SET SESSION innodb_lock_wait_timeout = %s"
                            % _get_env_int("DB_LOCK_WAIT_TIMEOUT", 15))
                # 2026-11-11: the watchdog exited at 00:57 on 10 Nov after the
                # removal loop sat 2,752s with its thread inside ssl.read(),
                # and the one tick failure in the log is a fetchall() that
                # the 120s socket timeout eventually cut. Letting the server
                # kill a SELECT that runs past this point means the client is
                # told "query interrupted" in seconds and the loop keeps
                # ticking, instead of waiting out the socket timeout once per
                # attempt until the watchdog restarts everything.
                cur.execute("SET SESSION MAX_EXECUTION_TIME = %s"
                            % _get_env_int("DB_MAX_EXECUTION_MS", 90000))
                cur.close()
            except Exception:
                log.warning("could not set innodb_lock_wait_timeout", exc_info=True)
            return conn
        except Exception as e:  # InterfaceError / OperationalError / socket
            last = e
            if i < attempts - 1:
                log.warning("db connect failed (%d/%d): %s — retrying", i + 1, attempts, e)
                time.sleep(backoff * (i + 1))
    raise last


def _why(exc, limit=200):
    """Describe an exception well enough to diagnose it from the database.

    Until now every broker crash was stored as the bare word "broker_raised".
    The real message went to the VPS log only, so 421 failures in one night
    were indistinguishable from each other on the server and each diagnosis
    needed someone to upload a log. The exception type and its first line are
    the part that identifies the fault, so they travel with the row.
    """
    try:
        name = type(exc).__name__
        raw = str(exc)
        lines = [l.strip() for l in raw.strip().splitlines() if l.strip()]
        first = lines[0] if lines else ""
        # DrissionPage spreads the useful part over several lines:
        #     No element found.
        #     Method: ele()
        #     Arguments: {'locator': 'tag:input@@id=input-59', 'index': 1, ...}
        #     Version: 4.1.0.18
        # so the first line alone says only "No element found." - which is
        # what 2,045 failures across 47 brokers recorded between 17 and 19
        # Oct, every one of them undiagnosable without the VPS log. The
        # locator is the whole answer, so it travels with the row.
        loc = re.search(r"'locator':\s*'([^']+)'", raw)
        if loc:
            first = ("%s %s" % (first, loc.group(1))).strip()
        elif len(lines) > 1 and first.endswith("."):
            # other multi-line errors: keep the second line too
            first = "%s %s" % (first, lines[1])
        text = "%s: %s" % (name, first) if first else name
        return ("broker_raised: " + text)[:limit]
    except Exception:
        return "broker_raised"


def _execute_with_lock_retry(cur, sql, params, attempts=3):
    """A single-row write that meets a lock wait (1205) or deadlock (1213)
    is retried rather than failed. 16 Oct 03:3x local: a bulk backfill on
    the web side held locks for a few seconds at a time, and a worker whose
    success write failed twice left its row claimed (step=1) until the
    two-hour stale sweep - the row looked stuck when it was finished."""
    for i in range(attempts):
        try:
            cur.execute(sql, params)
            return
        except mysql.connector.Error as e:
            if getattr(e, "errno", None) in _RETRYABLE_DB_ERRNOS and i < attempts - 1:
                time.sleep(1.0 * (i + 1))
                continue
            raise


def _set_step(conn, row_id, new_step, reason=None):
    """Single source of truth for step transitions. Parameterized.

    When `reason` is given it is recorded on the row; when it is absent (a
    success or a requeue) any previous reason is cleared, so a row's stored
    error always describes its current state rather than a stale past one.
    """
    cur = conn.cursor()
    try:
        if reason:
            sql = (
                "UPDATE results SET step = %s, data = JSON_SET("
                "COALESCE(data, '{}'), '" + _ERR_KEY + "', %s, "
                "'" + _ERR_AT_KEY + "', NOW()) WHERE id = %s"
            )
            params = (new_step, str(reason)[:255], row_id)
        else:
            sql = (
                "UPDATE results SET step = %s, data = JSON_REMOVE("
                "data, '" + _ERR_KEY + "', '" + _ERR_AT_KEY + "') WHERE id = %s"
            )
            params = (new_step, row_id)
        try:
            _execute_with_lock_retry(cur, sql, params)
        except Exception:
            # Never lose a step transition because the JSON write failed
            # (old MySQL, malformed pre-existing JSON, column type change).
            log.exception("step %s id=%s: reason write failed, "
                          "falling back to plain update", new_step, row_id)
            conn.rollback()
            # 2026-12-15: the plain fallback left whatever reason was already
            # on the row. 318 rows failed in 29 seconds on 11 Dec this way and
            # each still carried an error from 2-3 OCTOBER with a December
            # updated_at, so the triage tool, the watchdog and I all read
            # two-month-old failures as the current ones. Write an ASCII-only
            # placeholder with NOW() first (the usual cause is a reason the
            # JSON column will not take); only if that fails too, bare step.
            placeholder = ("reason unrecordable (%s); see VPS log %s"
                           % (type(reason).__name__ if reason else "none",
                              time.strftime("%Y-%m-%d %H:%M")))
            try:
                _execute_with_lock_retry(
                    cur,
                    "UPDATE results SET step = %s, data = JSON_SET(COALESCE(data, '{}'), '"
                    + _ERR_KEY + "', %s, '" + _ERR_AT_KEY + "', NOW()) WHERE id = %s",
                    (new_step, placeholder, row_id))
            except Exception:
                conn.rollback()
                _execute_with_lock_retry(cur, "UPDATE results SET step = %s WHERE id = %s",
                                         (new_step, row_id))
        conn.commit()
        # 2026-10-03: successes used to be silent, so the daily logs showed
        # only failures and no success rate could be read from them.
        log.info("step %s -> id=%s reason=%s", new_step, row_id, reason or "-")
    finally:
        cur.close()


# ----- upload helper --------------------------------------------------------

def upload_file_to_server(url, file_path, attempts=3):
    """POST `file_path` as multipart to `url`. Returns parsed JSON on
    Content-Type: application/json, else returns the raw text on success,
    None on failure. Has a real timeout and surfaces failures via logging
    instead of swallowing them.

    Retries transient failures (network blips, 5xx) up to `attempts` times
    with a short backoff — evidence is the product here, so a single hiccup
    must not silently discard proof of a completed removal."""
    if not file_path or not os.path.exists(file_path):
        log.warning("upload skipped (file missing): %s", file_path)
        return None
    for attempt in range(1, attempts + 1):
        result = _upload_once(url, file_path)
        if result is _PERMANENT_FAILURE:
            return None  # 4xx: wrong secret/format/IP — retrying cannot help
        if result is not None:
            return result
        if attempt < attempts:
            log.warning("upload attempt %d/%d failed, retrying: %s", attempt, attempts, file_path)
            time.sleep(5 * attempt)
    return None


_PERMANENT_FAILURE = object()  # sentinel: do-not-retry upload outcome


def _upload_once(url, file_path):
    try:
        headers = {}
        if PD_UPLOAD_SECRET:
            # Authenticates us to the PHP upload endpoints. Bypasses CSRF
            # for server-to-server calls (the browser-CSRF path stays
            # intact for any future user-driven upload).
            headers["X-PD-Upload-Secret"] = PD_UPLOAD_SECRET
        with open(file_path, "rb") as fh:
            files = {"file": (os.path.basename(file_path), fh, "application/octet-stream")}
            resp = requests.post(url, files=files, headers=headers, timeout=UPLOAD_TIMEOUT_SECONDS)
        if not resp.ok:
            log.warning("upload non-2xx %s -> %s: %s", file_path, resp.status_code, resp.text[:200])
            # 4xx = permanent (bad secret, blocked IP, rejected format):
            # retrying cannot change the outcome. 5xx/timeouts are transient.
            return _PERMANENT_FAILURE if 400 <= resp.status_code < 500 else None
        ctype = resp.headers.get("content-type", "")
        if "application/json" in ctype:
            try:
                return resp.json()
            except json.JSONDecodeError:
                log.warning("upload claimed JSON content-type but body wasn't valid JSON: %s", resp.text[:200])
                return None
        return resp.text
    except Exception:
        log.exception("upload failed url=%s file=%s", url, file_path)
        return None


# ----- query helpers --------------------------------------------------------

def _fetch_pending(conn, query, params=()):
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(query, params)
        return cur.fetchall() or []
    finally:
        cur.close()


def get_pending_google_scan(conn):
    return _fetch_pending(conn, """
        SELECT t.*, u.email, u.firstname, u.lastname, u.city, u.zip, u.state, u.age
        FROM (SELECT * FROM results WHERE step = 0 AND kind = 3 LIMIT 1000) AS t
        LEFT JOIN users u ON t.user_id = u.id
    """)


_SCAN_MODULES_CACHE = None


def _real_scan_domains():
    """Domains that have a REAL sites_scan module (not an auto-generated stub).

    408 of the 416 scan modules are stubs that raise ModuleNotFoundError.
    Fetching their rows one by one and marking each step=4 cost ~0.3s per
    row — about two minutes per user per (re)scan — and starved the five
    real scans (the free-scan flow) behind them in the same queue
    (2026-09-21). Selecting only real domains removes that entirely; stub
    rows stay at step=0 and are simply never picked up. Cached per run.
    """
    global _SCAN_MODULES_CACHE
    if _SCAN_MODULES_CACHE is None:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites_scan")
        real = []
        for name in os.listdir(base):
            if not name.endswith(".py") or name.startswith("_"):
                continue
            try:
                with open(os.path.join(base, name), "r", encoding="utf-8", errors="ignore") as fh:
                    src = fh.read()
            except OSError:
                continue
            if "raise ModuleNotFoundError" in src or "auto-generated stub" in src:
                continue
            real.append(name[:-3])
        _SCAN_MODULES_CACHE = real
        log.info("scan: %d real scan modules (%d stubs skipped)", len(real), len(os.listdir(base)) - len(real))
    return _SCAN_MODULES_CACHE


def _lead_user_ids(conn):
    """Users with a front-page free scan still running (not yet notified).
    A handful of rows via idx_free_scans_status_created; milliseconds."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT user_id FROM free_scans WHERE status <> 'notified'")
        return {r[0] for r in cur.fetchall()}
    finally:
        cur.close()


def get_pending_scan(conn):
    """Pending scan rows, a lead's rows first.

    2026-10-14: the batch came back in table order and the loop worked
    through it serially, so a front-page free scan - a person watching a
    spinner - sat behind whatever customer re-scans were in the same batch.
    Across all 28 free scans ever run the average wait to a finished result
    was 281s; the sites answer in about 20s when they run at once.

    The sort is done here, not in SQL. results has no index that covers
    (kind, step), so the SELECT below already walks ~500k rows on
    idx_results_admin_queue - 13 seconds, measured - and an ORDER BY on top
    added a filesort over the same rows (22 seconds). Fetching the lead ids
    separately costs nothing, and a stable sort keeps the rest in table order.
    """
    domains = _real_scan_domains()
    if not domains:
        return []
    placeholders = ",".join(["%s"] * len(domains))
    rows = _fetch_pending(conn, """
        SELECT t.*, u.email, u.firstname, u.lastname, u.city, u.zip, u.state, u.age
        FROM (SELECT * FROM results WHERE step = 0 AND kind = 0
                AND target_domain IN (""" + placeholders + """) LIMIT 1000) AS t
        LEFT JOIN users u ON t.user_id = u.id
    """, tuple(domains))
    if not rows:
        return rows
    try:
        leads = _lead_user_ids(conn)
    except Exception:
        log.exception("free_scans lookup failed; scanning in table order")
        return rows
    if not leads:
        return rows
    rows.sort(key=lambda r: 0 if r["user_id"] in leads else 1)
    return rows


_CCPA_DOMAINS_CACHE = None

def _email_broker_domains():
    """Two sets of domains, by which daily e-mail budget they spend:

        ("ccpa")   scripts calling run_ccpa_email_optout  -> CCPA_TOTAL_PER_DAY
        ("direct") scripts calling send_email directly    -> EMAIL_SENDER_TOTAL_PER_DAY

    2026-10-10: only the first set used to be discovered, so when the second
    budget ran out its ~78 brokers stayed in selection and looped all day.
    Discovered once by scanning sites/*.py, so no registry has to be kept."""
    global _CCPA_DOMAINS_CACHE
    if _CCPA_DOMAINS_CACHE is None:
        found = {"ccpa": set(), "direct": set()}
        sites_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
        try:
            for fname in os.listdir(sites_dir):
                if not fname.endswith(".py"):
                    continue
                try:
                    with open(os.path.join(sites_dir, fname), "r", encoding="utf-8", errors="ignore") as f:
                        body = f.read()
                except OSError:
                    continue
                key = fname[:-3]
                if "run_ccpa_email_optout" in body:
                    found["ccpa"].add(key)
                elif "send_email" in body:
                    found["direct"].add(key)
                elif "run_arrests_org_optout" in body and key.endswith("courtrecordsus"):
                    # 2026-10-12: these delegate to the arrests helper, which
                    # has no portal for the *courtrecords.us family and always
                    # falls back to a CCPA e-mail. The script never names
                    # run_ccpa_email_optout, so they were invisible here and
                    # stayed in selection after the budget was spent.
                    found["ccpa"].add(key)
        except OSError:
            log.exception("could not scan sites/ for e-mail brokers")
        _CCPA_DOMAINS_CACHE = found
        log.info("e-mail brokers discovered: %d ccpa, %d direct-send",
                 len(found["ccpa"]), len(found["direct"]))
    return _CCPA_DOMAINS_CACHE


_dead_cache = {"at": 0.0, "domains": ()}
DEAD_DOMAIN_FAILS = _get_env_int("DEAD_DOMAIN_FAILS", 3)


def _dead_domains(conn):
    """Brokers with >= DEAD_DOMAIN_FAILS failures and NO success in the last
    7 days. Their pending rows are held back from bulk selection — only the
    daily probe row (_probe_dead_domains) runs, so a repaired script is still
    noticed within a day. advancedbackgroundcheckscom had 0 successes ever and
    still got 57 attempts in nine days. Cached 10 min per process."""
    now = time.time()
    if now - _dead_cache["at"] < 600:
        return _dead_cache["domains"]
    doms = ()
    try:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT target_domain FROM results "
                "WHERE kind = 1 AND step IN (2, 3) AND updated_at >= NOW() - INTERVAL 7 DAY "
                "GROUP BY target_domain "
                "HAVING SUM(step = 2) = 0 AND SUM(step = 3) >= %s",
                (DEAD_DOMAIN_FAILS,))
            doms = tuple(r[0] for r in cur.fetchall())
        finally:
            cur.close()
        if set(doms) != set(_dead_cache["domains"]):
            log.info("quarantined brokers (no success in 7d): %d %s", len(doms), ",".join(sorted(doms))[:400])
    except Exception:
        log.exception("dead-domain query failed; selecting without quarantine")
    _dead_cache["at"] = now
    _dead_cache["domains"] = doms
    return doms


_PRIORITY_MIN_INTERVAL = _get_env_float("REMOVAL_PRIORITY_MIN_INTERVAL", 60.0)
_PRIORITY_USERS = tuple(
    int(x) for x in os.getenv("REMOVAL_PRIORITY_USERS", "").replace(";", ",").split(",")
    if x.strip().isdigit())


def _covered_by_a_plan(user_col, users_alias=None):
    """SQL predicate: this user's removals are paid for.

    2026-10-19: the gate was "this user has an active plan of their own",
    which no family member ever has. The family flow
    (controllers/dashboard/family/invite.php) charges the organiser $99 per
    member through Stripe, verifies the payment, then creates the member as
    a users row with plan_id and plan_end NULL and seeds their removal rows
    with planable=1. Those rows were then never selected: in the seven days
    to 19 Oct the pipeline completed 5,212 removals for users with a plan
    and 0 for users without one, while 165 paid-for rows across 18 family
    members sat at step 0. The organiser paid and nothing ran.

    Covered now means: an active plan of their own, OR a family row naming
    them as an invitee of someone whose plan is active.

    `users_alias` is the users table if the caller already joined it -
    reading its columns directly beats a correlated EXISTS (6.3 s against
    17.8 s on the hourly refresh, measured). The family half is IN rather
    than EXISTS for the same reason: the table is 24 rows and MySQL
    materialises the subquery once instead of per candidate row.
    """
    if users_alias:
        own = ("({a}.plan_id IS NOT NULL AND {a}.plan_id <> 0 "
               "AND {a}.plan_end IS NOT NULL AND {a}.plan_end > NOW())").format(a=users_alias)
    else:
        own = ("EXISTS (SELECT 1 FROM users pu WHERE pu.id = {u} "
               "        AND pu.plan_id IS NOT NULL AND pu.plan_id <> 0 "
               "        AND pu.plan_end IS NOT NULL AND pu.plan_end > NOW())").format(u=user_col)
    family = (
        "{u} IN (SELECT fm.invite_id FROM family fm "
        "        JOIN users fo ON fo.id = fm.core_id "
        "        WHERE fm.core_id <> fm.invite_id "
        "          AND fo.plan_id IS NOT NULL AND fo.plan_id <> 0 "
        "          AND fo.plan_end IS NOT NULL AND fo.plan_end > NOW())"
    ).format(u=user_col)
    return "(" + own + " OR " + family + ")"


def get_pending_removal(conn, exclude_domains=()):
    dead = _dead_domains(conn)
    # FAIRNESS FIX 2026-05-28: previous version had
    #   ORDER BY user_id ASC LIMIT 1000
    # which monopolized the first ~5 user_ids (they had 1164+ rows
    # combined). Every paid user with user_id > 58 was starved -- saw
    # ZERO removal activity even after weeks of paid service.
    #
    # New: ROW_NUMBER() window function partitions by user_id so each
    # user contributes up to 10 rows per tick. With ~100 paid users
    # that's a 1000-row batch divided fairly.
    return _fetch_pending(conn, """
        SELECT
            ranked.id, ranked.user_id, ranked.target_domain, ranked.step, ranked.kind,
            ranked.removal_url, ranked.site_url, ranked.planable,
            JSON_UNQUOTE(ranked.data->'$.email')       AS email,
            JSON_UNQUOTE(ranked.data->'$.firstname')   AS firstname,
            JSON_UNQUOTE(ranked.data->'$.lastname')    AS lastname,
            JSON_UNQUOTE(ranked.data->'$.age')         AS age,
            JSON_UNQUOTE(ranked.data->'$.city')        AS city,
            JSON_UNQUOTE(ranked.data->'$.zip')         AS zip,
            JSON_UNQUOTE(ranked.data->'$.state')       AS state,
            JSON_UNQUOTE(ranked.data->'$.phone')       AS phone,
            JSON_UNQUOTE(ranked.data->'$.address')     AS address,
            JSON_UNQUOTE(ranked.data->'$.birth_day')   AS birth_day,
            JSON_UNQUOTE(ranked.data->'$.birth_month') AS birth_month,
            JSON_UNQUOTE(ranked.data->'$.birth_year')  AS birth_year,
            JSON_UNQUOTE(ranked.data->'$.area_code')   AS area_code,
            JSON_UNQUOTE(ranked.data->'$.street')      AS street,
            JSON_UNQUOTE(ranked.data->'$.county')      AS county
        FROM (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY id) AS rn
            FROM results
            WHERE step = 0 AND kind = 1 AND planable = 1 {exclude_clause}
              {paid_clause}
              {dead_clause}
        ) ranked
        LEFT JOIN users u ON u.id = ranked.user_id
        WHERE ranked.rn <= 10
        -- PRIORITY FIX 2026-06-02: newest paid users come first so a
        -- brand-new signup sees their first broker attempt in minutes.
        -- planedAt is set when dashboard_bootstrap creates kind=1 rows.
        -- COALESCE so users without planedAt sort to the end, not crash.
        -- 2026-10-15: REMOVAL_PRIORITY_USERS (comma-separated user ids in
        -- .env) go ahead of everyone. The owner asked for one customer's
        -- removals to finish by month end; bumping planedAt would do it but
        -- also resets the "Day N" phase on that customer's own dashboard,
        -- so priority is its own knob. Pacing still applies: one row per
        -- user per REMOVAL_MIN_INTERVAL_SECONDS.
        ORDER BY {priority_clause} COALESCE(u.planedAt, '1970-01-01') DESC, ranked.user_id ASC, ranked.id ASC
        LIMIT 1000
    """.format(priority_clause=(
        "(ranked.user_id IN (" + ",".join(["%s"] * len(_PRIORITY_USERS)) + ")) DESC,"
        if _PRIORITY_USERS else ""
    ), exclude_clause=(
        "AND target_domain NOT IN (" + ",".join(["%s"] * len(exclude_domains)) + ")"
        if exclude_domains else ""
    ), dead_clause=(
        # held-back brokers: only their daily probe row may be selected
        "AND (target_domain NOT IN (" + ",".join(["%s"] * len(dead)) + ") "
        "     OR JSON_UNQUOTE(data->'$.probe_at') = CAST(CURDATE() AS CHAR))"
        if dead else ""
    ), paid_clause=(
        # Must live INSIDE the ranked subquery: filtering after ROW_NUMBER()
        # would let unpaid rows consume the rn<=10 fairness slots. Mirrors
        # pd_user_has_valid_plan() on the PHP side (plan_id set + unexpired).
        "AND " + _covered_by_a_plan("results.user_id")
        if REMOVAL_PAID_USERS_ONLY else ""
    )), tuple(_PRIORITY_USERS) + tuple(exclude_domains) + tuple(dead))


def get_pending_face_removal(conn):
    return _fetch_pending(conn, """
        SELECT r.id, r.user_id, r.target_domain, r.step, r.kind, r.planable,
               u.email, u.url AS face_filename
        FROM results r
        LEFT JOIN users u ON r.user_id = u.id
        WHERE r.step = 0 AND r.kind = 4 AND (r.planable = 1 OR r.planable IS NULL)
        ORDER BY r.user_id ASC, r.id ASC
        LIMIT 1000
    """)


# MySQL: 1205 = lock wait timeout, 1213 = deadlock. Both mean "someone else was
# mid-write on this row"; both are safe to simply try again.
_RETRYABLE_DB_ERRNOS = (1205, 1213)


def _claim_row(conn, row_id, kind, require_planable=False, attempts=3):
    """Atomic CAS: only sets step=1 if it's still step=0. Returns True on
    successful claim, False if someone else got it first.

    Contention used to escape as a DatabaseError, which aborted the whole row
    with "removal outer row error" and left it unclaimed. Since the statement
    is a single-row compare-and-set, a retry is the natural answer."""
    sql = ("UPDATE results SET step = 1 WHERE id = %s AND step = 0 AND kind = %s"
           + (" AND planable = 1" if require_planable else ""))
    for i in range(attempts):
        cur = conn.cursor()
        try:
            cur.execute(sql, (row_id, kind))
            conn.commit()
            return cur.rowcount == 1
        except mysql.connector.Error as e:
            if getattr(e, "errno", None) in _RETRYABLE_DB_ERRNOS and i < attempts - 1:
                log.warning("claim contended on id=%s (%s) — retry %d/%d",
                            row_id, getattr(e, "errno", "?"), i + 1, attempts - 1)
                time.sleep(0.5 * (i + 1))
                continue
            raise
        finally:
            cur.close()
    return False


# ----- worker bodies --------------------------------------------------------

def _store_google_findings(conn, row_id, found):
    """Keep what a google scan saw on the row, under data.google.

    Scans recorded a screenshot path and nothing queryable: 3,824 of 3,855
    rows had a NULL data column, so nobody could answer "which sites still
    carry this customer" without opening an image. updated_at is pinned,
    because a date on a results row should mean the work happened, not that
    something touched it (the 2 Oct backfill moved 33,852 rows in one second
    and put dates months out on the public guides).
    """
    try:
        payload = json.dumps(found)[:60000]
    except Exception:
        log.exception("google findings not serialisable for row %s", row_id)
        return
    cur = conn.cursor()
    try:
        _execute_with_lock_retry(
            cur,
            "UPDATE results SET data = JSON_SET(COALESCE(data, '{}'), "
            "'$.google', CAST(%s AS JSON)), updated_at = updated_at WHERE id = %s",
            (payload, row_id))
        conn.commit()
    except Exception:
        log.exception("could not store google findings for row %s", row_id)
    finally:
        cur.close()


def process_groups_google_scan():
    """ONE tick — pulls up to 1000 google-scan rows and processes them all.
    Caller loops; we don't loop internally."""
    conn = None
    try:
        conn = _db_connect()
        data = get_pending_google_scan(conn)
        if not data:
            return
        log.info("google_scan tick: %d rows", len(data))
        for row in data:
            try:
                socketio.emit("progress", {
                    "id": row["id"], "user_id": row["user_id"],
                    "target_domain": row["target_domain"], "kind": 3,
                }, room=str(row["user_id"]))
                try:
                    with _desktop_gate.browser():
                        path = google_scan_dispatch(
                            socketio, row["target_domain"], row["id"], row["user_id"],
                            row["email"], row["firstname"], row["lastname"],
                            row["city"], row["zip"], row["state"], row["age"],
                        )
                    # 2026-12-07: a google scan module may now return
                    # (screenshot_path, findings) instead of just the path.
                    # Older modules still return a bare string and are
                    # unaffected, so this stays backward compatible.
                    found = None
                    if isinstance(path, (tuple, list)) and len(path) == 2:
                        path, found = path
                    _set_step(conn, row["id"], 2)
                    if found:
                        _store_google_findings(conn, row["id"], found)
                    socketio.emit("complete", {
                        "id": row["id"], "user_id": row["user_id"],
                        "target_domain": row["target_domain"], "kind": 3,
                    }, room=str(row["user_id"]))
                    upload_file_to_server(
                        GOOGLE_SCAN_UPLOAD_URL_TEMPLATE.format(
                            domain=row["target_domain"], user_id=row["user_id"]),
                        path,
                    )
                except GoogleScanModuleMissing:
                    _set_step(conn, row["id"], 4, "module_missing")
                except IncompletePII as e:
                    _set_step(conn, row["id"], 5, "missing_pii:" + ",".join(e.args[0]))
                except Exception as e:
                    log.exception("google_scan row failed id=%s", row["id"])
                    _set_step(conn, row["id"], 3, _why(e))
            except Exception:
                log.exception("google_scan outer row error id=%s", row.get("id"))
    except Exception:
        log.exception("google_scan tick failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                log.exception("conn.close failed (google_scan)")


def process_groups():
    """Worker 0: scan loop (also pumps google_scan once per tick)."""
    while True:
        process_groups_google_scan()
        conn = None
        try:
            conn = _db_connect()
            data = get_pending_scan(conn)
            if data:
                log.info("scan tick: %d rows", len(data))
                batch_users = {r["user_id"] for r in data}
                for i, row in enumerate(data):
                    # Every few rows, see whether a new lead has arrived whose
                    # rows are not in this batch. If one has, stop here: the
                    # rest of the batch is still step=0 and is picked up next
                    # tick, behind the lead. One cheap indexed query.
                    if i and i % 5 == 0:
                        try:
                            if _lead_user_ids(conn) - batch_users:
                                log.info("scan tick: new lead arrived, re-fetching after %d rows", i)
                                break
                        except Exception:
                            log.exception("lead check failed; continuing batch")
                    try:
                        # Policy May 2026: we used to upfront-reject any row
                        # whose user was missing city/zip/state/age and set
                        # step=5 so the scan loop would skip them forever
                        # (well, until the dashboard reset them). New policy:
                        # let the scan run regardless. Per-broker validation
                        # in the removal worker downstream raises
                        # IncompletePII for the brokers that genuinely need
                        # a missing field, and only those rows get marked
                        # step=5. Brokers that work with just name+email
                        # succeed for everyone.

                        socketio.emit("progress", {
                            "id": row["id"], "user_id": row["user_id"],
                            "target_domain": row["target_domain"], "kind": 0,
                        }, room=str(row["user_id"]))

                        try:
                            with _desktop_gate.browser():
                                path = scan_dispatch(
                                    socketio, row["target_domain"], row["id"], row["user_id"],
                                    row["email"], row["firstname"], row["lastname"],
                                    row["city"], row["zip"], row["state"], row["age"],
                                )
                            if path == "Not Found":
                                _set_step(conn, row["id"], 3, "not_found")
                            else:
                                _set_step(conn, row["id"], 2)
                                socketio.emit("complete", {
                                    "id": row["id"], "user_id": row["user_id"],
                                    "target_domain": row["target_domain"], "kind": 0,
                                }, room=str(row["user_id"]))
                                upload_file_to_server(
                                    SCAN_UPLOAD_URL_TEMPLATE.format(
                                        domain=row["target_domain"], user_id=row["user_id"]),
                                    path,
                                )
                        except (ScanModuleMissing, NotImplementedError):
                            _set_step(conn, row["id"], 4, "module_missing")
                        except IncompletePII as e:
                            _set_step(conn, row["id"], 5, "missing_pii:" + ",".join(e.args[0]))
                        except Exception as e:
                            log.exception("scan row failed id=%s", row["id"])
                            _set_step(conn, row["id"], 3, _why(e))
                    except Exception:
                        log.exception("scan outer row error id=%s", row.get("id"))
        except Exception:
            log.exception("scan tick failed")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.exception("conn.close failed (scan)")
        time.sleep(LOOP_IDLE_SLEEP_SECONDS)


# ----- maintenance: stale-claim recovery + chrome reaper ---------------------

MAINTENANCE_INTERVAL_SECONDS = _get_env_float("MAINTENANCE_INTERVAL_SECONDS", 3600.0)
STALE_CLAIM_HOURS = _get_env_int("STALE_CLAIM_HOURS", 2)
CHROME_REAPER_ENABLED = _get_env_bool("CHROME_REAPER_ENABLED", True)
CHROME_MAX_AGE_MINUTES = _get_env_int("CHROME_MAX_AGE_MINUTES", 180)


def _recover_stale_claims():
    """Reset rows stuck at step=1 (claimed but never finished).

    A crash or power loss mid-task leaves claimed rows orphaned forever —
    the old --reset-claims flag existed for exactly this, but had to be run
    by hand and never was (16 rows were found stuck from previous crashes).
    No legitimate task runs anywhere near STALE_CLAIM_HOURS, and `results`
    bumps updated_at on every step change, so age == staleness.
    Only kinds 1 and 4 use the claim mechanism.
    """
    conn = None
    try:
        conn = _db_connect()
        cur = conn.cursor()
        try:
            cur.execute(
                "UPDATE results SET step = 0 "
                "WHERE step = 1 AND kind IN (1, 4) "
                "AND updated_at < NOW() - INTERVAL %s HOUR",
                (STALE_CLAIM_HOURS,),
            )
            conn.commit()
            if cur.rowcount:
                log.warning("stale-claim recovery: requeued %d orphaned step=1 rows", cur.rowcount)
        finally:
            cur.close()
    except Exception:
        log.exception("stale-claim recovery failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _reap_old_chrome():
    """Kill chrome processes older than CHROME_MAX_AGE_MINUTES.

    Most broker scripts create the page directly and only call page.quit()
    on the happy path, so crashes leak chromium processes; over days they
    exhaust RAM (this contributed to killing the previous server). No
    legitimate task keeps a browser open longer than the cutoff, so anything
    older is a leak — and killing it also frees any worker thread hung on a
    wedged browser, which would otherwise stall its pool slot forever.
    """
    if not CHROME_REAPER_ENABLED:
        return
    try:
        import psutil
    except ImportError:
        log.warning("chrome reaper: psutil not installed; skipping")
        return
    cutoff = time.time() - CHROME_MAX_AGE_MINUTES * 60
    killed = 0
    for proc in psutil.process_iter(["name", "create_time"]):
        try:
            name = (proc.info["name"] or "").lower()
            if not name.startswith("chrome"):
                continue
            if (proc.info["create_time"] or time.time()) < cutoff:
                proc.kill()
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            log.exception("chrome reaper: error on pid %s", getattr(proc, "pid", "?"))
    if killed:
        log.warning("chrome reaper: killed %d chrome processes older than %dmin",
                    killed, CHROME_MAX_AGE_MINUTES)


def _reap_all_chrome_at_startup():
    """At startup nothing legitimate is running, so every chrome process is a
    leftover from the run that was just killed.

    2026-10-14 22:00 restart: six workers claimed six rows within a second
    and not one of them logged a browser line in the next 25 minutes - no
    "chromium started", no GET, nothing - while the DB showed the six rows
    claimed and untouched. The previous manage.py had been killed with its
    browsers still open; those survive their parent on Windows, and a fresh
    ChromiumPage() against ports and profile dirs they still hold can wait
    forever (capture_forms.py grew a 120 s launch guard for exactly this).
    The hourly reaper only kills browsers older than CHROME_MAX_AGE_MINUTES,
    so it would not have touched them for three hours.
    """
    try:
        import psutil
    except ImportError:
        log.warning("startup chrome sweep: psutil not installed; skipping")
        return
    killed = 0
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info["name"] or "").lower().startswith("chrome"):
                proc.kill()
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            log.exception("startup chrome sweep: error on pid %s", getattr(proc, "pid", "?"))
    log.info("startup chrome sweep: killed %d leftover chrome process(es)", killed)
    _preclean_drissionpage_port_dirs()


def _preclean_drissionpage_port_dirs():
    """Move DrissionPage's per-port Chrome profile folders aside before any
    worker launches a browser, and tell DrissionPage the folder is clean.

    The first stall dump of 15 Oct (14:06 local) showed all three workers
    inside shutil.rmtree, called from DrissionPage's PortFinder.__init__:
    on the first auto_port() launch of a process it walks
    %TEMP%\\DrissionPage\\autoPortData and deletes every profile folder
    whose port is free - hundreds of them after a day of crashed browsers,
    each a full Chrome profile, with ignore_errors so a locked file makes
    it crawl rather than fail - and all three workers did it at once
    because the "already checked" mark is only set after the walk. Ten
    minutes of nothing, then the row timeout.

    A rename is instant. The old tree is deleted in a background thread
    that nothing waits on, and PortFinder.checked_paths is pre-seeded so
    its own walk never runs.
    """
    import tempfile, shutil
    from pathlib import Path
    tmp = Path(os.getenv("PD_DP_TMP", "") or tempfile.gettempdir()) / "DrissionPage" / "autoPortData"
    try:
        moved = None
        if tmp.exists() and any(tmp.iterdir()):
            moved = tmp.with_name("autoPortData.old-%s" % time.strftime("%Y%m%d-%H%M%S"))
            tmp.rename(moved)
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            from DrissionPage._functions.tools import PortFinder
            PortFinder.checked_paths.add(str(tmp.absolute()))
            marked = True
        except Exception:
            marked = False
        log.info("drissionpage port dirs: %s; PortFinder scan %s",
                 "moved aside for background delete" if moved else "already empty",
                 "skipped" if marked else "NOT skipped (private API changed)")
        olds = [d for d in tmp.parent.iterdir() if d.name.startswith("autoPortData.old-")]
        if olds:
            def _bg():
                for d in olds:
                    shutil.rmtree(d, ignore_errors=True)
                log.info("drissionpage port dirs: %d old tree(s) deleted in the background", len(olds))
            threading.Thread(target=_bg, name="dp-tmp-cleanup", daemon=True).start()
    except Exception:
        log.exception("drissionpage port-dir preclean failed; continuing")


def _dump_all_threads(reason):
    """Write every thread's stack to logs/stall-<timestamp>.txt and the log.

    Without this, a hang is a blank log: on 14 Oct the only evidence was
    rows claimed and never finished. With it, the next one names the exact
    line each worker is waiting on."""
    import traceback
    try:
        # sys._current_frames + threading.enumerate rather than faulthandler:
        # faulthandler prints thread ids only, and the names - removal-worker_2,
        # ThreadPoolExecutor-0_4 - are the part that says which loop is stuck.
        names = {t.ident: t.name for t in threading.enumerate()}
        path = os.path.join(_LOG_DIR, "stall-%s.txt" % time.strftime("%Y%m%d-%H%M%S"))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("%s\n\n" % reason)
            for ident, frame in sys._current_frames().items():
                fh.write("=== thread %s (%s)\n" % (names.get(ident, "?"), ident))
                fh.write("".join(traceback.format_stack(frame)))
                fh.write("\n")
        log.critical("%s - thread stacks written to %s", reason, path)
    except Exception:
        log.exception("could not write thread dump")


# Rows parked at step=5 (missing_pii) were never looked at again. The global
# PII check is only "does this user have a name?", and it runs in __removal.py
# *before* any module import or browser launch — so re-testing a parked row is
# a string comparison, not a page load.
#
# Since the signup redesign moved removal details to after payment, customers
# routinely complete their profile long after their rows were parked. At the
# time of writing 19,078 of the 19,189 parked rows belong to customers who now
# have a full name: real, paid-for removals that would otherwise never run.
#
# PII_REQUEUE_LIMIT bounds this so a row can never ping-pong between 5 and 0
# forever; the counter lives in the same JSON column as the error reason.
PII_REQUEUE_LIMIT = _get_env_int("PII_REQUEUE_LIMIT", 2)
PII_REQUEUE_BATCH = _get_env_int("PII_REQUEUE_BATCH", 2000)


def _refresh_stale_row_pii():
    """Rebuild results.data from the owner's CURRENT profile when the row's
    snapshot predates it.

    Root cause (seen live with user 907 on 2026-08-20): dashboard_bootstrap
    creates every kind=1 row with a JSON snapshot of the profile AS OF THAT
    MOMENT. Since the signup redesign, the profile is completed AFTER
    payment — so rows created at first dashboard visit carry empty names
    forever, and the dispatcher (which validates against the ROW's data, not
    the users table) skips them with missing_pii even though the customer
    long since filled everything in. Mirrors buildPayload() in
    dashboard_bootstrap.php; also clears the pii_requeues counter, since
    those requeues were spent on a row that could never have run.
    """
    conn = None
    try:
        conn = _db_connect()
        cur = conn.cursor()
        try:
            set_clause = (
                "SET r.data = JSON_REMOVE(JSON_SET(COALESCE(r.data, '{}'), "
                "  '$.email',     COALESCE(u.email, ''), "
                "  '$.firstname', COALESCE(u.firstname, ''), "
                "  '$.lastname',  COALESCE(u.lastname, ''), "
                "  '$.age',       COALESCE(CAST(NULLIF(u.age, 0) AS CHAR), "
                "                  CAST(TIMESTAMPDIFF(YEAR, u.birth_date, CURDATE()) AS CHAR), ''), "
                "  '$.birth_day',   CASE WHEN u.birth_date IS NULL "
                "       THEN COALESCE(r.data->>'$.birth_day', '') "
                "       ELSE DATE_FORMAT(u.birth_date, '%d') END, "
                "  '$.birth_month', CASE WHEN u.birth_date IS NULL "
                "       THEN COALESCE(r.data->>'$.birth_month', '') "
                "       ELSE DATE_FORMAT(u.birth_date, '%m') END, "
                "  '$.birth_year',  CASE WHEN u.birth_date IS NULL "
                "       THEN COALESCE(r.data->>'$.birth_year', '') "
                "       ELSE DATE_FORMAT(u.birth_date, '%Y') END, "
                "  '$.city',    COALESCE(u.city, ''), "
                "  '$.zip',     COALESCE(u.zip, ''), "
                "  '$.state',   COALESCE(u.state, ''), "
                "  '$.phone',   COALESCE(u.phone, ''), "
                "  '$.address', COALESCE(u.address, '')"
                "), '$.pii_requeues'), "
                "r.step = 0 "
            )
            # 2026-10-16: not only names. A row is rebuilt when ANY field the
            # brokers need is empty on the snapshot but present on the profile:
            # Matthew Haugh (955) had age and birth date on file and still
            # parked three rows on "missing_pii:Age"; 43 rows for five
            # customers had a city and state on file and parked on City,State.
            # Both were hand-backfilled; this makes the hourly refresh do it.
            where = (
                "WHERE r.kind = 1 AND r.step IN (0, 5) "
                "  AND TRIM(COALESCE(u.firstname, '')) <> '' "
                "  AND TRIM(COALESCE(u.lastname, '')) <> '' "
                "  AND ("
                "       COALESCE(r.data->>'$.firstname', '') = '' "
                "    OR COALESCE(r.data->>'$.lastname', '') = '' "
                "    OR (COALESCE(r.data->>'$.city', '') = ''  AND TRIM(COALESCE(u.city, '')) <> '') "
                "    OR (COALESCE(r.data->>'$.state', '') = '' AND TRIM(COALESCE(u.state, '')) <> '') "
                "    OR (COALESCE(r.data->>'$.zip', '') = ''   AND TRIM(COALESCE(u.zip, '')) <> '') "
                "    OR (COALESCE(r.data->>'$.address', '') = '' AND TRIM(COALESCE(u.address, '')) <> '') "
                "    OR (COALESCE(r.data->>'$.age', '') = ''   AND (COALESCE(u.age, 0) > 0 OR u.birth_date IS NOT NULL)) "
                "    OR (COALESCE(r.data->>'$.birth_year', '') = '' AND u.birth_date IS NOT NULL)"
                "  )"
                + ("  AND " + _covered_by_a_plan("u.id", users_alias="u") + " "
                   if REMOVAL_PAID_USERS_ONLY else "")
            )
            _update_by_ids(
                conn,
                "SELECT r.id FROM results r JOIN users u ON u.id = r.user_id " + where, (),
                "UPDATE results r JOIN users u ON u.id = r.user_id " + set_clause
                + "WHERE r.id IN ({ids})",
                "pii snapshot refresh")
        finally:
            cur.close()
    except Exception:
        log.exception("pii snapshot refresh failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _requeue_recovered_pii():
    """Return step=5 rows to the queue once their owner has a usable name."""
    conn = None
    try:
        conn = _db_connect()
        cur = conn.cursor()
        try:
            # MySQL forbids LIMIT on a multi-table UPDATE, and forbids a
            # LIMIT subquery directly inside IN(...) — hence the single-table
            # UPDATE with the join wrapped in a derived table. CAST(...) keeps
            # the counter an integer; ->> alone yields a string and `+ 1`
            # would coerce it to a double (2.0).
            # Only unpark a row whose owner now HAS what it was parked for.
            # 2026-10-14: the rule used to be "owner has a first and last
            # name" - but a row parked as missing_pii:City,State is not
            # recovered by a name. 2,780 rows carried a reason naming a
            # field still empty on the profile, and all of them passed this
            # test, so every hour 2,000 went back to step 0, were picked up,
            # raised missing_pii again before opening a browser, and were
            # parked again: ~1,400 step-5 transitions a day of pure churn
            # (and the snapshot refresh above resets pii_requeues, so the
            # counter never stopped it). The reason text names the fields;
            # each named field must be non-empty on users before the row
            # moves. "Captcha" is never customer data, so it always moves.
            reason = "COALESCE(r2.data->>'$.pipeline_last_error', '')"
            # "State" is only recovered by a US state: a profile reading
            # "Germany" or "County Durham" is what parked the row in the
            # first place (require_us_state), so it must not be the thing
            # that unparks it. Codes and full names, upper-cased, from the
            # same table the brokers use.
            us_states = ", ".join(
                "'%s'" % v.upper().replace("'", "''")
                for v in list(_US_STATE_FULL.keys()) + list(_US_STATE_FULL.values()))
            field_ok = (
                # 2026-12-15: customer_email_consent is not a field anyone can
                # fill in - the owner forbade using the customer's e-mail for
                # e-mail-keyed brokers (see __removal.EMAIL_KEYED_BROKERS). Its
                # name contains "email", so the %Email% clause below would call
                # it recovered on every pass and loop the row 5 -> 0 -> 5 hourly.
                "  AND {r} NOT LIKE 'missing_pii:customer_email_consent%' "
                "  AND ({r} = '' OR {r} NOT LIKE 'missing_pii:%' OR ("
                "       ({r} NOT LIKE '%City%'       OR TRIM(COALESCE(u.city, '')) <> '') "
                "   AND ({r} NOT LIKE '%State%'      OR UPPER(TRIM(COALESCE(u.state, ''))) IN ({us})) "
                "   AND ({r} NOT LIKE '%Zip%'        OR TRIM(COALESCE(u.zip, '')) <> '') "
                "   AND ({r} NOT LIKE '%Address%'    OR TRIM(COALESCE(u.address, '')) <> '') "
                "   AND ({r} NOT LIKE '%Phone%'      OR TRIM(COALESCE(u.phone, '')) <> '') "
                "   AND ({r} NOT LIKE '%Email%'      OR TRIM(COALESCE(u.email, '')) <> '') "
                "   AND ({r} NOT LIKE '%Birth%'      OR u.birth_date IS NOT NULL OR COALESCE(u.age, 0) > 0) "
                "   AND ({r} NOT LIKE '%Age%'        OR u.birth_date IS NOT NULL OR COALESCE(u.age, 0) > 0) "
                "   )) "
            ).format(r=reason, us=us_states)
            # A reason of only "Captcha *" matches none of the field patterns
            # and so passes on its own; "City,State,Captcha *" still needs the
            # city and state. (An earlier draft let any mention of Captcha
            # through, which would have unparked three rows still missing
            # their address.)
            select_sql = (
                "SELECT r2.id FROM results r2 "
                "  JOIN users u ON u.id = r2.user_id "
                "WHERE r2.kind = 1 AND r2.step = 5 "
                "  AND TRIM(COALESCE(u.firstname, '')) <> '' "
                "  AND TRIM(COALESCE(u.lastname, '')) <> '' "
                "  AND CAST(COALESCE(r2.data->>'$.pii_requeues', 0) AS UNSIGNED) < %s "
                + field_ok
                + ("  AND " + _covered_by_a_plan("u.id", users_alias="u") + " "
                   if REMOVAL_PAID_USERS_ONLY else "")
                + "ORDER BY r2.id LIMIT %s"
            )
            _update_by_ids(
                conn, select_sql, (PII_REQUEUE_LIMIT, PII_REQUEUE_BATCH),
                "UPDATE results SET step = 0, "
                "    data = JSON_SET(COALESCE(data, '{}'), '$.pii_requeues', "
                "        CAST(COALESCE(data->>'$.pii_requeues', 0) AS UNSIGNED) + 1) "
                "WHERE id IN ({ids}) AND step = 5",
                "recovered-pii requeue")
        finally:
            cur.close()
    except Exception:
        log.exception("pii requeue failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _requeue_fixed_domains():
    """Give failed rows a second chance once their broker is PROVEN fixed.

    step=3 rows were terminal: after a broker script broke, every customer's
    row for that domain failed once and then sat there forever — even after
    the script was repaired (audited 2026-08-22: the arrests.org family and
    advancedbackgroundcheckscom kept 60-94 historical failures each while
    NEW rows for the same domains were succeeding). The proof-of-fix signal
    is simple: the same domain has a step=2 completion NEWER than the row's
    failure. Each row gets exactly one such retry ($.fixed_retry flag), so a
    broker that breaks again cannot loop its old failures."""
    conn = None
    try:
        conn = _db_connect()
        cur = conn.cursor()
        try:
            # Derived table keeps MySQL happy about selecting from the table
            # being updated; LIMIT bounds each pass.
            select_sql = (
                "SELECT r2.id FROM results r2 "
                "  JOIN users u ON u.id = r2.user_id "
                "WHERE r2.kind = 1 AND r2.step = 3 "
                "  AND COALESCE(r2.data->>'$.fixed_retry', 0) = 0 "
                # a row the broker answered (refused / needs verification) is
                # not a broken script; resubmitting it just gets the same reply
                "  AND COALESCE(r2.data->>'$.pipeline_last_error', '') NOT LIKE 'broker says %' "
                + ("  AND " + _covered_by_a_plan("u.id", users_alias="u") + " "
                   if REMOVAL_PAID_USERS_ONLY else "")
                + "  AND EXISTS (SELECT 1 FROM results s "
                "              WHERE s.target_domain = r2.target_domain "
                "                AND s.kind = 1 AND s.step = 2 "
                "                AND s.updated_at > r2.updated_at) "
                "ORDER BY r2.id LIMIT %s"
            )
            _update_by_ids(
                conn, select_sql, (PII_REQUEUE_BATCH,),
                "UPDATE results SET step = 0, "
                "    data = JSON_SET(COALESCE(data, '{}'), '$.fixed_retry', 1) "
                "WHERE id IN ({ids}) AND step = 3",
                "proven-fix retry")
        finally:
            cur.close()
    except Exception:
        log.exception("fixed-domain requeue failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _requeue_restored_modules():
    """Rows parked as step=4 'module_missing' whose script is present again.

    2026-10-27: forty broker scripts were missing from the VPS checkout twice
    this month; every row for them was marked step=4 module_missing - a
    terminal state nothing revisits - and stayed there after the files came
    back (cellrevealercom, callercentercom, arivifycom, ... 25 domains in the
    last week alone, all tracked in git). Once an hour, any such domain whose
    sites/<domain>.py exists gets its rows back in the queue."""
    conn = None
    try:
        sites_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
        conn = _db_connect()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT DISTINCT target_domain FROM results "
                "WHERE kind = 1 AND step = 4 "
                "  AND data->>'" + _ERR_KEY + "' = 'module_missing' "
                "  AND COALESCE(data->>'$.module_retry', 0) = 0")
            doms = [r[0] for r in cur.fetchall()]
        finally:
            cur.close()
        back = [d for d in doms if os.path.exists(os.path.join(sites_dir, d + ".py"))]
        if not back:
            return
        for i in range(0, len(back), 50):
            chunk = back[i:i + 50]
            placeholders = ",".join(["%s"] * len(chunk))
            _update_by_ids(
                conn,
                "SELECT id FROM results WHERE kind = 1 AND step = 4 "
                "  AND target_domain IN (" + placeholders + ") "
                "  AND data->>'" + _ERR_KEY + "' = 'module_missing' "
                "  AND COALESCE(data->>'$.module_retry', 0) = 0 "
                "ORDER BY id LIMIT %s",
                tuple(chunk) + (PII_REQUEUE_BATCH,),
                # $.module_retry is stamped as the row is requeued, so each row
                # gets exactly one go. Without it this pass had no memory: every
                # hour it re-selected the same rows it had requeued the hour
                # before, and rows whose script exists but refuses to run looped
                # for as long as the process stayed up.
                "UPDATE results SET step = 0, "
                "    data = JSON_SET(JSON_REMOVE(data, '" + _ERR_KEY + "', '" + _ERR_AT_KEY + "'), "
                "                    '$.module_retry', 1) "
                "WHERE id IN ({ids}) AND step = 4",
                "restored-module requeue (%d domain(s))" % len(chunk))
    except Exception:
        log.exception("restored-module requeue failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _probe_dead_domains():
    """One row per dead broker per day, at the FRONT of the queue.

    Selection reads each customer's rows in id order, so a domain's freshly
    created pending rows (high ids) can sit days behind hundreds of older
    rows — observed 2026-08-23: six rewritten brokers had waited 19h with
    zero attempts. The proven-fix retry can't help either: it needs a first
    success, which never comes if nothing gets attempted.

    So: for up to 20 domains per pass that have failures but NO success in
    the last 7 days, requeue the single OLDEST failed row (lowest id — the
    front of its owner's line). At most one probe per domain per day
    ($.probe_at). A repaired script turns its probe into the success that
    fires the full cascade; a still-broken one costs one attempt per day."""
    conn = None
    try:
        conn = _db_connect()
        cur = conn.cursor()
        try:
            # The per-row NOT EXISTS on p.data->>'$.probe_at' had no usable
            # index (it walked all kind=1 rows per candidate: 502k, measured).
            # The set of domains probed today is tiny, so fetch it once.
            select_sql = (
                "SELECT MIN(r2.id) AS id "
                "FROM results r2 JOIN users u ON u.id = r2.user_id "
                "WHERE r2.kind = 1 AND r2.step = 3 "
                "  AND r2.target_domain NOT IN ("
                # 2026-10-27: this looked only at step=0 rows, so the moment a
                # probe failed (step=3) its domain counted as unprobed again and
                # the next hourly pass requeued the same row: 20 domains x 24
                # runs a day, two browser attempts each (row 121958 ran 14
                # times on 26 Oct). A probe that succeeded is step=2 and its
                # domain is no longer dead, so 0/1/3 covers every row stamped
                # today and stays on the (kind, step, target_domain) index.
                "      SELECT DISTINCT p.target_domain FROM results p "
                "      WHERE p.kind = 1 AND p.step IN (0, 1, 3) "
                "        AND p.data->>'$.probe_at' = CAST(CURDATE() AS CHAR)) "
                + ("  AND " + _covered_by_a_plan("u.id", users_alias="u") + " "
                   if REMOVAL_PAID_USERS_ONLY else "")
                + "  AND NOT EXISTS (SELECT 1 FROM results s "
                "      WHERE s.target_domain = r2.target_domain "
                "        AND s.kind = 1 AND s.step = 2 "
                "        AND s.updated_at > NOW() - INTERVAL 7 DAY) "
                "GROUP BY r2.target_domain "
                "ORDER BY COUNT(*) DESC "
                "LIMIT 20"
            )
            _update_by_ids(
                conn, select_sql, (),
                "UPDATE results SET step = 0, "
                "    data = JSON_SET(COALESCE(data, '{}'), '$.probe_at', CAST(CURDATE() AS CHAR)) "
                "WHERE id IN ({ids}) AND step = 3",
                "dead-domain probe")
        finally:
            cur.close()
    except Exception:
        log.exception("dead-domain probe failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _update_by_ids(conn, select_sql, select_params, update_sql, label, chunk=200):
    """Select candidate ids with a plain (lock-free) SELECT, then UPDATE them
    by primary key in small committed chunks.

    2026-10-14: the four hourly maintenance statements were each written as
    one UPDATE ... WHERE id IN (SELECT ...) or UPDATE ... JOIN. InnoDB locks
    every row the WHERE examines for the life of the statement, and before
    today's (kind, step, target_domain) index those walked the whole queue:
    performance_schema showed the recovered-pii requeue averaging 137 s per
    run and the fixed-retry one 28 s, once an hour each. During those
    minutes every _claim_row in the workers waited on the same rows and
    timed out - 235 "Lock wait timeout" failures on 14 Oct, spread evenly
    across the day at the tick cadence - and the loop's "outer row error"
    count was those claims giving up. A consistent-read SELECT takes no
    locks; the UPDATE by id then holds only the rows it actually changes,
    for milliseconds."""
    cur = conn.cursor()
    try:
        cur.execute(select_sql, select_params)
        ids = [r[0] for r in cur.fetchall()]
    finally:
        cur.close()
    if not ids:
        return 0
    total = 0
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        cur = conn.cursor()
        try:
            cur.execute(update_sql.replace("{ids}", ",".join(["%s"] * len(part))), tuple(part))
            total += cur.rowcount
            conn.commit()
        finally:
            cur.close()
    log.info("%s: %d row(s) updated in %d chunk(s)", label, total, (len(ids) + chunk - 1) // chunk)
    return total


def maintenance_loop():
    """Worker 1 (the historically reserved slot): housekeeping.

    Runs stale-claim recovery immediately at startup — that is exactly when
    orphans from the previous run exist — then both tasks every interval.
    """
    _recover_stale_claims()
    _reap_all_chrome_at_startup()
    _refresh_stale_row_pii()
    _requeue_recovered_pii()
    _requeue_restored_modules()
    while True:
        time.sleep(MAINTENANCE_INTERVAL_SECONDS)
        _recover_stale_claims()
        _reap_old_chrome()
        _refresh_stale_row_pii()
        _requeue_recovered_pii()
        _requeue_fixed_domains()
        _probe_dead_domains()
        _requeue_restored_modules()
        # Tell the server what this process is (commit, solver key, balance)
        # so "what is the VPS actually running?" has an answer on the server.
        try:
            from lib.status_report import send_status
            send_status()
        except Exception:
            log.exception("status report failed")


# The only two brokers that drive the real desktop mouse/keyboard via
# pyautogui. Every other broker is pure DrissionPage: it talks to its own
# Chrome over a private debug port, so it neither needs window focus nor can
# it type into the wrong window. pyautogui is different — it types into
# whatever window has FOCUS. A plain mutex between the two pyautogui brokers
# is not enough: while one is typing a customer's details, any OTHER worker
# (or the scan loops) opening a new Chrome window steals focus on Windows,
# and the keystrokes land in that unrelated form. That is how "wrong data
# submitted" actually happens with parallel browsers.
#
# So desktop brokers run EXCLUSIVELY: a reader/writer gate where every
# browser-launching job holds the reader side, and a pyautogui broker (the
# writer) first blocks new jobs, then waits for in-flight ones to drain,
# runs alone on a quiet desktop, and everything resumes afterwards. Costs a
# few minutes of parallelism on the rare occasions these two brokers come up.
_DESKTOP_AUTOMATION_BROKERS = {"allantgroupcom", "digitalsegmentcom"}

DESKTOP_GATE_MAX_WAIT = _get_env_float("DESKTOP_GATE_MAX_WAIT", 600.0)
# How long a pyautogui job may HOLD the desktop before it is presumed wedged.
# The acquire was bounded in Oct; the hold never was, which is what actually
# froze the pool (see browser()). Generous: a real desktop row finishes in
# well under two minutes.
DESKTOP_GATE_MAX_HOLD = _get_env_float("DESKTOP_GATE_MAX_HOLD", 900.0)


class DesktopBusy(Exception):
    """The desktop gate could not be taken in time; the row goes back to the queue."""


class _DesktopGate:
    def __init__(self):
        self._cv = threading.Condition()
        self._readers = 0
        self._writers_waiting = 0
        self._writer_active = False
        self._writer_since = None

    @contextlib.contextmanager
    def browser(self):
        """Any job that may open/drive a browser window.

        2026-10-15: a reader used to wait while a writer was merely WAITING,
        which is the classic writer-preferring lock - and with the writer's
        wait now bounded at 600 s, it meant one queued pyautogui row could
        hold every new browser job for ten minutes while the two running
        browsers finished. On 15 Oct a digitalsegment row at 11:49 was
        followed by a dead pool and three rows that all started in the same
        second once the wait expired. Readers now yield only to an ACTIVE
        writer. The writer can therefore starve while browsers keep
        arriving; the loop below avoids that by not dispatching a desktop
        row while browser rows are in flight, and the bounded wait requeues
        it rather than failing it if it still loses.
        """
        with self._cv:
            deadline = time.time() + DESKTOP_GATE_MAX_WAIT
            while self._writer_active:
                # 2026-12-04: this wait was unbounded, and the writer's hold
                # was never bounded either. digitalsegmentcom took the gate,
                # hung inside pyautogui typing, and _writer_active stayed True
                # forever: the stall dumps at 00:00, 00:26 and 00:51 on 1 Dec
                # each show four workers parked on this line and one inside
                # digitalsegmentcom's fill_input_data. Abandoning the row's
                # future does not clear the flag - nothing can kill the
                # thread - so the whole pool, spare threads included, was dead
                # until someone restarted the process. A writer that has held
                # the desktop past the cap is treated as abandoned.
                held = time.time() - (self._writer_since or time.time())
                if held > DESKTOP_GATE_MAX_HOLD:
                    log.error("desktop gate: writer has held it for %.0fs "
                              "(cap %.0fs) and is presumed wedged - reclaiming "
                              "so browser jobs can run", held, DESKTOP_GATE_MAX_HOLD)
                    self._writer_active = False
                    self._writer_since = None
                    self._cv.notify_all()
                    break
                left = deadline - time.time()
                if left <= 0:
                    raise DesktopBusy(
                        "a desktop job has held the gate for %.0fs; this row "
                        "goes back to the queue" % held)
                self._cv.wait(timeout=min(left, 5.0))
            self._readers += 1
        try:
            yield
        finally:
            with self._cv:
                self._readers -= 1
                self._cv.notify_all()

    @contextlib.contextmanager
    def desktop(self, max_wait=None):
        """A pyautogui job that needs the whole desktop to itself.

        Bounded wait (2026-10-14). A browser job that hangs inside a broker
        never releases its reader slot - a stuck future cannot be killed, only
        abandoned - so a writer waiting for readers to reach zero waited
        forever. And while a writer is waiting, browser() makes every NEW job
        wait too. One hung thread plus one queued desktop job therefore
        wedged the whole pool: on the afternoon of 14 Oct throughput fell to
        a handful of rows an hour and then to nothing, with the main loop
        still ticking. A writer that cannot get the desktop in max_wait gives
        up with DesktopBusy; the caller puts the row back (step 0), and the
        readers behind it are released.
        """
        if max_wait is None:
            max_wait = DESKTOP_GATE_MAX_WAIT
        deadline = time.time() + max_wait
        with self._cv:
            self._writers_waiting += 1
            try:
                while self._readers or self._writer_active:
                    left = deadline - time.time()
                    if left <= 0:
                        raise DesktopBusy(
                            "desktop not free after %.0fs: %d browser job(s) still hold it"
                            % (max_wait, self._readers))
                    self._cv.wait(timeout=min(left, 5.0))
            finally:
                self._writers_waiting -= 1
                self._cv.notify_all()
            self._writer_active = True
            self._writer_since = time.time()
        try:
            yield
        finally:
            with self._cv:
                self._writer_active = False
                self._writer_since = None
                self._cv.notify_all()


_desktop_gate = _DesktopGate()

# Users with a removal currently running, so two rows for the same user are
# never processed at the same time (keeps per-user pacing meaningful and
# avoids a user's own tasks racing each other).
_inflight_users = set()
_inflight_lock = threading.Lock()

# How many workers may sit on the SAME broker at once.
#
# 2026-12-07: four stall dumps between 00:00 and 02:00, and in every one most
# of the five slots were inside a single broker - three on
# privatenumbercheckercom, three on buyerlinkcom, two on privateeyecom. One
# slow or unresponsive site therefore took the whole pool with it and nothing
# finished for 12 to 25 minutes at a stretch. There was a guard for this
# shape per USER (one row at a time) but none per broker, even though a
# broker is the thing that actually hangs. Rows for a capped broker are kept
# for the next pass exactly like paced rows, so nothing is dropped - the
# slots go to other brokers meanwhile.
REMOVAL_MAX_PER_DOMAIN = max(1, _get_env_int("REMOVAL_MAX_PER_DOMAIN", 2))
_inflight_domains = {}


def _domain_slot_take(domain):
    """Reserve a slot for this broker. False when it is already at the cap."""
    with _inflight_lock:
        if _inflight_domains.get(domain, 0) >= REMOVAL_MAX_PER_DOMAIN:
            return False
        _inflight_domains[domain] = _inflight_domains.get(domain, 0) + 1
        return True


def _domain_slot_release(domain):
    with _inflight_lock:
        n = _inflight_domains.get(domain, 0) - 1
        if n > 0:
            _inflight_domains[domain] = n
        else:
            _inflight_domains.pop(domain, None)

# A broker crash is NOT a result. Previously every exception went straight to
# step=3 — the same step as "person not found on that site" — so customer
# reports counted CAPTCHA hiccups and site redesigns as completed checks.
# Now a crashed row is requeued (step=0) until the same DOMAIN has crashed
# DOMAIN_CRASHES_BEFORE_GIVEUP times today; only then do we conclude the
# broker script itself is broken and record step=3 (reason=broker_raised),
# so a genuinely broken script still cannot loop forever.
DOMAIN_CRASHES_BEFORE_GIVEUP = _get_env_int("DOMAIN_CRASHES_BEFORE_GIVEUP", 3)
REMOVAL_TRANSIENT_RETRIES = _get_env_int("REMOVAL_TRANSIENT_RETRIES", 1)


def _is_transient_dom_error(e):
    """DrissionPage errors that mean 'the page was not ready', not 'the script
    is wrong': worth one immediate retry in a fresh browser."""
    return type(e).__name__ in ("ElementNotFoundError", "NoRectError",
                                "ElementLostError", "JavaScriptError",
                                "PageDisconnectedError", "TimeoutError")
_domain_crashes = {"date": None, "counts": {}}
_domain_crashes_lock = threading.Lock()


def _note_domain_crash(domain):
    """Count today's crashes for one broker domain; returns the new count."""
    import datetime
    today = datetime.date.today().isoformat()
    with _domain_crashes_lock:
        if _domain_crashes["date"] != today:
            _domain_crashes["date"] = today
            _domain_crashes["counts"] = {}
        n = _domain_crashes["counts"].get(domain, 0) + 1
        _domain_crashes["counts"][domain] = n
        return n


def _domain_crash_count(domain):
    """Today's crash count for one domain (0 when none)."""
    import datetime
    with _domain_crashes_lock:
        if _domain_crashes["date"] != datetime.date.today().isoformat():
            return 0
        return _domain_crashes["counts"].get(domain, 0)


# 2026-10-27: DOMAIN_CRASHES_BEFORE_GIVEUP stopped a broken broker from
# requeueing its rows, but not from being selected: once a script was broken
# the worker still ran every one of its queued rows, two browser attempts
# each, straight into step=3. On 26 Oct the fifteen worst domains took ~900
# such runs (truepeoplesearchinfo 113, propeoplesearchcom 94, ...) - about a
# fifth of the day's worker time - for 81 removals in total. A domain that
# has crashed GIVEUP times today with no success today is now held out of
# selection until midnight; a success today (the daily probe, a repaired
# script) lifts the hold.
_domain_ok_today = {"date": None, "domains": set()}


def _note_domain_success(domain):
    import datetime
    today = datetime.date.today().isoformat()
    with _domain_crashes_lock:
        if _domain_ok_today["date"] != today:
            _domain_ok_today["date"] = today
            _domain_ok_today["domains"] = set()
        _domain_ok_today["domains"].add(domain)


def _tripped_domains():
    """Domains whose script is broken *today*: GIVEUP crashes, no success."""
    import datetime
    today = datetime.date.today().isoformat()
    with _domain_crashes_lock:
        if _domain_crashes["date"] != today:
            return set()
        ok = _domain_ok_today["domains"] if _domain_ok_today["date"] == today else set()
        return {d for d, n in _domain_crashes["counts"].items()
                if n >= DOMAIN_CRASHES_BEFORE_GIVEUP and d not in ok}


# 2026-10-27: the 2captcha balance hit zero on 25 Oct. Every captcha broker
# then raised ApiException ERROR_ZERO_BALANCE, which the crash policy treated
# like any other broker fault: 197 rows went to step=3 on 26 Oct and showed
# in customer reports as failed removals. An empty captcha account is a
# service outage, not a broker result: the row is requeued untouched and
# every captcha-using broker is held out of selection for a while, so the
# queue is not burned through while the balance is empty. One retry per
# hold window notices when it has been topped up.
_CAPTCHA_OUTAGE_MARKERS = ("ERROR_ZERO_BALANCE", "ERROR_KEY_DOES_NOT_EXIST",
                           "ERROR_WRONG_USER_KEY", "ERROR_IP_NOT_ALLOWED",
                           "ERROR_IP_BLOCKED")
CAPTCHA_OUTAGE_HOLD_SECONDS = _get_env_float("CAPTCHA_OUTAGE_HOLD_SECONDS", 1800.0)
# 2026-10-30: the 29 Oct log shows the balance empty from 03:44 to midnight and
# a fixed 30-minute hold probing it 40 times over the day - 251 browser launches
# that could only fail, because every worker free when a window opened grabbed a
# captcha row before the first failure re-armed the hold. The wait now doubles
# each time the probe finds the service still down (30m, 1h, 2h, capped at 4h)
# and resets the moment a captcha broker succeeds, so an outage that lasts a day
# costs a handful of attempts instead of hundreds, while a balance topped up at
# noon is still noticed within the hour.
CAPTCHA_OUTAGE_HOLD_MAX_SECONDS = _get_env_float("CAPTCHA_OUTAGE_HOLD_MAX_SECONDS", 14400.0)
_captcha_hold = {"until": 0.0, "why": "", "wait": 0.0, "seen": set()}
_CAPTCHA_DOMAINS_CACHE = None


def _stamp_captcha_outage(conn, row_id):
    """Requeue a row the captcha service failed, leaving a trace."""
    cur = conn.cursor()
    try:
        _execute_with_lock_retry(
            cur,
            "UPDATE results SET step = 0, "
            "  data = JSON_SET(COALESCE(data, '{}'), '$.captcha_outage_at', NOW()) "
            "WHERE id = %s",
            (row_id,))
        conn.commit()
    except Exception:
        log.exception("captcha outage stamp failed id=%s; plain requeue instead", row_id)
        _set_step(conn, row_id, 0)
    finally:
        cur.close()


def _is_captcha_outage(exc):
    text = type(exc).__name__ + ": " + str(exc)
    return any(m in text for m in _CAPTCHA_OUTAGE_MARKERS)


def _captcha_domains():
    """Brokers whose script can reach a captcha solver, discovered once from
    sites/ the way _email_broker_domains is. Static discovery can only see
    what the source says; _note_captcha_outage adds any broker that proves it
    at runtime, so a path this list has not heard of is still held after its
    first failure."""
    global _CAPTCHA_DOMAINS_CACHE
    if _CAPTCHA_DOMAINS_CACHE is None:
        found = set()
        sites_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
        try:
            for fname in os.listdir(sites_dir):
                if not fname.endswith(".py"):
                    continue
                try:
                    with open(os.path.join(sites_dir, fname), "r", encoding="utf-8", errors="ignore") as f:
                        body = f.read()
                except OSError:
                    continue
                # 2026-11-11: this matched 124 scripts and missed the ones that
                # actually run. alaskaarrestsorg produced 733 captcha-outage
                # requeues on 10 Nov and was never held, because it reaches
                # 2captcha through run_arrests_org_optout; fastbackgroundcheck
                # and socialcatfish go through lib.captcha.get_solver(); the
                # infopay family through run_infopay_optout. Every path a
                # script can take to a solver is listed here, and a retired
                # script is left out so the count means something.
                if "raise NotImplementedError" in body:
                    continue
                if ("TwoCaptcha(" in body or "solve_image_captcha_element(" in body
                        or "set_turnstile_response(" in body or "get_solver(" in body
                        or "run_arrests_org_optout" in body or "run_infopay_optout" in body):
                    found.add(fname[:-3])
        except OSError:
            log.exception("could not scan sites/ for captcha brokers")
        _CAPTCHA_DOMAINS_CACHE = found
        log.info("captcha brokers discovered: %d", len(found))
    return _CAPTCHA_DOMAINS_CACHE


def _note_captcha_outage(exc, domain):
    """Start (or extend) a hold; log once per hold so the cause is visible."""
    now = time.time()
    fresh = now >= _captcha_hold["until"]
    if fresh:
        # A probe went out and the service is still down: wait twice as long
        # before the next one. A first outage starts at the base wait.
        prev = _captcha_hold["wait"]
        wait = min(CAPTCHA_OUTAGE_HOLD_MAX_SECONDS,
                   prev * 2 if prev else CAPTCHA_OUTAGE_HOLD_SECONDS)
        _captcha_hold["wait"] = wait
    else:
        wait = _captcha_hold["wait"] or CAPTCHA_OUTAGE_HOLD_SECONDS
    _captcha_hold["until"] = now + wait
    _captcha_hold["why"] = _why(exc)
    # Whatever the static scan thought, this broker just proved it needs the
    # solver. Hold it by name from here on.
    if domain and domain not in _captcha_hold["seen"]:
        _captcha_hold["seen"].add(domain)
        if domain not in _captcha_domains():
            log.warning("captcha broker not in the discovered set, holding it by name: %s", domain)
    if fresh:
        log.warning("CAPTCHA SERVICE UNUSABLE (%s on %s): holding %d captcha broker(s) "
                    "out of selection for %.0f min - check the 2captcha balance/key",
                    _captcha_hold["why"], domain, len(_captcha_domains()),
                    wait / 60.0)


def _captcha_held_domains():
    if time.time() >= _captcha_hold["until"]:
        return set()
    return _captcha_domains() | _captcha_hold["seen"]


def _process_removal_row(row):
    """Run ONE removal end-to-end on its own DB connection.

    mysql-connector connections are not thread-safe, so each worker opens a
    short-lived connection for its claim/step writes rather than sharing the
    tick's connection.
    """
    user_id_str = str(row["user_id"])
    conn = None
    try:
        conn = _db_connect()
        if not _claim_row(conn, row["id"], kind=1, require_planable=True):
            return

        socketio.emit("progress", {
            "id": row["id"], "user_id": row["user_id"],
            "target_domain": row["target_domain"], "kind": 1,
        }, room=str(row["user_id"]))

        needs_desktop = row["target_domain"] in _DESKTOP_AUTOMATION_BROKERS
        try:
            gate = _desktop_gate.desktop() if needs_desktop else _desktop_gate.browser()
            with gate:
                # 2026-10-03: in the 24 Sep-2 Oct logs ~440 crashes/day were
                # DrissionPage element-timing errors on brokers that succeed
                # 60-70% of the time (acbjcom, accudatacom, archivescom, ...).
                # Each crash cost a full day: requeued and retried tomorrow.
                # Retry transient DOM errors once right away, in a fresh
                # browser, before counting a crash.
                attempt = 0
                # Forget any sent-mail evidence a previous row on this thread
                # left behind, so nothing can be filed under the wrong customer.
                try:
                    from lib.email_sender import take_last_sent_evidence
                    take_last_sent_evidence()
                except Exception:
                    pass
                while True:
                    try:
                        path = removal_dispatch(
                            socketio, row["target_domain"], row["site_url"],
                            row["id"], row["user_id"],
                            row["email"], row["firstname"], row["lastname"],
                            row["city"], row["zip"], row["state"], row["age"],
                            row["address"], row["phone"],
                            row["birth_day"], row["birth_month"], row["birth_year"],
                            row["area_code"], row["street"], row["county"],
                        )
                        break
                    except Exception as e:
                        # No second attempt once the domain has tripped today:
                        # it only doubles the cost of a known-broken script.
                        if (attempt < REMOVAL_TRANSIENT_RETRIES and _is_transient_dom_error(e)
                                and _domain_crash_count(row["target_domain"]) < DOMAIN_CRASHES_BEFORE_GIVEUP):
                            attempt += 1
                            log.info("transient %s on %s id=%s — retrying (%d/%d)",
                                     type(e).__name__, row["target_domain"], row["id"],
                                     attempt, REMOVAL_TRANSIENT_RETRIES)
                            time.sleep(2)
                            continue
                        raise
            _set_step(conn, row["id"], 2)
            _note_domain_success(row["target_domain"])
            if _captcha_hold["wait"] and row["target_domain"] in _captcha_domains():
                # The service answered: drop the backoff so the next outage
                # starts from the base wait rather than hours.
                _captcha_hold["wait"] = 0.0
                _captcha_hold["until"] = 0.0
            socketio.emit("complete", {
                "id": row["id"], "user_id": row["user_id"],
                "target_domain": row["target_domain"], "kind": 1,
            }, room=str(row["user_id"]))
            if not path:
                # 2026-12-16: 78 e-mail scripts return None. If this thread sent
                # a mail for this row, send_email saved it as a .eml - that is
                # the evidence, and it is what the customer's report shows.
                try:
                    from lib.email_sender import take_last_sent_evidence
                    path = take_last_sent_evidence()
                except Exception:
                    path = None
            if path and os.path.exists(path):
                upload_file_to_server(
                    REMOVAL_UPLOAD_URL_TEMPLATE.format(
                        domain=row["target_domain"], user_id=row["user_id"]),
                    path,
                )
            else:
                # The broker "succeeded" but produced no evidence file — the
                # screenshot call failed and was swallowed inside the script.
                # The removal itself was performed, so step=2 stands, but this
                # must be loudly visible: evidence is what customer reports
                # (and dispute defences) are built on.
                log.warning(
                    "removal id=%s domain=%s user=%s completed WITHOUT evidence (path=%r)",
                    row["id"], row["target_domain"], row["user_id"], path)
            last_removal_processed_at.set(user_id_str, time.time())
        except RemovalModuleMissing:
            # The sites/<domain>.py file is genuinely absent from this
            # checkout. Recoverable: the file can come back (it has twice).
            _set_step(conn, row["id"], 4, "module_missing")
            # Don't update the pacing timer — a missing-module
            # "skip" shouldn't burn this user's rate window.
        except NotImplementedError as e:
            # 2026-10-28: this used to be stored as "module_missing" too, so a
            # broker we deliberately retired (31 of them: seized domains,
            # parked domains, forms that now demand an SSN) was indistinguishable
            # from a file that had gone walkabout. The restored-module requeue
            # then saw sites/<domain>.py sitting right there, put the rows back,
            # and the stub raised again - 6,689 step-4 writes for 2,059 rows in
            # one morning. The reason now carries the retirement note the script
            # itself documents, and nothing requeues it.
            _set_step(conn, row["id"], 4, "retired: " + str(e)[:180])
        except IncompletePII as e:
            _set_step(conn, row["id"], 5, "missing_pii:" + ",".join(e.args[0]))
        except CCPADailyLimitReached as e:
            # Boundary race: quota filled between selection and dispatch.
            # Leave at step=0; selection excludes this domain from the next
            # tick onward, and the counter resets at midnight.
            _set_step(conn, row["id"], 0)
            log.info("ccpa throttle: id=" + str(row["id"]) + " " + str(e))
            # 2026-10-10: also advance this customer's pacing clock. Without
            # it a throttled row left the user instantly eligible again, so
            # the next tick picked another of their e-mail rows and threw it
            # away too — the loop spun as fast as the tick, not once per
            # pacing interval.
            last_removal_processed_at.set(user_id_str, time.time())
        except DesktopBusy as e:
            log.warning("removal row id=%s %s: %s — requeued", row["id"], row["target_domain"], e)
            _set_step(conn, row["id"], 0)
            last_removal_processed_at.set(user_id_str, time.time())
        except BrowserLaunchTimeout as e:
            # Chrome, not the broker. Counting this as a domain crash would
            # trip three innocent brokers off the selection for the rest of
            # the day every time the machine got busy.
            log.warning("removal row id=%s %s: %s — requeued", row["id"], row["target_domain"], e)
            _set_step(conn, row["id"], 0)
            last_removal_processed_at.set(user_id_str, time.time())
        except Exception as e:
            if _is_captcha_outage(e):
                _note_captcha_outage(e, row["target_domain"])
                # Not _set_step(..., 0): the row is already step=0 and has no
                # error keys, so that UPDATE changes nothing and MySQL leaves
                # updated_at alone. 1,221 outage requeues on 10 Nov left 196
                # traces in the table - the outage was invisible to anything
                # reading the database, the watchdog included. Stamping the
                # row makes every requeue a real write, so the churn can be
                # counted from here as well as from the VPS log.
                _stamp_captcha_outage(conn, row["id"])
                log.info("captcha outage: id=%s %s requeued untouched", row["id"], row["target_domain"])
                last_removal_processed_at.set(user_id_str, time.time())
                return
            log.exception("removal row failed id=%s", row["id"])
            crashes = _note_domain_crash(row["target_domain"])
            if crashes < DOMAIN_CRASHES_BEFORE_GIVEUP:
                _set_step(conn, row["id"], 0)
                log.info("broker crash %d/%d today for %s — row id=%s requeued",
                         crashes, DOMAIN_CRASHES_BEFORE_GIVEUP,
                         row["target_domain"], row["id"])
            else:
                _set_step(conn, row["id"], 3, _why(e))
            last_removal_processed_at.set(user_id_str, time.time())
    except Exception:
        log.exception("removal outer row error id=%s", row.get("id"))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                log.exception("conn.close failed (removal worker)")
        with _inflight_lock:
            _inflight_users.discard(user_id_str)
        _domain_slot_release(row["target_domain"])


_ccpa_exclusion_logged = [0]  # how many brokers were excluded last tick (log on change)
_held_logged = [set()]        # tripped/captcha-held set as last logged


_watchdog_beats = {}
_watchdog_lock = threading.Lock()


def _watchdog_beat(name):
    with _watchdog_lock:
        _watchdog_beats[name] = time.time()


def _watchdog_start(name, max_silence):
    """2026-10-10: if a loop stops ticking for max_silence seconds the process
    exits with code 3 so start.bat restarts it. On 8-9 Oct the removal loop
    sat silent for 30+ hours while housekeeping kept logging, so nothing
    looked wrong from outside."""
    _watchdog_beat(name)

    def _run():
        while True:
            time.sleep(60)
            with _watchdog_lock:
                last = _watchdog_beats.get(name, 0)
            silence = time.time() - last
            if silence > max_silence:
                # No logging here: if the freeze IS a logging deadlock, a
                # log.critical() blocks on the handler lock and this exit
                # never happens (16 Oct: 45 minutes of silence, no restart).
                # Write straight to the real console and a plain file.
                msg = "WATCHDOG: %s loop silent for %.0fs (> %.0fs) - exiting for restart\n" % (name, silence, max_silence)
                try:
                    _ORIG_STDERR.write(msg); _ORIG_STDERR.flush()
                except Exception:
                    pass
                try:
                    import traceback as _tb
                    with open(os.path.join(_LOG_DIR, "watchdog-exit.txt"), "a", encoding="utf-8") as fh:
                        fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg)
                        names = {t.ident: t.name for t in threading.enumerate()}
                        for ident, frame in sys._current_frames().items():
                            fh.write("=== thread %s\n%s\n" % (names.get(ident, ident), "".join(_tb.format_stack(frame))))
                except Exception:
                    pass
                os._exit(3)

    threading.Thread(target=_run, name="watchdog-" + name, daemon=True).start()


def process_groups_removal():
    """Worker 2: removal loop - a continuously refilled pool.

    Selection excludes CCPA email brokers once today's global email budget is
    spent, and rows are dispatched onto a small worker pool
    (REMOVAL_CONCURRENCY), at most one in-flight row per user. Atomic CAS
    claiming is kept, so this also stays safe if multiple instances ever run.

    2026-10-15: the loop used to dispatch a batch of up to 24 rows and then
    wait for ALL of them before fetching again. Rows take a median 114 s but
    a p90 of 326 s and occasionally an hour (14 Oct log), so each batch ran
    at the speed of its slowest row: 225 removals/hour overnight when the
    queue was full of quick brokers, then 4/hour by mid-morning with 5,462
    rows still pending and nothing claimed - one straggler, five idle
    threads. Now a slot is refilled the moment a row finishes; the fetch
    runs when there is a free slot and the queue is empty or stale.
    """
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=REMOVAL_CONCURRENCY + 3, thread_name_prefix="removal-worker")
    row_timeout = _get_env_float("REMOVAL_ROW_TIMEOUT_SECONDS", 1800.0)
    refetch_every = _get_env_float("REMOVAL_REFETCH_SECONDS", 30.0)
    stall_after = _get_env_float("REMOVAL_STALL_DUMP_SECONDS", 600.0)
    _watchdog_start("removal", _get_env_float("REMOVAL_WATCHDOG_SECONDS", 2700.0))

    inflight = {}          # future -> (row, started_at); only live rows
    queue = []             # fetched rows not yet dispatched
    last_fetch = 0.0
    last_progress = time.time()
    stall_dumped = False

    def _settle(row, step, reason=None):
        try:
            c2 = _db_connect()
            try:
                _set_step(c2, row["id"], step, reason)
            finally:
                c2.close()
        except Exception:
            log.exception("could not settle row id=%s", row.get("id"))

    while True:
        try:
            now = time.time()

            # 1) finished rows free their slot
            done = [f for f in list(inflight) if f.done()]
            for f in done:
                inflight.pop(f, None)
                if f.exception() is not None:
                    log.error("removal worker crashed: %r", f.exception())
            if done:
                last_progress = now
                stall_dumped = False
                _watchdog_beat("removal")

            # 2) rows past the row timeout are abandoned. A future that can
            #    still be cancelled never started and simply goes back to the
            #    queue; one that refuses is wedged inside a broker and counts
            #    as a failure. Its thread stays stuck (nothing can kill it) -
            #    the pool's three spare threads exist for exactly that, and the
            #    chrome reaper usually unblocks it within three hours.
            for f, (row, t0) in list(inflight.items()):
                if now - t0 <= row_timeout:
                    continue
                inflight.pop(f, None)
                never_started = f.cancel()
                with _inflight_lock:
                    _inflight_users.discard(str(row["user_id"]))
                _domain_slot_release(row["target_domain"])
                if never_started:
                    _settle(row, 0)
                    log.warning("removal: row id=%s %s never started in %.0fs - requeued",
                                row["id"], row["target_domain"], row_timeout)
                else:
                    _settle(row, 3, "worker timeout after %ds on %s" % (row_timeout, row["target_domain"]))
                    log.warning("removal: row id=%s %s stuck for %.0fs - abandoned",
                                row["id"], row["target_domain"], row_timeout)

            # 3) a pool with work in flight and no completion for a long time
            #    explains itself once per stall
            # Only dump when every slot is busy. One slow broker with four
            # idle workers is not a stall, and treating it as one produced 21
            # dumps in three days (17-19 Oct) that all read "1 row in flight"
            # with the other workers parked in thread.py:_worker.
            if (len(inflight) >= REMOVAL_CONCURRENCY and not stall_dumped
                    and now - last_progress > stall_after):
                _dump_all_threads("removal: all %d slots busy, none finished in %.0fs"
                                  % (len(inflight), now - last_progress))
                stall_dumped = True

            # 4) refill free slots
            slots = REMOVAL_CONCURRENCY - len(inflight)
            if slots > 0 and (not queue or now - last_fetch >= refetch_every):
                doms = _email_broker_domains()
                spent = set()
                if ccpa_global_quota_reached():
                    spent |= doms["ccpa"]
                if direct_send_quota_reached():
                    spent |= doms["direct"]
                if len(spent) != _ccpa_exclusion_logged[0]:
                    if spent:
                        log.info("e-mail budget spent — excluding %d e-mail broker(s) "
                                 "from selection until midnight", len(spent))
                    else:
                        log.info("e-mail budgets reset — e-mail brokers back in selection")
                    _ccpa_exclusion_logged[0] = len(spent)
                held = _tripped_domains() | _captcha_held_domains()
                if held != _held_logged[0]:
                    log.info("holding %d broker(s) out of selection: %d tripped today, %d captcha-held",
                             len(held), len(_tripped_domains()), len(_captcha_held_domains()))
                    _held_logged[0] = held
                conn = _db_connect()
                try:
                    queue = get_pending_removal(conn, exclude_domains=tuple(spent | held))
                finally:
                    conn.close()
                last_fetch = time.time()
                log.info("removal fetch: %d rows (in flight %d, concurrency=%d)",
                         len(queue), len(inflight), REMOVAL_CONCURRENCY)
                if not queue and not inflight:
                    _watchdog_beat("removal")  # idle is fine; wedged is not
            # A row skipped here is NOT consumed: it goes back in the queue.
            # 2026-10-19: this used to queue.pop(0) every row it looked at, so
            # a pass that paced out all of them emptied the queue, "not queue"
            # was true on the next iteration, and the loop re-ran the
            # selection ~6 s later for the same 52 rows. Three days of logs:
            # 15,189 fetches that dispatched nothing against 472 that filled
            # four slots. Keeping them means the next fetch waits the full
            # REMOVAL_REFETCH_SECONDS, as intended.
            kept = []
            held_now = _tripped_domains() | _captcha_held_domains()
            for idx, row in enumerate(queue):
                if slots <= 0:
                    kept.extend(queue[idx:])
                    break
                if row["target_domain"] in _DESKTOP_AUTOMATION_BROKERS and inflight:
                    kept.append(row)    # needs the whole desktop; wait for a quiet pool
                    continue
                if row["target_domain"] in held_now:
                    continue            # dropped: script tripped today or captcha outage
                user_id_str = str(row["user_id"])
                last_ts = last_removal_processed_at.get_value(user_id_str)
                # Pacing spreads one customer's 413 rows over seven days (one
                # row per ~24 min). A customer on REMOVAL_PRIORITY_USERS is
                # there because the owner wants them finished fast; with the
                # standard pacing Matthew Haugh got five rows in six hours on
                # 16 Oct, two of them in the two-hour window before the daily
                # e-mail budgets were spent by everyone else. Priority users
                # pace at REMOVAL_PRIORITY_MIN_INTERVAL instead (60 s): still
                # one row at a time, but back to back.
                interval = (_PRIORITY_MIN_INTERVAL if row["user_id"] in _PRIORITY_USERS
                            else REMOVAL_MIN_INTERVAL_SECONDS)
                if last_ts and (time.time() - last_ts) < interval:
                    kept.append(row)    # paced; try again on the next pass
                    continue
                with _inflight_lock:
                    if user_id_str in _inflight_users:
                        kept.append(row)   # one row per user at a time
                        continue
                    _inflight_users.add(user_id_str)
                if not _domain_slot_take(row["target_domain"]):
                    with _inflight_lock:
                        _inflight_users.discard(user_id_str)
                    kept.append(row)       # broker already at its cap
                    continue
                inflight[pool.submit(_process_removal_row, row)] = (row, time.time())
                slots -= 1
            queue = kept

            # 5) wait for the next completion, briefly
            if inflight:
                concurrent.futures.wait(list(inflight), timeout=5.0,
                                        return_when=concurrent.futures.FIRST_COMPLETED)
            else:
                time.sleep(LOOP_IDLE_SLEEP_SECONDS)
        except Exception:
            log.exception("removal tick failed")
            time.sleep(LOOP_IDLE_SLEEP_SECONDS)


def process_groups_face_removal():
    """Worker 3: face-removal loop."""
    while True:
        conn = None
        try:
            conn = _db_connect()
            data = get_pending_face_removal(conn)
            if data:
                log.info("face_removal tick: %d rows", len(data))
                for row in data:
                    try:
                        if not _claim_row(conn, row["id"], kind=4):
                            continue
                        socketio.emit("progress", {
                            "id": row["id"], "user_id": row["user_id"],
                            "target_domain": row["target_domain"], "kind": 4,
                        }, room=str(row["user_id"]))
                        try:
                            with _desktop_gate.browser():
                                path = face_removal(
                                    socketio, row["target_domain"], row["id"], row["user_id"],
                                    row.get("email") or "",
                                    row.get("face_filename") or "",
                                    run_mode="non-headless",
                                )
                            _set_step(conn, row["id"], 2)
                            socketio.emit("complete", {
                                "id": row["id"], "user_id": row["user_id"],
                                "target_domain": row["target_domain"], "kind": 4,
                            }, room=str(row["user_id"]))
                            if path:
                                upload_file_to_server(
                                    FACE_REMOVAL_UPLOAD_URL_TEMPLATE.format(
                                        domain=row["target_domain"], user_id=row["user_id"]),
                                    path,
                                )
                            log.info("face_removal ok id=%s user=%s domain=%s",
                                     row["id"], row["user_id"], row["target_domain"])
                            try:
                                cur = conn.cursor()
                                try:
                                    cur.execute(
                                        "UPDATE users SET face_manual_removed = 1 WHERE id = %s",
                                        (row["user_id"],),
                                    )
                                    conn.commit()
                                finally:
                                    cur.close()
                            except Exception:
                                log.exception("face_removal users update failed user=%s", row["user_id"])
                        except Exception as e:
                            log.exception("face_removal row failed id=%s", row["id"])
                            _set_step(conn, row["id"], 3, _why(e))
                    except Exception:
                        log.exception("face_removal outer row error id=%s", row.get("id"))
        except Exception:
            log.exception("face_removal tick failed")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.exception("conn.close failed (face_removal)")
        time.sleep(LOOP_IDLE_SLEEP_SECONDS)


# ----- worker entry ---------------------------------------------------------

def runs(x):
    if x == 0:
        process_groups()
    elif x == 1:
        # Historically ran google_scan (now pumped from process_groups()).
        # Reused for housekeeping: stale-claim recovery + chrome reaper.
        maintenance_loop()
    elif x == 2:
        process_groups_removal()
    elif x == 3:
        process_groups_face_removal()
    elif x == 5:
        # 2026-10-06: reads the confirmation mailbox over IMAP every 15 min:
        # bounces -> row failed + address blacklisted; stray confirmation
        # links -> opened. See lib/mailbox_sweep.py.
        from lib.mailbox_sweep import sweep_loop
        sweep_loop(_db_connect, interval=_get_env_int("MAILBOX_SWEEP_INTERVAL", 900))
    else:
        ssl_context = None
        if SOCKET_SERVER_USE_SSL:
            # Say which file is missing rather than dying inside the server with
            # a FileNotFoundError that names a path nobody set on purpose.
            missing = [n for n, v in (("SOCKET_SERVER_SSL_CERT", SOCKET_SERVER_SSL_CERT),
                                      ("SOCKET_SERVER_SSL_KEY", SOCKET_SERVER_SSL_KEY))
                       if not v or not os.path.exists(v)]
            if missing:
                log.error("SOCKET_SERVER_USE_SSL is on but %s %s not usable — "
                          "starting the socket server without TLS",
                          " and ".join(missing), "is" if len(missing) == 1 else "are")
            else:
                ssl_context = (SOCKET_SERVER_SSL_CERT, SOCKET_SERVER_SSL_KEY)
        socketio.run(
            app,
            port=SOCKET_SERVER_PORT,
            host=SOCKET_SERVER_HOST,
            ssl_context=ssl_context,
            debug=False,
        )


if "--reset-claims" in sys.argv:
    _conn = _db_connect()
    try:
        _cur = _conn.cursor()
        try:
            _cur.execute("UPDATE results SET step = 0 WHERE step = 1")
            _conn.commit()
            log.warning("--reset-claims: reset %d step=1 rows back to step=0", _cur.rowcount)
        finally:
            _cur.close()
    finally:
        _conn.close()


if __name__ == "__main__":
    # 2026-12-15: say what this build is before doing any work. The commit,
    # the solver key fingerprint and that account's balance were all
    # invisible from the server for three days; now they are the first
    # lines of every run, and the server gets a copy.
    try:
        from lib.status_report import preflight, send_status
        send_status(preflight())
    except Exception:
        log.exception("startup preflight failed (continuing)")
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        executor.map(runs, range(6))
