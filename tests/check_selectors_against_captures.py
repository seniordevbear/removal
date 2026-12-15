#!/usr/bin/env python3
"""Do a broker script's selectors exist in the captured opt-out page?

2026-12-15. The courtcasefinder regression (463b245) happened because a
selector was "fixed" against a capture of the wrong page, and nothing could
have caught it short of running the broker live. This check runs in seconds
with no browser: for every capture whose provenance header says it came from
the broker's opt-out URL (capture_forms.py writes that header, and names
homepage captures homepage__<broker>.html so they are skipped here), it pulls
every exact-match selector out of sites/<broker>.py and looks for the
attribute value in the captured markup.

Three verdicts, because a missing id has three different causes:
  ok            every exact id/name the script uses is in the capture
  DRIFT?        the capture IS the script's page (same host) and has a real
                form, but the script's ids are not on it - either the form
                changed (smartbackgroundchecks, Dec 2026) or the script's form
                is a later step of a multi-page flow (optoutprescreen). Look.
                To settle the second case, add the step's URL to the capture
                round so the harness sees the page the script actually fills.
  unverifiable  the capture cannot answer: Cloudflare challenge, a page with
                no form (JS-rendered), or a different host from the one the
                script loads (bumper's capture is beenverified's search page).
A pass is necessary, not sufficient. Exit 1 on any DRIFT? so it is looked at.

    python tests/check_selectors_against_captures.py              # all
    python tests/check_selectors_against_captures.py bumpercom    # one
    python tests/check_selectors_against_captures.py --captures /path

Exit 1 on any FAIL so it can gate a deploy.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CAPTURES = [
    os.path.join(ROOT, "capture_forms"),
    "/root/privacyduck/capture_forms",
]

# DrissionPage exact-match locators the scripts use: tag:input@@id=foo,
# @@name=foo, @@class=foo, plus css #id / [name=...] forms. Substring (':')
# and fuzzy forms are deliberately not checked - they are forgiving by design.
_EXACT = re.compile(r"@@(id|name)=([A-Za-z0-9_\-:.\[\]]+)")
_CSS_ID = re.compile(r"""['"]#([A-Za-z0-9_\-]+)['"]""")
_CSS_NAME = re.compile(r"""\[name=['"]?([A-Za-z0-9_\-\[\]]+)['"]?\]""")


def selectors_in(script_src):
    found = set()
    for attr, val in _EXACT.findall(script_src):
        found.add((attr, val))
    for val in _CSS_ID.findall(script_src):
        found.add(("id", val))
    for val in _CSS_NAME.findall(script_src):
        found.add(("name", val))
    return found


def present(html, attr, val):
    # attribute="value" with either quote style, or unquoted
    pat = re.compile(r"""\b%s\s*=\s*(?:["']%s["']|%s[\s>/])""" % (attr, re.escape(val), re.escape(val)), re.I)
    return bool(pat.search(html))


def capture_is_optout(html):
    head = html[:600]
    if "capture_forms.py" not in head:
        return None            # pre-provenance capture: unknown, judge by filename only
    return "broker's opt-out URL" in head


def _script_hosts(src):
    hosts = set()
    for u in re.findall(r"https?://([^/\s\"')]+)", src):
        if any(x in u for x in ("privacypros.com", "privacyduck.com", "2captcha", "google.com", "gstatic")):
            continue
        hosts.add(u.lower().replace("www.", ""))
    return hosts


def _capture_landed_host(html, cap_dir=None, broker=None):
    m = re.search(r"landed:\s+(https?://[^\s]+)", html[:800])
    url = m.group(1) if m else None
    if not url and cap_dir and broker:
        # captures from before the provenance header: capture_forms.py's own
        # log line "ok <broker> <url>" is the next best record
        try:
            for line in open(os.path.join(cap_dir, "_log.txt"), encoding="utf-8", errors="ignore"):
                parts = line.split()
                if len(parts) >= 4 and parts[2] == broker and parts[3].startswith("http"):
                    url = parts[3]
        except OSError:
            pass
    if not url:
        return None
    h = re.sub(r"^https?://", "", url).split("/")[0]
    return h.lower().replace("www.", "")


# Only the interstitial itself. "challenge-platform" is Cloudflare's Turnstile
# loader and appears on real forms (smartbackgroundchecks), so it is not a sign
# of a block.
_BLOCKED = re.compile(r"<title>[^<]*(Attention Required|Just a moment)|cf-browser-verification|cf_chl_opt", re.I)


def main(argv):
    only = [a for a in argv if not a.startswith("--")]
    cap_dir = None
    if "--captures" in argv:
        cap_dir = argv[argv.index("--captures") + 1]
    dirs = [cap_dir] if cap_dir else [d for d in DEFAULT_CAPTURES if os.path.isdir(d)]
    if not dirs:
        print("no capture directory found"); return 2
    drift = ok = unver = skipped = 0
    for d in dirs:
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".html") or fn.startswith("homepage__"):
                continue
            broker = fn[:-5]
            if only and broker not in only:
                continue
            script = os.path.join(ROOT, "sites", broker + ".py")
            if not os.path.isfile(script):
                continue
            html = open(os.path.join(d, fn), encoding="utf-8", errors="ignore").read()
            if capture_is_optout(html) is False:
                skipped += 1
                continue
            src = open(script, encoding="utf-8", errors="ignore").read()
            if "raise NotImplementedError" in src[:400]:
                continue       # retired stub
            sels = selectors_in(src)
            if not sels:
                continue
            inputs = len(re.findall(r"<(?:input|select|textarea)\b", html, re.I))
            why = None
            if _BLOCKED.search(html):
                why = "Cloudflare challenge page, not the form"
            elif inputs < 3:
                why = "page has %d form fields - rendered by script, or not a form page" % inputs
            else:
                landed = _capture_landed_host(html, d, broker)
                hosts = _script_hosts(src)
                if landed and hosts and landed not in hosts:
                    why = "capture is %s but the script loads %s" % (landed, ", ".join(sorted(hosts))[:60])
            if why:
                unver += 1
                print("unver %-28s %s" % (broker, why))
                continue
            missing = sorted(v for a, v in sels if not present(html, a, v))
            if missing:
                drift += 1
                print("DRIFT? %-27s %d of %d exact selectors not on the captured page: %s"
                      % (broker, len(missing), len(sels), ", ".join(missing[:8])))
            else:
                ok += 1
                print("ok    %-28s %d exact selectors all present" % (broker, len(sels)))
    print("\n%d ok, %d DRIFT?, %d unverifiable, %d homepage captures skipped" % (ok, drift, unver, skipped))
    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
