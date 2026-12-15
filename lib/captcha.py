# lib/captcha.py — single source of truth for the CAPTCHA-solver API key.
#
# History: the key was previously hardcoded inline in every broker script as
#   apiKey = "<32 hex characters>"
# That made rotation impossible (302+ files to change) and shipped the key in
# git forever. New scripts should `from lib.captcha import get_solver` and call
# `get_solver().turnstile(...)` / `.audio(...)`. Existing brokers can be
# migrated incrementally.
#
# The key now comes from TWOCAPTCHA_API_KEY and nowhere else. It used to fall
# back to the hardcoded legacy key when the variable was unset, which is a
# worse failure than no key at all: on 15 Dec that legacy account was drained
# to -$0.0005 while the funded account the VPS actually bills to sat untouched,
# so a missing variable would have meant every solve failing ERROR_ZERO_BALANCE
# against an account nobody was watching. A silent fallback to a dead account
# cannot be told apart from a broken broker; a loud failure can.
#
# Two other things this module is careful about:
#   * The key is read when it is USED, not when this module is imported.
#     manage.py loads .env at its top, before the lib imports, so import-time
#     reading happened to work there - but any script run on its own imported
#     this module first and captured an empty key for the life of the process.
#   * The solver is rebuilt if the key changes under it, so rotating the key
#     does not need a restart to take effect.
import os
import re
import sys
import threading

ENV_VAR = "TWOCAPTCHA_API_KEY"

# 2captcha keys are 32 hex characters. A key that is present but the wrong
# shape is almost always a truncated copy-paste, and the resulting
# ERROR_WRONG_USER_KEY reads like a solver outage from the outside.
_KEY_RE = re.compile(r"\A[0-9a-fA-F]{32}\Z")

# Values that mean "nobody filled this in".
_PLACEHOLDERS = {"", "changeme", "change_me", "your_key_here", "xxx", "none", "null"}

_solver_lock = threading.Lock()
_solver_singleton = None
_solver_key = None
_warned_format = False


class CaptchaKeyMissing(RuntimeError):
    """No usable TWOCAPTCHA_API_KEY in the environment."""


def get_api_key():
    """The solver key, read fresh from the environment.

    Raises CaptchaKeyMissing rather than returning an empty string or a
    hardcoded default: a broker that calls 2captcha with no key gets back an
    error that looks exactly like the service being down.
    """
    global _warned_format
    key = (os.getenv(ENV_VAR) or "").strip()

    if key.lower() in _PLACEHOLDERS:
        raise CaptchaKeyMissing(
            "%s is not set (looked in the real environment and in the .env "
            "manage.py loads at startup). Captcha brokers cannot run without "
            "it. Set it to the key of the 2captcha account being funded - "
            "there is no longer a built-in fallback key, because the old one "
            "pointed at a drained account." % ENV_VAR)

    if not _KEY_RE.match(key) and not _warned_format:
        # Warn, do not raise: if 2captcha ever changes its key format a hard
        # failure here would stop the fleet for no reason. A wrong key still
        # fails at the API, and now it fails somewhere someone will read.
        _warned_format = True
        print("[CAPTCHA] warning: %s is %d characters and not 32 hex digits "
              "(starts %r) - if solves come back ERROR_WRONG_USER_KEY, this is "
              "a truncated key, not an outage."
              % (ENV_VAR, len(key), key[:6]), file=sys.stderr)

    return key


def get_solver():
    """Lazy singleton — TwoCaptcha() does no network work on construction but
    we'd rather not have hundreds of identical instances scattered across the
    broker scripts. Rebuilt if the key is rotated under a running process."""
    global _solver_singleton, _solver_key
    key = get_api_key()
    if _solver_singleton is not None and _solver_key == key:
        return _solver_singleton
    with _solver_lock:
        if _solver_singleton is None or _solver_key != key:
            try:
                from twocaptcha import TwoCaptcha
            except ImportError:
                print("[CAPTCHA] twocaptcha package not installed", file=sys.stderr)
                raise
            _solver_singleton = TwoCaptcha(key)
            _solver_key = key
        return _solver_singleton


def describe_key():
    """Key identity for logs and preflight, safe to print: never the key."""
    try:
        key = get_api_key()
    except CaptchaKeyMissing as e:
        return "not set (%s)" % e
    return "%s... (%d chars)" % (key[:6], len(key))


def check_balance(timeout=20):
    """Ask 2captcha what the configured account's balance is.

    For startup preflight and ops checks, not for the solve path. Returns a
    float, or raises. This is the question that took three days and a wrong
    message to the owner to answer on 13 Dec, so it is worth one call.
    """
    import json
    import urllib.parse
    import urllib.request

    url = "https://2captcha.com/res.php?" + urllib.parse.urlencode(
        {"key": get_api_key(), "action": "getbalance", "json": "1"})
    with urllib.request.urlopen(url, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8", "replace"))
    if str(body.get("status")) != "1":
        raise RuntimeError("2captcha refused the balance request: %s"
                           % body.get("request"))
    return float(body["request"])
