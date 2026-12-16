# lib/status_report.py — the pipeline says what it is, so nobody has to guess.
#
# 2026-12-15. For three days the server side believed the VPS was running
# October code, then believed its 2captcha account was empty, and told the
# owner both. Neither could be checked from the server: the watchdog's
# "heartbeat" is inferred from row writes, and nothing anywhere records which
# commit the VPS runs, which solver key it holds, or what that account's
# balance is. The stall dumps were the only evidence, and they are read by a
# person, after the fact, by line number.
#
# This module makes the VPS report those facts itself: once at startup and
# once an hour, a small JSON document is POSTed to the web server, which keeps
# the latest copy for the watchdog to compare against the repository. It
# never raises - a status report must not be able to stop the pipeline - and
# it never transmits the key, only a fingerprint long enough to tell two
# accounts apart.
import hashlib
import json
import logging
import os
import platform
import socket
import sys
import time

log = logging.getLogger("status")

STATUS_URL = os.getenv("REMOVAL_STATUS_URL",
                       "https://privacyduck.com/removal_api/status")
_STARTED_AT = time.time()
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git_commit(root):
    """The checked-out commit, read from .git directly (no git binary on the
    VPS is assumed). None when there is no .git at all."""
    try:
        head = open(os.path.join(root, ".git", "HEAD"), encoding="utf-8").read().strip()
    except OSError:
        return None
    if not head.startswith("ref: "):
        return head[:12]                       # detached HEAD
    ref = head[5:]
    try:
        return open(os.path.join(root, ".git", ref), encoding="utf-8").read().strip()[:12]
    except OSError:
        pass
    try:
        for line in open(os.path.join(root, ".git", "packed-refs"), encoding="utf-8"):
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return parts[0][:12]
    except OSError:
        pass
    return None


def _tree_fingerprint(root):
    """A hash of the files that matter, for the case where .git is absent or
    stale (files copied by hand). Two trees with the same fingerprint are the
    same code whatever git says."""
    h = hashlib.sha256()
    names = ["manage.py", "__removal.py", "capture_forms.py"]
    for d in ("lib", "sites"):
        try:
            names += sorted(os.path.join(d, n) for n in os.listdir(os.path.join(root, d))
                            if n.endswith(".py"))
        except OSError:
            pass
    for rel in names:
        try:
            with open(os.path.join(root, rel), "rb") as fh:
                h.update(rel.encode()); h.update(fh.read())
        except OSError:
            continue
    return h.hexdigest()[:12]


def _version_of(modname):
    try:
        mod = __import__(modname)
    except Exception:
        return None
    return getattr(mod, "__version__", None) or "present"


def build_status(extra=None):
    """Everything the server needs to know what it is talking to."""
    st = {
        "reported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_STARTED_AT)),
        "uptime_s": int(time.time() - _STARTED_AT),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "python": platform.python_version(),
        "root": _ROOT,
        "git_commit": _git_commit(_ROOT),
        "tree_fingerprint": _tree_fingerprint(_ROOT),
        "drissionpage": _version_of("DrissionPage"),
        "twocaptcha": _version_of("twocaptcha"),
    }
    # The solver key: fingerprint only, and the balance that key actually has.
    try:
        from lib import captcha as _c
        st["captcha_key"] = _c.describe_key()
        try:
            st["captcha_balance"] = _c.check_balance(timeout=15)
        except Exception as e:                   # noqa: BLE001 - reported, not raised
            st["captcha_balance"] = None
            st["captcha_balance_error"] = ("%s: %s" % (type(e).__name__, e))[:160]
    except Exception as e:                       # noqa: BLE001
        st["captcha_key"] = "error: %s" % e
    # Can this machine send opt-out e-mail at all? On 15 Dec it silently
    # could not, and 15 rows were marked removed with nothing sent.
    st["email_configured"] = bool((os.getenv("CONFIRMATION_EMAIL_PASSWORD") or "").strip())
    for k in ("REMOVAL_CONCURRENCY", "CCPA_TOTAL_PER_DAY", "REMOVAL_TARGET_DAYS_PER_USER",
              "REMOVAL_ROW_TIMEOUT_SECONDS", "REMOVAL_PAID_USERS_ONLY"):
        v = os.getenv(k)
        if v is not None:
            st.setdefault("env", {})[k] = v
    if extra:
        st.update(extra)
    return st


def send_status(status=None, timeout=20):
    """POST the status to the server. Returns True on 2xx. Never raises."""
    try:
        import requests
        status = status or build_status()
        headers = {"Content-Type": "application/json"}
        secret = os.getenv("PD_UPLOAD_SECRET", "").strip()
        if secret:
            headers["X-PD-Upload-Secret"] = secret
        resp = requests.post(STATUS_URL, data=json.dumps(status).encode("utf-8"),
                             headers=headers, timeout=timeout)
        if resp.ok:
            log.info("status reported: commit=%s key=%s balance=%s",
                     status.get("git_commit"), status.get("captcha_key"),
                     status.get("captcha_balance"))
            return True
        log.warning("status report rejected: HTTP %s %s", resp.status_code, resp.text[:120])
    except Exception as e:                       # noqa: BLE001
        log.warning("status report failed: %s: %s", type(e).__name__, e)
    return False


def preflight():
    """Say at startup, in one line each, the things that were invisible.
    Loud, not fatal: a wrong key stops captcha brokers, not the whole fleet."""
    st = build_status()
    log.info("pipeline build: commit=%s tree=%s python=%s DrissionPage=%s 2captcha=%s",
             st["git_commit"], st["tree_fingerprint"], st["python"],
             st["drissionpage"], st["twocaptcha"])
    bal = st.get("captcha_balance")
    if bal is None:
        log.error("2captcha: key=%s balance UNKNOWN (%s) - captcha brokers will fail "
                  "until this is fixed", st.get("captcha_key"), st.get("captcha_balance_error"))
    elif bal <= 0:
        log.error("2captcha: key=%s balance $%.4f - EVERY captcha broker will fail "
                  "with ERROR_ZERO_BALANCE; this is the account to top up or the "
                  "wrong account entirely", st.get("captcha_key"), bal)
    else:
        log.info("2captcha: key=%s balance $%.2f", st.get("captcha_key"), bal)
    if not st.get("email_configured"):
        log.error("e-mail: CONFIRMATION_EMAIL_PASSWORD is NOT set - every e-mail "
                  "broker (78 scripts + the CCPA batch) will fail until it is")
    else:
        log.info("e-mail: sender configured")
    return st
