"""Shared helpers for broker scraping scripts.

History: the original 302 broker scripts each rolled their own logic for:
  - launching Chromium (often with -disable-javascript that breaks reCAPTCHA)
  - dismissing cookie / GDPR / TrustArc / OneTrust consent banners
  - finding form fields by selector (single-attempt, brittle)
  - logging failures (mostly to stdout with no broker context)

Result: when a broker redesigns its form, every script that depends on the
old selectors silently breaks and the failure mode is invisible until the
production stats show 0% success.

This module provides:
  - safe_chromium_for_broker()   guaranteed cleanup, JS-enabled, optional
                                 proxy, captures per-step screenshots to
                                 a broker-specific dir
  - dismiss_common_consents()    one-call to clear TrustArc / OneTrust /
                                 generic GDPR consent overlays
  - find_input(page, *cands)     tries each candidate selector in order,
                                 returns the first match, raises a
                                 descriptive exception listing all tried
                                 selectors when nothing matches
  - find_button(page, *cands)    same for buttons
  - safe_select(page, sel, val)  selects by text OR value, with fallbacks
  - log_step(name, msg)          uniform log format for broker steps

NOTHING in here calls the broker's submit button or talks to the broker
in a way the existing scripts don't already do. It's purely helper code.
"""
from __future__ import annotations
import os
import re
import sys
import time
import contextlib
import datetime
import logging
from typing import Optional, Iterable, Any

log = logging.getLogger("pd.broker_helpers")


# Common consent / cookie / GDPR overlay selectors. Tried in order. When
# we find one, we click and move on. NEVER raises -- the absence of a
# consent banner is normal.
_CONSENT_SELECTORS = [
    # OneTrust
    "tag:button@@id=onetrust-accept-btn-handler",
    "tag:button@@id=accept-recommended-btn-handler",
    # TrustArc
    "tag:button@@id=truste-consent-button",
    # Generic cookie banners
    'tag:button@@text():Accept All',
    'tag:button@@text():Accept all',
    'tag:button@@text():I Accept',
    'tag:button@@text():I Agree',
    'tag:button@@text():Agree & Proceed',
    'tag:button@@text():Agree and Proceed',
    'tag:button@@text():Allow All',
    'tag:button@@text():Allow all',
    # CCPA-style banners
    'tag:button@@text():Continue',
    # Close buttons (use last)
    "tag:button@@aria-label=Close",
    "tag:button@@class:close",
]


def _logbase(name: str) -> str:
    return f"[broker:{name}]"


def log_step(broker: str, msg: str, level: int = logging.INFO) -> None:
    """Uniform per-step log. Prints to stderr so NSSM AppStderr rotation
    captures it alongside the manage.py traceback dumps."""
    line = f"{_logbase(broker)} {msg}"
    print(line, file=sys.stderr, flush=True)


def dismiss_common_consents(page, broker: str = "?") -> int:
    """Try each known consent dismiss selector. Returns the count that
    were clicked. Never raises -- consent banners are optional."""
    clicked = 0
    for sel in _CONSENT_SELECTORS:
        try:
            el = page.ele(sel, timeout=0.5)
            if el and getattr(el, "states", None) and el.states.is_displayed:
                el.click()
                clicked += 1
                log_step(broker, f"dismissed consent via '{sel}'")
                time.sleep(0.3)
        except Exception:
            # The most common case is just "not found" -- ignore
            pass
    return clicked


def screenshot_step(page, broker: str, step: str, base_dir: Optional[str] = None) -> Optional[str]:
    """Save a labeled per-step screenshot. Returns the path on success,
    None on failure. Lives under ScreenShot/<date>/<broker>/<step>.png so
    a postmortem can walk through what the bot saw at each stage."""
    base = base_dir or os.getcwd()
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    # Error captures go to their own folder so debugging never means
    # digging through hundreds of success screenshots:
    #   ScreenShot/<date>/errors/<broker>/<time>_error.png
    if "error" in (step or "").lower():
        out_dir = os.path.join(base, "ScreenShot", today, "errors", broker)
    else:
        out_dir = os.path.join(base, "ScreenShot", today, broker)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return None
    # 2026-10-02: the name used to be <HHMMSS>_<step>.png — second granularity,
    # no customer in it. Five workers on the same broker in the same second
    # wrote the SAME file and both uploaded it, so one customer's filled form
    # (name, email, address) was filed as another customer's removal evidence
    # and went out in their quarterly report. 134 customers were affected.
    # Thread name + microseconds + a random suffix make the path unique per
    # attempt, so no two workers can ever share a screenshot file.
    import threading as _th, uuid as _uuid
    ts = datetime.datetime.now().strftime("%H%M%S_%f")
    who = re.sub(r"[^A-Za-z0-9]+", "", _th.current_thread().name)[-12:] or "main"
    path = os.path.join(out_dir, f"{ts}_{who}_{_uuid.uuid4().hex[:6]}_{step}.png")
    try:
        page.get_screenshot(path)
        return path
    except Exception as e:
        log_step(broker, f"screenshot fail at step={step}: {e}", logging.WARNING)
        return None


def field_by_placeholder(page, placeholder, fallback_id=None, timeout=10):
    """Find an input by its visible placeholder, falling back to an id.

    2026-10-28: publicinfoservices / searchpublicrecords / spyfly share one
    privacy-request template, and in it the Last Name input lost
    id="lastName" and became id="O4dd819765b2bf7aa" - the same opaque id on
    all three sites, so it is a build-time hash rather than a per-load
    random. Every run died on that one field while the other four ids
    (firstName, city, zip, email) were untouched. The placeholder is the part
    a human reads, so it is what the next rename will leave alone.
    """
    for sel in ('tag:input@@placeholder=%s' % placeholder,
                'tag:input@@placeholder:%s' % placeholder):
        try:
            ele = page.ele(sel, timeout=timeout)
        except Exception:
            ele = None
        if ele:
            return ele
        timeout = 2          # only the first lookup waits the full timeout
    if fallback_id:
        try:
            ele = page.ele('tag:input@@id=%s' % fallback_id, timeout=2)
        except Exception:
            ele = None
        if ele:
            return ele
    raise RuntimeError('no input with placeholder %r (fallback id %r)'
                       % (placeholder, fallback_id))


def unique_shot_path(shot_dir, label, first_name, last_name):
    """Build the legacy per-broker screenshot path, with a unique suffix.

    183 of the older broker scripts named their screenshot after the customer
    alone - ScreenShot/<date>/SpokeoCom_Christopher-Mayes.png. Two customers
    who share a name (users 893 and 894 are both Christopher Mayes, and both
    ran on 2026-10-12) write the same file, and whichever worker finishes last
    owns it: one customer's filled form becomes the other's evidence. That is
    the 2026-10-02 cross-filing incident, which shot() was fixed for and these
    scripts were not - 675 (filename, broker) pairs are still shared by more
    than one customer.

    Same shape as shot(): thread name, microseconds and a random suffix, so no
    two attempts can collide however many workers are on the same broker.
    """
    import threading as _th, uuid as _uuid
    stamp = "%s_%s_%s" % (
        datetime.datetime.now().strftime("%H%M%S_%f"),
        re.sub(r"[^A-Za-z0-9]+", "", _th.current_thread().name)[-12:] or "main",
        _uuid.uuid4().hex[:6],
    )
    name = re.sub(r"[^A-Za-z0-9_-]+", "", "%s-%s" % (first_name, last_name))
    return os.path.join(shot_dir, "%s_%s_%s.png" % (label, name, stamp))


def find_input(page, *candidates: str, timeout: float = 5.0):
    """Try each candidate selector in order. Returns the first non-None
    match. Raises ValueError listing all candidates that failed.

    Use this instead of bare page.ele(...) so brokers' selector drift
    (id="fname" -> name="firstName" -> placeholder="First name") still
    works as long as ONE candidate matches today's DOM."""
    tried = []
    for sel in candidates:
        try:
            el = page.ele(sel, timeout=timeout)
            if el:
                return el
            tried.append(f"{sel}=None")
        except Exception as e:
            tried.append(f"{sel}=ERR:{type(e).__name__}")
    raise ValueError(f"no candidate selector matched; tried: {tried}")


# Alias for clarity
find_button = find_input
find_element = find_input


def safe_select(page, sel: str, value: str, timeout: float = 5.0) -> bool:
    """Select <option> by text first, then by value. Returns True on
    success. Never raises -- returns False and logs on failure."""
    try:
        el = page.ele(sel, timeout=timeout)
        if not el:
            log_step("?", f"safe_select: no element matched '{sel}'", logging.WARNING)
            return False
        # DrissionPage <select> API
        if hasattr(el, "select"):
            try:
                el.select.by_text(value)
                return True
            except Exception:
                pass
            try:
                el.select.by_value(value)
                return True
            except Exception:
                pass
        return False
    except Exception as e:
        log_step("?", f"safe_select failed: {e}", logging.WARNING)
        return False


def run_infopay_optout(broker_name: str, url: str, dataRow, run_mode: str = "non-headless"):
    """Shared opt-out flow for the InfoPay backend used by 7+ brokers:
    infotracer.com, members.verifyrecords.com, members.searchquarry.com,
    staterecords.org, recordsfinder.com. All have identical form structure
    with InfoPay_Core_Components_OptOuts_DataRemovalServiceModel_* fields.

    Returns screenshot save path. Logs each step + saves per-step
    screenshots to ScreenShot/<date>/<broker_name>/ on failure.
    """
    import os
    import datetime
    import random
    from time import sleep
    from twocaptcha import TwoCaptcha
    from lib.common import generate_email

    fName = dataRow["Name"].split()[0]
    lName = dataRow["Name"].split()[-1]
    base_dir = os.getcwd()
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    out_dir = os.path.join(base_dir, "ScreenShot", today)
    os.makedirs(out_dir, exist_ok=True)
    # Same fix as screenshot_step(): two customers with the same name (or the
    # John-Doe test rows) used to share one file.
    import threading as _th2, uuid as _uuid2
    _who = re.sub(r"[^A-Za-z0-9]+", "", _th2.current_thread().name)[-12:] or "main"
    screenshot_save_path = os.path.join(
        out_dir, f"{broker_name}_{fName}-{lName}_{datetime.datetime.now().strftime('%H%M%S_%f')}_{_who}_{_uuid2.uuid4().hex[:6]}.png"
    )

    try:
        with safe_chromium_for_broker(
            broker_name, use_proxy=True,
            headless=(run_mode == "headless"),
            extra_extensions=["extension", "adblock"],
        ) as page:
            page.get(url)
            sleep(random.uniform(3, 5))
            screenshot_step(page, broker_name, "01_landed")
            dismiss_common_consents(page, broker_name)
            sleep(0.5)

            find_input(
                page,
                "tag:input@@id:fname",
                "tag:input@@name:fname",
                "tag:input@@placeholder=First Name",
            ).input(fName)
            log_step(broker_name, f"typed first name: {fName}")

            find_input(
                page,
                "tag:input@@id:lname",
                "tag:input@@name:lname",
                "tag:input@@placeholder=Last Name",
            ).input(lName)
            log_step(broker_name, f"typed last name: {lName}")

            state = dataRow.get("State", "")
            if state:
                if not safe_select(page, "tag:select@@id:state", state):
                    safe_select(page, "tag:select@@name:state", state)

            city = dataRow.get("City", "")
            if city:
                find_input(
                    page,
                    "tag:input@@id:city",
                    "tag:input@@name:city",
                    "tag:input@@placeholder=City",
                ).input(city)
                log_step(broker_name, f"typed city: {city}")
            screenshot_step(page, broker_name, "02_filled")

            find_button(
                page,
                "tag:button@@text()=Submit",
                "tag:button@@type=submit",
            ).click()
            log_step(broker_name, "clicked initial Submit")
            sleep(3)
            screenshot_step(page, broker_name, "03_results")

            # optional not-a-robot
            try:
                cb = page.ele("tag:input@@id=notrobl", timeout=2)
                if cb:
                    cb.click()
                    log_step(broker_name, "clicked notrobl checkbox")
                    sleep(2)
            except Exception:
                pass

            try:
                tbody = page.ele("tag:tbody", timeout=4)
            except Exception:
                tbody = None

            # 2026-10-11: each of these used to `return screenshot_save_path`,
            # which manage.py reads as a completed removal. A broker that
            # changed its layout, or a row we failed to select, was therefore
            # reported to the customer as removed. Only "you are not listed"
            # is a real outcome, and it returns the screenshot that proves it.
            if not tbody:
                shot = screenshot_step(page, broker_name, "99_no_results_table")
                raise RuntimeError(broker_name + ": no results table — the broker changed its flow")

            rows = tbody.eles("tag:tr")
            if not rows:
                log_step(broker_name, "results empty -- user not in broker DB")
                return screenshot_step(page, broker_name, "99_empty_results") or screenshot_save_path

            try:
                rows[0].ele("tag:input@@type=checkbox").click()
                sleep(1)
                rows[0].ele("tag:button@@type=submit").click()
                log_step(broker_name, "selected first result")
                sleep(2)
            except Exception as e:
                screenshot_step(page, broker_name, "99_row_select_fail")
                raise RuntimeError("%s: could not select the matching record: %s" % (broker_name, e))

            # confirmation form
            try:
                find_input(
                    page,
                    "tag:input@@id=DataRemovalFormModel_email",
                    "tag:input@@name:email",
                    "tag:input@@type=email",
                ).input(generate_email(dataRow["Name"]))
                find_input(
                    page,
                    "tag:textarea@@id=DataRemovalFormModel_comment",
                    "tag:textarea@@name:comment",
                ).input("I want to remove my info.")
                log_step(broker_name, "filled confirmation form")
                screenshot_step(page, broker_name, "04_confirm_filled")

                api_key = os.getenv("TWOCAPTCHA_API_KEY", "")
                if api_key:
                    solver = TwoCaptcha(api_key)
                    site_key = "6LcB808UAAAAAAqr91WUtrhYLaBAXkCTPZbxilo5"
                    result = solver.recaptcha(sitekey=site_key, url=page.url)
                    code = result.get("code") if result else None
                    if code:
                        try:
                            page.run_js(
                                "var t=document.getElementById('g-recaptcha-response');"
                                "if(t){t.innerHTML=arguments[0];t.value=arguments[0];}",
                                code,
                            )
                            log_step(broker_name, "captcha token injected")
                        except Exception as e:
                            log_step(broker_name, f"captcha injection: {e}")

                find_button(
                    page,
                    "tag:button@@type=submit",
                ).click()
                log_step(broker_name, "clicked final submit")
                sleep(3)
            except Exception as e:
                screenshot_step(page, broker_name, "99_confirm_fail")
                raise RuntimeError("%s: confirmation stage failed: %s" % (broker_name, e))

            # The submit must be acknowledged by the page before this counts.
            submission_verdict(page, broker_name)
            return screenshot_step(page, broker_name, "05_submitted") or screenshot_save_path
    except Exception:
        # 2026-10-11: this used to swallow every failure and still return a
        # path, so manage.py marked the row removed no matter what happened.
        raise


@contextlib.contextmanager
def safe_chromium_for_broker(
    broker: str,
    use_proxy: bool = False,
    headless: bool = False,
    extra_args: Optional[Iterable[str]] = None,
    extra_extensions: Optional[Iterable[str]] = None,
):
    """Yields a ChromiumPage configured for broker scraping. Guarantees
    .quit() on exit (covers the 71-broker chromium-leak audit finding).
    JavaScript is ENABLED by default (reCAPTCHA needs it). Adds optional
    proxy via lib.proxies when use_proxy=True.

    Usage in a broker:

        from lib.broker_helpers import safe_chromium_for_broker, find_input, dismiss_common_consents

        def mybroker(dataRow, ...):
            with safe_chromium_for_broker("mybroker", use_proxy=True) as page:
                page.get(URL)
                dismiss_common_consents(page, "mybroker")
                fname = find_input(page,
                    "tag:input@@id:fname",
                    "tag:input@@name:firstName",
                    "tag:input@@placeholder=First Name")
                fname.input(dataRow["Name"].split()[0])
                ...
    """
    from DrissionPage import ChromiumPage, ChromiumOptions

    args = list(extra_args or [])
    # Safe defaults. NOTE: -disable-javascript is deliberately NOT here --
    # most modern broker forms (reCAPTCHA, AJAX submit) need JS.
    for default in ("-no-first-run", "--start-maximized",
                    "-disable-gpu", "-disable-sensors"):
        if default not in args:
            args.append(default)

    opts = ChromiumOptions()
    for arg in args:
        opts.set_argument(arg)
    opts = opts.auto_port()

    for ext in (extra_extensions or []):
        try:
            opts.add_extension(ext)
        except Exception as e:
            log_step(broker, f"extension load failed {ext}: {e}", logging.WARNING)

    if use_proxy:
        try:
            from lib.proxies import get_proxy_extension
            _ext = get_proxy_extension()
            if _ext:
                opts.add_extension(_ext)
                log_step(broker, "proxy extension added")
            else:
                log_step(broker, "proxy extension unavailable (None) — running without proxy", logging.WARNING)
        except Exception as e:
            log_step(broker, f"proxy setup failed: {e}", logging.WARNING)

    if headless:
        opts.headless()

    page = ChromiumPage(addr_or_opts=opts)
    log_step(broker, "chromium started")
    try:
        yield page
    finally:
        try:
            page.quit()
            log_step(broker, "chromium quit")
        except Exception as e:
            log_step(broker, f"page.quit() raised: {e}", logging.WARNING)


# ---------------------------------------------------------------------------
# Common /request-portal flow shared by ~53 sites in the *arrests.org and
# *courtrecords.us families. Added 2026-05-28. All sites in this family
# render the same JavaScript form with the same field semantics; we
# confirmed empirically by hitting californiaarrests.org/request-portal
# and nyarrests.org/request-portal -- identical field lists.
# ---------------------------------------------------------------------------

_US_STATE_FULL = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine",
    "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska",
    "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    # US territories. Customers live in them (users 893 and 894 are in Palmas
    # Del Mar, PR) and the opt-out dropdowns list them, but without these a PR
    # profile looked exactly like a foreign address and was turned away as
    # missing data.
    "PR": "Puerto Rico", "VI": "Virgin Islands", "GU": "Guam",
    "AS": "American Samoa", "MP": "Northern Mariana Islands",
}


def _broker_to_request_portal_url(broker_name):
    """Convert "californiaarrestsorg" -> "https://californiaarrests.org/request-portal"."""
    if broker_name.endswith("org"):
        host = broker_name[:-3] + ".org"
    elif broker_name.endswith("us"):
        host = broker_name[:-2] + ".us"
    elif broker_name.endswith("com"):
        host = broker_name[:-3] + ".com"
    else:
        host = broker_name
    return "https://" + host + "/request-portal"


_US_STATE_ABBREV = {v: k for k, v in _US_STATE_FULL.items()}


def missing_pii(*fields):
    """Build the IncompletePII exception for a profile that lacks `fields`.

    manage.py maps IncompletePII -> step=5 ("needs user data") and does NOT
    retry, whereas a ValueError is treated as a broker crash: requeued up
    to the daily crash budget and then step=3 "failed". Before 2026-09-18
    an empty State produced 105 such bogus failures in six days. Imported
    lazily because __removal imports the sites which import this module.
    """
    from __removal import IncompletePII
    return IncompletePII(list(fields))


def user_age(dataRow):
    """Age as an int, from Birth Year (preferred) or the profile's Age.

    Six scripts did `current_year - dataRow["Birth Year"]` and crashed with
    "unsupported operand type(s) for -: 'int' and 'str'" — dataRow values are
    always strings, and 42 other scripts concatenate Birth fields as strings,
    so the fix has to live here, not in the data row. A profile with neither
    value is missing PII, not a broker failure.
    """
    import datetime as _dt
    by = str(dataRow.get("Birth Year") or "").strip()
    if by.isdigit():
        return _dt.datetime.now().year - int(by)
    age = str(dataRow.get("Age") or "").strip()
    if age.isdigit():
        return int(age)
    raise missing_pii("Birth Year")


def require_us_state(raw):
    """Canonical US state name, or missing_pii if the profile has none.

    These are US state dropdowns. A profile holding "County Durham" (a UK
    county, 6 attempts on texasarrests.org on 12 Oct) or "Germany" can never
    match an option, so treating it as a broker failure buys a retry every day
    forever and files it under "the script is broken". It is a data gap, and
    step=5 is where a human will see it.
    """
    raw = (raw or "").strip()
    if not raw:
        raise missing_pii("State")
    if len(raw) == 2 and raw.upper() in _US_STATE_FULL:
        return _US_STATE_FULL[raw.upper()]
    # Profiles are typed by hand: "california", "NEW YORK", "new  mexico".
    # Compare on a case- and space-folded key so only genuinely non-US values
    # fall through.
    key = re.sub(r"\s+", " ", raw).strip().lower()
    for full in _US_STATE_ABBREV:
        if full.lower() == key:
            return full
    raise missing_pii("State")


def state_abbrev(raw):
    """Two-letter state code from whatever the profile holds.

    36 broker scripts did usaStateDictionary[dataRow["State"]] — a dict
    keyed by FULL names — while profiles now hold "NC", "Tx", "" or even
    "Paris" (a non-US customer). Every mismatch was a KeyError crash.
    Accepts either spelling, any case; unknown/empty values raise a clear
    ValueError so the row is recorded as failed with a readable reason
    instead of KeyError: ''.
    """
    raw = (raw or "").strip()
    if len(raw) == 2 and raw.upper() in _US_STATE_FULL:
        return raw.upper()
    # Everything else goes through the one normaliser, which folds case and
    # spacing ("new  mexico") and raises missing_pii for an empty or non-US
    # value. It used to raise ValueError -> step=3 "the script failed", which
    # bought a daily retry for a profile that can never match a US dropdown.
    return _US_STATE_ABBREV[require_us_state(raw)]


def select_state(select_ele, raw, timeout=4.0):
    """Select a state <option> regardless of which format the site uses.

    Customer profiles store two-letter codes ("CA") but many broker
    dropdowns list full names ("California") — and some the reverse, or
    match only on the option's value attribute. A bare
    select.by_text(dataRow["State"]) therefore failed whenever formats
    disagreed (seen live on addresssearchcom, 46 scripts affected).
    Tries text and value for both spellings before giving up loudly."""
    raw = (raw or "").strip()
    require_us_state(raw)  # non-US profiles are a data gap, not a broker fault
    cands = [raw]
    full = _state_full_name(raw)
    if full not in cands:
        cands.append(full)
    ab = _US_STATE_ABBREV.get(full)
    if ab and ab not in cands:
        cands.append(ab)
    for cand in cands:
        for method in ("by_text", "by_value"):
            try:
                getattr(select_ele.select, method)(cand, timeout=timeout)
                return cand
            except TypeError:
                # older DrissionPage: no timeout kwarg
                try:
                    getattr(select_ele.select, method)(cand)
                    return cand
                except Exception:
                    pass
            except Exception:
                pass

    # 2026-12-07: exact matching alone is brittle. mediaoceancom raised
    # "no state option matched; tried ['MD', 'Maryland']" for a profile whose
    # state is perfectly ordinary - the dropdown simply labels its options
    # something else ("Maryland (MD)", "MARYLAND", a padded " Maryland").
    # Read what the select actually offers and match on that before giving up,
    # and if we still cannot, say what the site listed rather than only what we
    # tried: the old message could not tell a drifted form from a bad profile.
    listed = []
    try:
        for opt in (select_ele.select.options or []):
            text = (getattr(opt, "text", "") or "").strip()
            value = (opt.attr("value") or "").strip() if hasattr(opt, "attr") else ""
            listed.append((text, value))
    except Exception:
        listed = []

    if listed:
        wanted = {c.strip().lower() for c in cands if c}
        for text, value in listed:
            hay = {text.lower(), value.lower()}
            # exact on either, or the label carries the code: "Maryland (MD)"
            hit = bool(hay & wanted) or any(
                w and (hay_item.startswith(w + " ") or ("(" + w + ")") in hay_item)
                for hay_item in hay for w in wanted
            )
            if not hit:
                continue
            for method, arg in (("by_text", text), ("by_value", value)):
                if not arg:
                    continue
                try:
                    getattr(select_ele.select, method)(arg)
                    return arg
                except Exception:
                    pass

    raise RuntimeError(
        "no state option matched; tried %r; the form offers %r"
        % (cands, [t or v for t, v in listed][:12] or "no readable <option> list"))


def select_onetrust_state(container, raw, timeout=3):
    """Click the state option on a OneTrust DSAR form (<vt-option>).

    OneTrust labels these options with the FULL state name ("Texas"), while
    profiles hold a mix of "TX", "Texas" and free text. 13 scripts passed
    dataRow["State"] straight into the selector, so a "TX" profile searched
    for an option literally labelled "Tx" and raised ElementNotFoundError
    (82 failures in the 2026-09-21..24 run); datatrustcom did a raw dict
    lookup that KeyErrors on "TX". Tries full name, the raw value and the
    upper-case code, against both aria-label and text(), then fails with a
    message naming the real problem. Returns True when a click landed.
    """
    raw = (raw or "").strip()
    # A non-US profile ("County Durham", 2 failures on 15 Oct) can never match
    # a US dropdown; park it as missing data rather than fail and retry daily.
    require_us_state(raw)

    # 2026-10-12: on newer OneTrust forms the State list stays EMPTY until a
    # Country is chosen, so a perfectly valid "IL" or "AZ" matched nothing and
    # the run crashed. Nine scripts still called this without picking a
    # country first (irysus, idstrong, i360, eltoro, costar, buyerlink,
    # datatrust, analyticsiq, spglobal). Doing it here fixes all of them at
    # once and is harmless on the older forms, which simply have no such
    # field. Best-effort: never let this step be the thing that fails.
    try:
        _c = container.ele("tag:input@@id=countryDSARElement", timeout=1.5)
        if _c and not (_c.value or "").strip():
            select_onetrust_country(container)
            from time import sleep as _s
            _s(0.8)
    except Exception as _e:
        log_step("onetrust", "country step skipped: %s" % _e, logging.INFO)

    if not raw:
        # 2026-10-04: 175 rows/day hit this with an empty profile state. That
        # is missing customer data, not a broken script -> step 5.
        raise missing_pii("State")
    cands = []
    for c in (_state_full_name(raw), raw, raw.upper(), raw.title()):
        if c and c not in cands:
            cands.append(c)
    for c in cands:
        for sel in (f"tag:vt-option@@aria-label={c}",
                    f"tag:vt-option@@text()= {c} ",
                    f"tag:vt-option@@text():{c}"):
            try:
                opt = container.ele(sel, timeout=timeout)
            except Exception:
                opt = None
            if opt:
                opt.click()
                return True
    # 2026-10-04: newer OneTrust forms only list options after you type into
    # the autocomplete box ("no state option matched; tried ['Nevada', 'NV']").
    try:
        return select_onetrust_autocomplete(container, "stateDSARElement", cands, timeout=2)
    except Exception as e:
        raise RuntimeError("no state option matched; tried %r (%s)" % (cands, e))


def _state_full_name(raw):
    """User profile might store state as 'CA' or 'California'. The dropdown
    on the request portal wants the full name. Normalize."""
    if not raw:
        return ""
    raw = raw.strip()
    if len(raw) == 2 and raw.upper() in _US_STATE_FULL:
        return _US_STATE_FULL[raw.upper()]
    return raw


def _submit_arrests_contact_form(page, broker_name, base, dataRow):
    """Fallback for *arrests.org sites with no opt-out portal (2026-09-24).

    Those run Contact Form 7 at /contact-form with your-name / your-email /
    your-message. We submit a CCPA/CPRA deletion request naming the consumer
    and their address. Returns True when the form was filled and submitted.
    """
    try:
        # 2026-10-04: ohioarrests.org serves the same Contact Form 7 at
        # /corrections ("Report an Error or Correction") and /request-portal
        # redirects there; /contact-form on that build has no form.
        name_el = mail_el = msg_el = None
        for path in ("/contact-form", "/corrections"):
            page.get(base + path)
            time.sleep(2.5)
            try:
                dismiss_common_consents(page, broker_name)
            except Exception:
                pass
            name_el = page.ele("css:input[name='your-name']", timeout=4)
            mail_el = page.ele("css:input[name='your-email']", timeout=2)
            msg_el = page.ele("css:textarea[name='your-message']", timeout=2)
            if name_el and mail_el and msg_el:
                break
        if not (name_el and mail_el and msg_el):
            log_step(broker_name, "contact form not present either", logging.WARNING)
            return False

        consumer = (dataRow.get("Name") or "").strip()
        city = (dataRow.get("City") or "").strip()
        state = (dataRow.get("State") or "").strip()
        addr = (dataRow.get("Address") or dataRow.get("Street") or "").strip()
        zipc = (dataRow.get("Zipcode") or "").strip()
        # 2026-12-08: this used to put the customer's own email in the form's
        # "your-email" field, so the broker replied straight to the customer.
        # No customer should receive opt-out mail; the reply address is ours
        # and the token lets the mailbox sweep tie the reply back to them.
        from lib.email_sender import FROM_EMAIL as _AGENT_EMAIL
        reply_to = _AGENT_EMAIL
        where = ", ".join(x for x in (addr, city, " ".join(y for y in (state, zipc) if y)) if x)
        body = (
            "Request to delete personal information (CCPA/CPRA Sec. 1798.105 "
            "and equivalent state law).\n\n"
            "Please remove all records and listings for the consumer below "
            "from " + broker_name + " and stop selling or sharing their "
            "personal information:\n\n"
            "  Name:    " + consumer + "\n"
            "  Address: " + (where or "(on file)") + "\n"
            "This request is submitted by PrivacyDuck (privacyduck.com) as the "
            "consumer's authorized agent. Please confirm the removal by reply "
            "to this form's contact address." + pd_ref_token(dataRow)
        )
        name_el.click(); name_el.input(consumer or "PrivacyDuck")
        mail_el.click(); mail_el.input(reply_to)
        msg_el.click(); msg_el.input(body)
        time.sleep(0.5)
        # One selector per call. The earlier form was
        # "css:input[type=submit], css:button[type=submit]" - a comma list,
        # which DrissionPage reads as a single (never matching) selector. The
        # fallback therefore reported "contact form has no submit button" on
        # every site that actually had one: 216 times on 14 Oct across
        # oklahoma, nc, idaho, nd, vt, maryland, arizona and sd arrests.org,
        # each after four portal GETs and a filled form. The live CF7 control
        # is <input type="submit" class="wpcf7-submit">.
        btn = None
        for sel in ("css:input.wpcf7-submit", "css:input[type=submit]",
                    "css:button[type=submit]", "css:button.wpcf7-submit"):
            btn = page.ele(sel, timeout=2)
            if btn:
                break
        if not btn:
            log_step(broker_name, "contact form has no submit button", logging.WARNING)
            return False
        btn.click()
        time.sleep(4)
        log_step(broker_name, "CCPA deletion request submitted via /contact-form")
        return True
    except Exception as e:
        log_step(broker_name, "contact-form fallback failed: %s" % e, logging.WARNING)
        return False


def run_arrests_org_optout(broker_name, dataRow, run_mode="non-headless"):
    """Generic opt-out for the arrests.org / courtrecords.us site family
    (53 broker scripts delegate here).

    Surveyed 2026-08-20 — the family no longer shares one portal:

      * *courtrecords.us  ->  /optout/           InfoPay platform. Fields are
        Model[fname]/[lname]/[state]/[city]; no email/address; no radios.
      * *arrests.org      ->  /privacy-request-portal   WPForms. CHECKBOXES
        (not radios) for "myself" + "Delete", name fields contain "first"/
        "last", plus email/address/city/state/zip, guarded by Cloudflare
        Turnstile.
      * a few (arrestwarrant.org) have NO portal at all -> we raise, the row
        is recorded and bounded-retried, and the domain shows up in the
        failure report instead of silently looping.

    The old code assumed one URL (/request-portal) and radio buttons; when
    the family split it 404'd everywhere and every attempt raised
    "no candidate selector matched".

    Returns the screenshot path on success. Raises on failure."""
    from time import sleep
    import random
    base = _broker_to_request_portal_url(broker_name).rsplit("/request-portal", 1)[0]
    name_full = (dataRow.get("Name") or "").strip()
    parts = name_full.split()
    first = parts[0] if parts else ""
    last = parts[-1] if len(parts) > 1 else ""
    email = dataRow.get("User Email") or ""
    address_line_1 = (dataRow.get("Address") or dataRow.get("Street") or "").strip()
    city = (dataRow.get("City") or "").strip()
    state = _state_full_name(dataRow.get("State") or "")
    zipc = normalise_zip(dataRow.get("Zipcode"))

    # 2026-10-12: the *courtrecords.us sites have no portal at all, so this
    # helper always ends up sending a CCPA e-mail for them. When that daily
    # budget is already spent the send raises, the row is requeued, and the
    # next tick repeats the whole thing — but only AFTER a browser launch and
    # three portal URLs, about 30 seconds of Chrome per attempt. On 11 Oct
    # that cost 992 pointless browser sessions on alabamacourtrecordsus alone.
    # Check the budget first and fail in milliseconds instead.
    if broker_name.endswith("courtrecordsus") and ccpa_global_quota_reached():
        raise CCPADailyLimitReached(
            broker_name + ": CCPA e-mail budget spent for today; "
            "this broker has no portal, so there is nothing else to try")

    # 2026-12-04: 505 rows on this family were submitted with no address, no
    # city, no state and no ZIP, bounced by the portal, and recorded as step 3
    # - a broken script - when the truth is that we never had the data. The
    # pre-submit guard only reads what the page rendered, so it could not help
    # here. The portal marks the whole address block required, so a profile
    # with none of it is missing PII before a browser is worth launching.
    if not any((address_line_1, city, state, zipc)):
        raise missing_pii("Address", "City", "State", "Zipcode")

    screenshot_path = None
    with safe_chromium_for_broker(broker_name,
                                  headless=(run_mode == "headless")) as page:
        try:

            def _has_form():
                for sel in ("css:input[name*='[fname]']",
                            "css:input[name*='first' i]",
                            "css:.wpforms-field-name-first"):
                    try:
                        if page.ele(sel, timeout=1.5):
                            return True
                    except Exception:
                        pass
                return False

            found = False
            # 2026-09-18: the *arrests.org network moved its WPForms opt-out to
            # /the-privacy-request-portal/ (linked from every state site's
            # footer); the old path 404s. That single change produced ~230
            # "no opt-out form" failures across 12+ state sites in a week.
            # Current path first, legacy ones kept for stragglers.
            for path in ("/the-privacy-request-portal/", "/privacy-request-portal",
                         "/optout/", "/request-portal"):
                url = base + path
                log_step(broker_name, "GET " + url)
                page.get(url)
                sleep(2.5)
                if "challenge" in (page.url or "") or "Just a moment" in (page.html or ""):
                    sleep(8)
                try:
                    dismiss_common_consents(page, broker_name)
                except Exception:
                    pass
                if _has_form():
                    found = True
                    break
            if not found and broker_name.endswith("courtrecordsus"):
                # 2026-10-04 round-2 capture: courtrecords.us/optout/ is a policy
                # page with no form, and its Do-Not-Sell page states the route:
                # "submit your request by emailing privacy@courtrecords.us.
                # Please include your first name, last name, state, and city".
                log_step(broker_name, "no portal on this family; CCPA e-mail to privacy@courtrecords.us")
                return run_ccpa_email_optout(broker_name, dataRow,
                                             privacy_email="privacy@courtrecords.us",
                                             run_mode=run_mode)
            if not found:
                # 2026-09-24: the *arrests.org name covers TWO platforms. Only
                # some (indianaarrests.org) run the WPForms portal; the rest
                # (dcarrests.org, marylandarrests.org, nc/nd/idaho...) are a
                # different build with no opt-out portal at all — their privacy
                # page names no address and their only channel is a Contact
                # Form 7 at /contact-form. Submitting a CCPA deletion request
                # there is the documented route, so try it before giving up.
                if _submit_arrests_contact_form(page, broker_name, base, dataRow):
                    return screenshot_step(page, broker_name, "contact_form_submitted") \
                        or screenshot_step(page, broker_name, "submitted")
                screenshot_path = screenshot_step(page, broker_name, "no_form")
                raise RuntimeError(
                    broker_name + ": no opt-out form at any known path "
                    "(/the-privacy-request-portal/, /privacy-request-portal, "
                    "/optout/, /request-portal) and no /contact-form — "
                    "site layout changed, script needs a survey")

            # -- WPForms "Custom Captcha" (2026-10-14). Twenty-one portals in
            #    the family now carry a required question field - "Enter all
            #    the capital letters from this string: Ab4$DG2" - which the
            #    form rejected as "Captcha *: This field is required" because
            #    nothing filled it. WPForms puts the expected answer on the
            #    input itself as data-a (seen on indianaarrests.org and
            #    utaharrests.org), so that is used first; failing that the
            #    question text is parsed for the two phrasings WPForms ships.
            try:
                cap = page.ele("css:.wpforms-field-captcha input[name$='[a]']", timeout=1.5)
                if cap:
                    answer = (cap.attr("data-a") or "").strip()
                    if not answer:
                        qtxt = ""
                        qel = page.ele("css:.wpforms-field-captcha .wpforms-captcha-question", timeout=1)
                        if qel:
                            qtxt = (qel.text or "").strip()
                        m = re.search(r"capital letters from this string:\s*(\S+)", qtxt, re.I)
                        if m:
                            answer = "".join(ch for ch in m.group(1) if ch.isupper())
                        else:
                            m = re.search(r"(\d+)\s*([+\-*x×])\s*(\d+)", qtxt)
                            if m:
                                a, op, b = int(m.group(1)), m.group(2), int(m.group(3))
                                answer = str(a + b if op == "+" else a - b if op == "-" else a * b)
                    if answer:
                        fill_field(page, "css:.wpforms-field-captcha input[name$='[a]']", answer,
                                   broker=broker_name)
                        log_step(broker_name, "custom captcha answered")
                    else:
                        log_step(broker_name, "custom captcha present but unreadable: %r" % qtxt,
                                 logging.WARNING)
            except Exception as e:
                log_step(broker_name, "custom captcha step failed: %s" % e, logging.WARNING)

            # -- consent toggles: WPForms uses checkboxes, older layouts used
            #    radios. Try both input types for each concept; missing is a
            #    warning, not fatal (InfoPay has neither).
            for concept, needles in (("myself", ("self", "myself")),
                                     ("delete", ("delete",))):
                clicked = False
                for typ in ("checkbox", "radio"):
                    for needle in needles:
                        try:
                            el = page.ele(
                                "css:input[type=%s][value*='%s' i]" % (typ, needle),
                                timeout=1.5)
                            if el:
                                el.click()
                                sleep(0.3)
                                clicked = True
                                break
                        except Exception:
                            pass
                    if clicked:
                        break
                if not clicked:
                    log_step(broker_name, concept + " toggle not present",
                             logging.WARNING)

            def _fill(label_aliases, value, required=False, extra_cands=()):
                if not value:
                    if required:
                        raise RuntimeError(
                            "required field " + repr(label_aliases[0]) +
                            " has no value for this user")
                    return
                cands = list(extra_cands)
                for alias in label_aliases:
                    cands.append("css:input[id*='%s' i]" % alias)
                    cands.append("css:input[name*='%s' i]" % alias)
                    cands.append("css:input[placeholder*='%s' i]" % alias)
                try:
                    el = find_input(page, *cands, timeout=4.0)
                except ValueError:
                    if required:
                        raise
                    log_step(broker_name,
                             "field %s not on this form, skipped" % label_aliases[0],
                             logging.INFO)
                    return
                # WPForms sub-fields can be styled without a boundable rect;
                # a normal click then raises NoRectError. Fall back to a JS
                # click, and scroll the element into view first.
                try:
                    el.click()
                except Exception:
                    try:
                        page.scroll.to_see(el)
                    except Exception:
                        pass
                    el.click(by_js=True)
                sleep(random.uniform(0.05, 0.12))
                el.input(value)
                sleep(0.2)

            # name fields exist on every shape (fname on InfoPay, first on
            # WPForms) — these two are the only hard requirements.
            _fill(["first", "fname"], first, required=True)
            _fill(["last", "lname"], last, required=True)
            # everything else is best-effort: present on WPForms, absent on
            # InfoPay, and absence must not kill the run.
            _fill(["email"], email, extra_cands=("css:input[type=email]",))
            # 2026-10-02: the portal has a "Confirm Email" box (WPForms secondary
            # field). It was never filled, so EVERY submission on this family of
            # 54 brokers was rejected with "This field is required" while the
            # run was still reported as a success: 4,093 rows marked removed
            # that were never submitted.
            _fill(["confirm", "secondary", "email2", "email_2", "verify"], email)
            _fill(["addressLine1", "address1", "address-1", "address"], address_line_1)
            _fill(["city"], city)
            _fill(["zip", "postal"], zipc)

            if state:
                try:
                    safe_select(page,
                                "css:select[id*='state' i], select[name*='state' i]",
                                state, timeout=4.0)
                except Exception as e:
                    log_step(broker_name, "state select failed: " + str(e),
                             logging.WARNING)

            # Optional details textarea (WPForms request-details box)
            try:
                details = page.ele("tag:textarea", timeout=2.0)
                if details:
                    details.input("Please delete all of my personal information "
                                  "from your records.")
            except Exception:
                pass

            # -- Cloudflare Turnstile (WPForms portals). Solve via 2captcha
            #    and inject the token; without it the submit is rejected.
            try:
                ts = page.ele("css:.cf-turnstile[data-sitekey]", timeout=1.5)
            except Exception:
                ts = None
            if ts:
                sitekey = ts.attr("data-sitekey")
                log_step(broker_name, "solving turnstile sitekey=" + str(sitekey))
                try:
                    from lib.captcha import get_solver
                    import json as _json
                    token = get_solver().turnstile(sitekey=sitekey, url=page.url)["code"]
                    # embed via JSON: DrissionPage run_js has no Selenium-style
                    # arguments[] contract, and json.dumps gives safe quoting.
                    page.run_js(
                        "var i=document.querySelector("
                        "'input[name=\"cf-turnstile-response\"]');"
                        "if(i){i.value=" + _json.dumps(token) + ";}")
                except Exception as e:
                    log_step(broker_name, "turnstile solve failed: " + str(e),
                             logging.ERROR)
                    raise

            sleep(0.5)

            # 2026-10-12: do not submit a form we already know will bounce.
            # 53 brokers share this helper and the rejections were all the
            # same shape: an address sub-field or the state dropdown left
            # empty because the profile has no value the form accepts.
            missing = unfilled_required_fields(page)
            if missing:
                screenshot_step(page, broker_name, "error_incomplete")
                raise missing_pii(*missing)

            screenshot_path = screenshot_step(page, broker_name, "before_submit")

            submit_btn = find_input(
                page,
                "css:button[type=submit]",
                "css:input[type=submit]",
                "xpath://button[contains(translate(., 'SUBMIT', 'submit'), 'submit')]",
                timeout=6.0,
            )
            submit_btn.click()

            sleep(5)
            screenshot_path = screenshot_step(page, broker_name, "after_submit") or screenshot_path
            # Did the portal accept it? A rejected form re-renders with
            # "This field is required" under each empty box. Treat that as a
            # failure (manage.py -> step 3, retried after the data is fixed),
            # never as a removal.
            # 2026-10-04: the previous check searched the raw HTML for "field
            # is required" — but every WPForms page embeds that phrase in its
            # settings JSON (val_required), so EVERY submission on this family
            # was reported as rejected, accepted or not. Look at what the page
            # actually rendered: WPForms replaces the form with a confirmation
            # box on success and shows <em class="wpforms-error"> per bad box.
            verdict = page.run_js(
                "var ok=!!document.querySelector("
                "'.wpforms-confirmation-container-full, .wpforms-confirmation-container, "
                "div[id^=wpforms-confirmation]');"
                "var errs=[];document.querySelectorAll("
                "'.wpforms-error, .wpforms-error-container, label.wpforms-error, em.wpforms-error')"
                ".forEach(function(e){var t=(e.innerText||'').trim();"
                "if(t&&e.offsetParent!==null){var f=e.closest('.wpforms-field');"
                "var l=f?((f.querySelector('label.wpforms-field-label, .wpforms-field-label')||{}).innerText||''):'';"
                "errs.push((l?l.trim()+': ':'')+t);}});"
                "var formGone=!document.querySelector('form.wpforms-form');"
                "return {ok:ok, errs:errs, formGone:formGone};") or {}
            errs = [e for e in (verdict.get("errs") or []) if e][:8]
            if errs:
                raise RuntimeError("portal rejected the form: " + " | ".join(errs))
            if not (verdict.get("ok") or verdict.get("formGone")):
                # Neither a confirmation box nor an error: the form is still
                # sitting there, which means the submit did not go through.
                raise RuntimeError("portal did not confirm the submission "
                                   "(form still displayed, no error shown)")
            log_step(broker_name, "submitted, portal confirmed")
            return screenshot_path
        except Exception:
            # capture what the bot was looking at WHILE the browser is still
            # open — the with-block quits Chrome on exit, and a screenshot
            # against a closed browser only yields "connection disconnected".
            try:
                screenshot_path = screenshot_step(page, broker_name, "error") or screenshot_path
            except Exception:
                pass
            raise


# ---------------------------------------------------------------------------
# CCPA email-based opt-out (added 2026-05-28).
#
# For brokers without a public opt-out form but with a privacy@ contact.
# Sends a properly-formed CCPA / CPRA opt-out + deletion request email,
# preserves a .eml copy locally, and lets the broker reply directly to
# the user (Reply-To set to user's address) for any required identity
# verification.
#
# This is a legitimate path under CCPA 1798.105 (Right to Delete) +
# 1798.120 (Right to Opt-Out of Sale) -- broker has 45 days to comply.
# We don't track downstream responses; that's the user's inbox to handle.
# ---------------------------------------------------------------------------

def _broker_to_host(broker_name):
    """Convert broker filename to canonical host.
    "33acrosscom" -> "33across.com", "apolloio" -> "apollo.io", etc."""
    for suffix in ("com", "org", "net", "edu", "gov", "info", "biz",
                   "io", "ai", "tv", "co", "us"):
        if broker_name.endswith(suffix):
            base = broker_name[:-len(suffix)]
            return base + "." + suffix
    return broker_name



class CCPADailyLimitReached(Exception):
    """Raised by run_ccpa_email_optout when a user has hit the per-day
    cap on outbound CCPA email sends. Caller (manage.py) should leave
    the row at step=0 so it gets retried tomorrow."""


# Per-user, per-day counter persisted to disk so it survives pd-removal
# restarts. Lock-guarded so the ThreadPoolExecutor workers don't race.
_CCPA_COUNTER_PATH = r"C:\wonderful\removal\ccpa_email_counter.json"
_CCPA_LOCK = None
def _ccpa_get_lock():
    global _CCPA_LOCK
    if _CCPA_LOCK is None:
        import threading
        _CCPA_LOCK = threading.Lock()
    return _CCPA_LOCK


def _ccpa_increment_or_raise(user_id, limit):
    """Returns the new count for today after increment. Raises
    CCPADailyLimitReached if the user is already at or over the limit."""
    import json, os, datetime
    today = datetime.date.today().isoformat()
    lock = _ccpa_get_lock()
    with lock:
        try:
            with open(_CCPA_COUNTER_PATH, "r", encoding="utf-8") as f:
                state = json.load(f)
        except FileNotFoundError:
            state = {"date": today, "counts": {}}
        except (json.JSONDecodeError, OSError):
            # FAIL CLOSED. A truncated/unreadable counter is exactly what a
            # full disk produces — and on 2026-07-17 this branch silently
            # reset the count on every read, so the 50/day cap was forgotten
            # and 2,343 opt-out emails went out in one day (SurgeMail warns
            # at 500). Corrupt state now burns the REST of today's budget
            # instead of granting an infinite one; the date rollover heals
            # it tomorrow.
            import logging as _logging
            _logging.getLogger("pd.removal").error(
                "ccpa counter file unreadable — treating today's quota as "
                "spent (fail closed): %s", _CCPA_COUNTER_PATH)
            state = {"date": today, "counts": {"_global": limit}}
        if state.get("date") != today:
            state = {"date": today, "counts": {}}
        uid = str(user_id)
        cur = int(state["counts"].get(uid, 0))
        if cur >= limit:
            raise CCPADailyLimitReached(
                "user_id=" + uid + " already at " + str(cur) + "/" + str(limit) + " CCPA emails today"
            )
        state["counts"][uid] = cur + 1
        tmp = _CCPA_COUNTER_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, _CCPA_COUNTER_PATH)
        return cur + 1


CCPA_PER_USER_PER_DAY = 10  # legacy; kept for any importer (no longer the active cap)
# Aggregate cap across ALL users (changed 2026-05-29). Replaced the per-user
# 10/day with a global 50/day to stay well under SurgeMail's user_send_warning
# threshold of 500/day on the old mail1 relay.
#
# 2026-10-15: sending now goes through Google Workspace (smtp.gmail.com as
# removals@privacyduck.com), whose own limit is 2,000 messages a day per
# account, so the SurgeMail reasoning no longer applies. The cap is read from
# the environment with the old value as the default - nothing changes until
# someone sets CCPA_TOTAL_PER_DAY in .env. Raise it gradually: a new sending
# identity earns its reputation over a couple of weeks, and the pending
# e-mail backlog for paying customers is ~4,900 rows across 99 brokers plus
# ~400 on courtrecords.us at 50/day.
CCPA_TOTAL_PER_DAY = int(os.getenv("CCPA_TOTAL_PER_DAY", "50"))


# --- signed agent authorization (2026-09-19) ------------------------------
# Brokers may refuse an agent's request without the consumer's signed
# permission (11 CCR 7063; Radaris et al. do). The site produces a signed
# PDF at onboarding; we fetch it once per user per run from
#   {AUTHORIZATION_PDF_URL}?user_id=N   (secret-authenticated, same header as
# the upload endpoints) and attach it to every CCPA/GDPR email. A user who
# has not signed yet (404) sends without it, as before.
AUTHORIZATION_PDF_URL = os.getenv(
    "AUTHORIZATION_PDF_URL", "https://privacyduck.com/authorization_api/pdf")
_AUTH_PDF_CACHE = {}          # user_id -> (bytes | None, fetched_at)
_AUTH_PDF_CACHE_TTL = 6 * 3600


def fetch_authorization_pdf(user_id):
    """Signed authorization PDF bytes for user_id, or None. Cached 6h."""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None
    hit = _AUTH_PDF_CACHE.get(uid)
    if hit and time.time() - hit[1] < _AUTH_PDF_CACHE_TTL:
        return hit[0]
    secret = os.getenv("PD_UPLOAD_SECRET", "").strip()
    data = None
    if secret:
        try:
            import requests
            r = requests.get(AUTHORIZATION_PDF_URL, params={"user_id": uid},
                             headers={"X-PD-Upload-Secret": secret}, timeout=20)
            if r.status_code == 200 and r.content.startswith(b"%PDF"):
                data = r.content
            elif r.status_code != 404:
                log.warning("authorization pdf: HTTP %s for user %s", r.status_code, uid)
        except Exception as e:  # network blip must never block the request itself
            log.warning("authorization pdf fetch failed for user %s: %s", uid, e)
    _AUTH_PDF_CACHE[uid] = (data, time.time())
    return data


def pd_ref_token(dataRow):
    """A stable, email-free reference that ties a broker reply back to the
    customer: " [PD-U<id>]". 2026-12-08: brokers used to reply to the
    customer directly (Reply-To was the customer's address, and the request
    body listed it), so every acknowledgement and verification mail landed in
    the customer's inbox. The owner's rule is that no customer should receive
    any opt-out mail at all. Replies now come to our own mailbox instead, and
    this token - carried in the subject, which survives "Re:" - is how the
    mailbox sweep maps the reply to the right customer without the email.
    """
    uid = str(dataRow.get("__user_id__") or "").strip()
    return (" [PD-U%s]" % uid) if uid.isdigit() else ""


def run_ccpa_email_optout(broker_name, dataRow, privacy_email=None,
                           run_mode="non-headless"):
    """Send a CCPA-compliant opt-out + deletion request to the broker's
    privacy contact.

    Args:
        broker_name: bare filename without .py (e.g. "33acrosscom")
        dataRow: user info dict from __removal._build_data_row
        privacy_email: explicit privacy contact, or None to default to
                       privacy@<derived_host>
        run_mode: ignored (kept for signature compatibility with scrapers)

    Returns the path to a saved .eml copy of the sent email (so the
    pipeline has artifact evidence). Raises on SMTP failure -- manage.py
    catches and marks step=3 for retry on next sweep.
    """
    import os
    import smtplib
    import datetime
    import pathlib as _pl
    from email.message import EmailMessage
    from email.utils import formatdate
    from lib.email_sender import (
        SMTP_SERVER, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, FROM_EMAIL,
        SMTP_TIMEOUT,
    )

    if not SMTP_PASSWORD:
        raise RuntimeError("CONFIRMATION_EMAIL_PASSWORD env not set; cannot send CCPA email")

    if not privacy_email:
        privacy_email = "privacy@" + _broker_to_host(broker_name)

    # 2026-10-06: addresses that bounced (recorded by lib.mailbox_sweep from
    # the confirmation mailbox). Sending again would be reported as a removal
    # while nothing was delivered -> park the broker instead.
    from lib.mailbox_sweep import is_dead
    if is_dead(privacy_email):
        raise NotImplementedError(broker_name + ": privacy address " + privacy_email +
                                  " bounces (dead_privacy_emails.json); needs another route")

    user_name = (dataRow.get("Name") or "").strip()
    user_email = (dataRow.get("User Email") or "").strip()
    user_address = (dataRow.get("Address") or dataRow.get("Street") or "").strip()
    user_city = (dataRow.get("City") or "").strip()
    user_state = (dataRow.get("State") or "").strip()
    user_zip = (dataRow.get("Zipcode") or "").strip()
    profile_url = (dataRow.get("Profile URL") or "").strip()
    auth_pdf = fetch_authorization_pdf(dataRow.get("__user_id__"))

    if not user_email or not user_name:
        raise RuntimeError("dataRow missing Name or User Email; cannot send CCPA request")

    subject = "CCPA / CPRA Right to Opt-Out & Delete Request - " + user_name + pd_ref_token(dataRow)

    body = (
        "Hello,\n\n"
        "Pursuant to the California Consumer Privacy Act (CCPA, as amended\n"
        "by CPRA) and any equivalent state privacy laws (VCDPA, CDPA, CPA,\n"
        "CTDPA, UCPA, OCPA, TIPA, FDBR, MTCDPA), I am formally exercising\n"
        "the following rights on behalf of the consumer identified below:\n\n"
        "  1. The Right to Opt-Out of the Sale or Sharing of Personal\n"
        "     Information (CCPA Sec. 1798.120 and equivalent state law).\n"
        "  2. The Right to Delete Personal Information collected about\n"
        "     the consumer (CCPA Sec. 1798.105 and equivalent state law).\n"
        "  3. The Right to Limit Use and Disclosure of Sensitive Personal\n"
        "     Information (CCPA Sec. 1798.121 where applicable).\n\n"
        "Please process this request and confirm the action taken within\n"
        "the statutory deadline (45 days under CCPA, with one 45-day\n"
        "extension permitted only with notice).\n\n"
        "CONSUMER VERIFICATION INFORMATION:\n"
        "  Name:    " + user_name + "\n"
        "  Address: " + user_address + "\n"
        "  City:    " + user_city + "\n"
        "  State:   " + user_state + "\n"
        "  ZIP:     " + user_zip + "\n"
        + ("  Profile: " + profile_url + "\n" if profile_url.startswith("http") else "")
        + "\n"
        "This request covers every record matching the name and address\n"
        "above; where a profile URL is given, that listing specifically.\n\n"
        "If additional identity verification is required, please reply\n"
        "to this email; it reaches PrivacyDuck, the consumer's authorized\n"
        "agent, who holds the consumer's signed authorization and will\n"
        "complete any verification on the consumer's behalf.\n\n"
        "This request is submitted by PrivacyDuck (https://privacyduck.com),\n"
        "an authorized privacy-rights agent acting on the consumer's\n"
        "behalf pursuant to CCPA Sec. 1798.140(d) and 11 CCR 7063.\n"
        + ("The consumer's signed authorization is attached\n"
           "(PrivacyDuck-Authorization.pdf).\n\n" if auth_pdf else "\n")
        + "Please confirm receipt and processing by reply to this email,\n"
        "which reaches the consumer's authorized agent.\n\n"
        "Thank you for your prompt compliance.\n\n"
        "-- Sent by PrivacyDuck on behalf of " + user_name + "\n"
        "   https://privacyduck.com\n"
    )

    msg = EmailMessage()
    msg["From"] = FROM_EMAIL
    msg["To"] = privacy_email
    msg["Reply-To"] = FROM_EMAIL  # 2026-12-08: never the customer; see pd_ref_token
    msg["Subject"] = subject
    # lets the mailbox sweep map a bounce back to the customer + broker row
    msg["X-PD-Broker"] = broker_name
    msg["X-PD-User"] = str(dataRow.get("__user_id__") or "")
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)
    if auth_pdf:
        msg.add_attachment(auth_pdf, maintype="application", subtype="pdf",
                           filename="PrivacyDuck-Authorization.pdf")

    # Aggregate daily throttle (changed 2026-05-29 from per-user 10/day to
    # global 50/day). Raises CCPADailyLimitReached when the GLOBAL counter
    # hits the cap; manage.py catches that and leaves the row at step=0 for
    # retry tomorrow. Key '_global' shares one bucket across all users.
    _ccpa_increment_or_raise("_global", CCPA_TOTAL_PER_DAY)

    log_step(broker_name, "CCPA email -> " + privacy_email)
    server = None
    try:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=SMTP_TIMEOUT)
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(msg)
        log_step(broker_name, "CCPA email send OK")
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass

    # Save a .eml artifact so the pipeline upload path has SOMETHING to
    # ship as evidence. The upload endpoint accepts arbitrary files;
    # worst case it just doesn't render the .eml in the dashboard.
    try:
        current_date = datetime.datetime.now().strftime("%Y-%m-%d")
        save_dir = _pl.Path(os.getcwd()) / "ScreenShot" / current_date
        save_dir.mkdir(parents=True, exist_ok=True)
        safe_user = "".join(c if c.isalnum() else "_" for c in user_email)
        save_path = save_dir / ("CCPA_" + broker_name + "_" + safe_user + ".eml")
        save_path.write_bytes(msg.as_bytes())
        return str(save_path)
    except Exception:
        # If we can't save the eml, the email still went out. Return
        # None so upload_file_to_server logs "upload skipped" (harmless).
        return None


def ccpa_global_quota_reached():
    """True when today's global CCPA email budget is already spent.

    Cheap read of the same counter file _ccpa_increment_or_raise() writes,
    taken under the same lock. manage.py calls this once per removal tick so
    it can EXCLUDE email-based brokers from task selection instead of
    claiming their rows, raising CCPADailyLimitReached hundreds of times and
    clogging each user's fairness window with rows that cannot progress.
    """
    import json, datetime
    today = datetime.date.today().isoformat()
    lock = _ccpa_get_lock()
    with lock:
        try:
            with open(_CCPA_COUNTER_PATH, "r", encoding="utf-8") as f:
                state = json.load(f)
        except FileNotFoundError:
            return False
        except (json.JSONDecodeError, OSError):
            return True  # unreadable counter -> assume spent (fail closed)
    if state.get("date") != today:
        return False  # stale file: counter will reset on next increment
    return int(state.get("counts", {}).get("_global", 0)) >= CCPA_TOTAL_PER_DAY


def direct_send_quota_reached():
    """True when today's lib.email_sender budget is spent.

    2026-10-10: there are TWO independent e-mail budgets — this one
    (EMAIL_SENDER_TOTAL_PER_DAY, used by the 78 GDPR/EU scripts that call
    send_email directly) and the CCPA one above (CCPA_TOTAL_PER_DAY, used by
    the 64 run_ccpa_email_optout scripts). manage.py only ever checked the
    CCPA counter, so once the 250 send_email slots were gone the GDPR brokers
    stayed in selection and every one of their rows looped: claimed -> raise
    -> requeued -> claimed again. In the 5-8 Oct logs that was ~20,000 wasted
    cycles a day, crowding out the browser work that produces real removals.
    """
    import json, datetime
    from lib.email_sender import _COUNTER_PATH, EMAIL_SENDER_TOTAL_PER_DAY
    today = datetime.date.today().isoformat()
    try:
        with open(_COUNTER_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return False
    except (json.JSONDecodeError, OSError):
        return True  # unreadable -> assume spent (fail closed), same as above
    if state.get("date") != today:
        return False
    return int(state.get("count", 0)) >= EMAIL_SENDER_TOTAL_PER_DAY


# ---------------------------------------------------------------------------
# 2026-10-04 (capture_forms survey of the 22 worst brokers)
# ---------------------------------------------------------------------------

def select_onetrust_autocomplete(container, input_id, candidates, timeout=3):
    """Pick an option in a OneTrust <vt-autocomplete> field (country, state).

    Clicks the input, types the candidate so the list is filtered, then
    clicks the matching <vt-option>. Tries each candidate in turn and fails
    with the list it tried. Returns True when a click landed."""
    from time import sleep
    inp = container.ele("tag:input@@id=" + input_id, timeout=timeout)
    if not inp:
        raise RuntimeError("OneTrust field %s not on this form" % input_id)
    tried = []
    for c in candidates:
        if not c or c in tried:
            continue
        tried.append(c)
        try:
            inp.click()
            inp.clear()
            inp.input(c)
            sleep(0.8)
        except Exception:
            pass
        for sel in ("tag:vt-option@@aria-label=" + c,
                    "tag:vt-option@@text()= " + c + " ",
                    "tag:vt-option@@text():" + c):
            try:
                opt = container.ele(sel, timeout=1.5)
            except Exception:
                opt = None
            if opt:
                opt.click()
                sleep(0.4)
                return True
    raise RuntimeError("no option matched for %s; tried %r" % (input_id, tried))


def select_onetrust_country(container, country="United States"):
    """OneTrust DSAR forms (acxiom, affinitysolutions) now put a required
    Country autocomplete before State, and the State list stays empty until a
    country is chosen. 81 + 90 state-selection failures in the 24 Sep-2 Oct
    logs were this."""
    return select_onetrust_autocomplete(
        container, "countryDSARElement",
        [country, "United States of America", "USA", "US"])


def solve_image_captcha_element(page, img_ele, broker):
    """Screenshot an <img> captcha and return the text 2captcha reads from it
    (BotDetect on OneTrust forms, legacy image captchas elsewhere)."""
    import os
    import threading
    from lib.captcha import get_solver
    path = os.path.abspath("captcha_%s_%d.png" % (broker, threading.get_ident()))
    img_ele.get_screenshot(path)
    try:
        result = get_solver().normal(path)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    code = (result or {}).get("code") if isinstance(result, dict) else None
    if not code:
        raise RuntimeError(broker + ": image captcha could not be solved")
    return code


def set_turnstile_response(page, token):
    """Write a solved Cloudflare Turnstile token into every
    cf-turnstile-response input on the page (sites render one per widget,
    sometimes two for the same widget).

    Returns the number of fields written. Callers that cannot submit without
    a token (smartbackgroundchecks) check it: when the widget script has not
    run, there is no field, the forEach silently matches nothing and the POST
    comes back with a generic error that looks like a broker fault.
    """
    return page.run_js(
        "var t=arguments[0];"
        "var n=document.querySelectorAll(\"input[name='cf-turnstile-response'],"
        "textarea[name='cf-turnstile-response']\");"
        "n.forEach(function(e){e.value=t;});"
        "return n.length;", token)


def wait_text(page, needles, timeout=10):
    """Return the first needle that appears in page.html within timeout."""
    from time import sleep, time
    end = time() + timeout
    while time() < end:
        html = page.html or ""
        for n in needles:
            if n in html:
                return n
        sleep(0.5)
    return None


def mine_input_by_label(page, label_text, timeout=4):
    """Mine/saymine privacy forms (cognism, mediadirect) give custom fields a
    random uuid id; the <label for=uuid> text is the only stable handle."""
    lab = page.ele("xpath://label[contains(normalize-space(.), %r)]" % label_text, timeout=timeout)
    if not lab:
        raise RuntimeError("no field labelled %r on this form" % label_text)
    fid = lab.attr("for")
    el = page.ele("tag:input@@id=" + fid, timeout=2) if fid else None
    if not el:
        raise RuntimeError("label %r has no input" % label_text)
    return el


def click_label_text(page, text, timeout=4):
    """Click the <label> whose text contains `text` (radio/checkbox rows that
    carry no usable id)."""
    lab = page.ele("xpath://label[contains(normalize-space(.), %r)]" % text, timeout=timeout)
    if not lab:
        raise RuntimeError("no label containing %r" % text)
    try:
        lab.click()
    except Exception:
        lab.click(by_js=True)
    return True


def mine_select_state(page, raw):
    """Mine dropdowns: click the state label, then the <li data-label=Full Name>."""
    from time import sleep
    full = require_us_state(raw)
    lab = page.ele("tag:label@@for=dropdown-state-field", timeout=6)
    if not lab:
        raise RuntimeError("state dropdown not on this form")
    lab.click()
    sleep(0.8)
    li = page.ele("tag:li@@data-label=" + full, timeout=3)
    if not li:
        raise RuntimeError("no state option %r in the dropdown" % full)
    li.click()
    sleep(0.4)


def wait_turnstile_token(page, timeout=40):
    """Many Turnstile widgets run in managed mode and fill
    input[name=cf-turnstile-response] on their own in a real Chrome (seen on
    brooksim, allpeople, kidslivesafe captures). Wait for that before
    submitting; return the token or None."""
    from time import sleep, time
    end = time() + timeout
    while time() < end:
        try:
            tok = page.run_js(
                "var i=document.querySelector(\"input[name='cf-turnstile-response']\");"
                "return i && i.value && i.value.length > 10 ? i.value : '';")
        except Exception:
            tok = ""
        if tok:
            return tok
        sleep(1)
    return None


def fill_field(page, selector, value, timeout=8.0, required=True, broker="?"):
    """Put `value` into the input/textarea matched by `selector`, whatever the
    page does to it.

    2026-10-11: NoRectError ("this element has no location or size") was the
    second most common failure in the 5-8 Oct logs, 256 times. It does not
    mean the field is missing — it means the field has no box to click: it is
    off-screen, zero-sized, inside a collapsed section, or one of several
    copies of the same form (desktop/mobile) where only one is laid out.
    gostrata's Gravity Form does exactly this.

    Three attempts, cheapest first: a normal click+type, then scroll into view
    and click through JavaScript, then set the value directly and fire the
    input/change events that React, Angular and jQuery validation listen for.
    Returns True when the value actually landed in the field.
    """
    el = page.ele(selector, timeout=timeout)
    if not el:
        if required:
            raise RuntimeError("%s: no field matching %s" % (broker, selector))
        return False
    value = "" if value is None else str(value)

    def _landed():
        try:
            return (el.value or "") == value
        except Exception:
            return False

    try:
        el.click()
        el.clear()
        el.input(value)
        if _landed():
            return True
    except Exception:
        pass

    try:
        page.scroll.to_see(el)
        el.click(by_js=True)
        el.input(value)
        if _landed():
            return True
    except Exception:
        pass

    try:
        page.run_js(
            "var e=arguments[0], v=arguments[1];"
            "if(!e){return false;}"
            "var d=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value');"
            "if(d&&d.set){d.set.call(e,v);}else{e.value=v;}"
            "e.dispatchEvent(new Event('input',{bubbles:true}));"
            "e.dispatchEvent(new Event('change',{bubbles:true}));"
            "e.dispatchEvent(new Event('blur',{bubbles:true}));"
            "return true;", el, value)
        if _landed():
            log_step(broker, "filled %s via JS (element had no clickable box)" % selector)
            return True
    except Exception as e:
        log_step(broker, "JS fill failed for %s: %s" % (selector, e), logging.WARNING)

    if required:
        raise RuntimeError("%s: could not put a value into %s" % (broker, selector))
    return False


def visible_field(page, selector, timeout=8.0):
    """The first match for `selector` that is actually laid out. Pages that
    render a desktop and a mobile copy of the same form return the hidden one
    first; clicking that raises NoRectError."""
    try:
        els = page.eles(selector, timeout=timeout)
    except Exception:
        return None
    for el in els or []:
        try:
            if el.states.is_displayed and el.rect.size != (0, 0):
                return el
        except Exception:
            continue
    return (els or [None])[0]


def click_safe(page, selector, timeout=6.0, required=True, broker="?"):
    """Click whatever `selector` matches, falling back to a JavaScript click
    when the element has no clickable box (NoRectError). Returns True if a
    click was dispatched."""
    el = page.ele(selector, timeout=timeout)
    if not el:
        if required:
            raise RuntimeError("%s: nothing matching %s to click" % (broker, selector))
        return False
    for attempt in ("plain", "scrolled", "js"):
        try:
            if attempt == "scrolled":
                page.scroll.to_see(el)
            el.click(by_js=(attempt == "js"))
            return True
        except Exception:
            continue
    if required:
        raise RuntimeError("%s: could not click %s" % (broker, selector))
    return False


def submission_verdict(page, broker="?", success_phrases=(), timeout=12.0):
    """Decide whether a form was actually accepted, from the RENDERED page.

    2026-10-11: the first version of the new round-6 scripts tested
    `"thank you" in page.html.lower()`. gostrata's page carries that string in
    a CSS comment and `gform_confirmation` in its stylesheet, so the check
    passed on a form that had just been REJECTED for two missing required
    fields, and the row was written to the customer as removed. Substring
    tests against raw HTML cannot tell "the page says thanks" from "the page
    mentions thanks somewhere in its source".

    This looks at what a person would see instead:
      * any visible validation error  -> rejected, and the messages are named
      * a visible confirmation box, or a success phrase in the visible text,
        or the form element disappearing entirely -> accepted
      * anything else -> unconfirmed (never a silent success)

    Returns (True, note) on success; raises RuntimeError otherwise.
    """
    from time import sleep, time
    phrases = tuple(p.lower() for p in (success_phrases or (
        "thank you", "thanks for", "we have received", "request received",
        "has been received", "has been submitted", "successfully submitted",
        "your request", "we'll be in touch", "check your email")))
    CONFIRM_SEL = (".gform_confirmation_message,.gform_confirmation_wrapper,"
                   ".wpforms-confirmation-container,.wpforms-confirmation-container-full,"
                   ".hs-form__success,.submitted-message,.form-success,.success-message,"
                   "[class*='confirmation'],[class*='thank-you'],[role='status']")
    ERROR_SEL = (".gfield_description.validation_message,.validation_error,.gform_validation_errors,"
                 ".wpforms-error,.hs-error-msg,.error-message,.field-error,"
                 "[class*='validation_message'],[aria-invalid='true']")
    end = time() + timeout
    last = {}
    while time() < end:
        try:
            last = page.run_js(
                "var vis=function(e){return e && e.offsetParent!==null && (e.innerText||'').trim().length>0;};"
                "var errs=[];document.querySelectorAll(" + repr(ERROR_SEL) + ").forEach(function(e){"
                "  if(vis(e)){var f=e.closest('li,.gfield,.hs-form-field,.form-group');"
                "  var l=f?((f.querySelector('label')||{}).innerText||''):'';"
                r"  errs.push((l?l.trim().replace(/\s+/g,' ')+': ':'')+e.innerText.trim().replace(/\s+/g,' '));}});"
                "var conf=[];document.querySelectorAll(" + repr(CONFIRM_SEL) + ").forEach(function(e){"
                r"  if(vis(e)) conf.push(e.innerText.trim().replace(/\s+/g,' ').slice(0,160));});"
                "return {errs:errs.slice(0,6), conf:conf.slice(0,2),"
                "        forms:document.querySelectorAll('form').length,"
                "        text:(document.body.innerText||'').toLowerCase().slice(0,20000)};") or {}
        except Exception:
            last = {}
        errs = [e for e in (last.get("errs") or []) if e]
        if errs:
            raise RuntimeError("%s: form rejected — %s" % (broker, " | ".join(errs)[:220]))
        if last.get("conf"):
            log_step(broker, "confirmed: " + last["conf"][0][:120])
            return True, last["conf"][0][:160]
        vis_text = last.get("text") or ""
        hit = next((p for p in phrases if p in vis_text), None)
        if hit:
            log_step(broker, "confirmed by visible text: %r" % hit)
            return True, hit
        sleep(1)
    raise RuntimeError("%s: no confirmation and no error after submit — treating as NOT submitted "
                       "(forms still on page: %s)" % (broker, last.get("forms", "?")))


def normalise_zip(value):
    """A US ZIP a portal will accept, or "" if there is nothing usable.

    Two shapes in the 30 Nov - 4 Dec logs were posted and bounced with
    "Address *: Please fill out the field in required format." - a four-digit
    ZIP whose leading zero had been lost somewhere between the signup form
    and here ("8908" for La Vegas, NV), and ZIP+4 ("96743-5602") on forms
    whose ZIP box is five characters. Both are our problem, not the
    customer's: the data is right, the format is not.
    """
    z = str(value or "").strip()
    if not z:
        return ""
    digits = re.sub(r"\D", "", z)
    if len(digits) == 9:          # ZIP+4 typed with or without the dash
        digits = digits[:5]
    if len(digits) == 4:          # leading zero lost (08908 -> 8908)
        digits = "0" + digits
    return digits if len(digits) == 5 else ""


def unfilled_required_fields(page, limit=8):
    """Labels of fields the form marks required but which are still empty.

    2026-10-12: the arrests.org family kept submitting and being rejected --
    "Address *: This field is required | Address *: --- Select state ---" --
    because safe_select() returns False instead of raising, so a state that
    would not match was skipped and the form posted anyway. Each of those
    cost a full browser session and was recorded as a crash.

    Checking before the click turns that into an honest, immediate answer.
    Covers WPForms, Gravity Forms and plain required= markup; a select still
    showing its placeholder option counts as empty. Checkboxes and radios are
    skipped: the callers tick those themselves.
    """
    js = r"""
var out = [];
var sel = "input[required],select[required],textarea[required]," +
          ".wpforms-field-required input,.wpforms-field-required select," +
          ".gfield_contains_required input,.gfield_contains_required select";
document.querySelectorAll(sel).forEach(function (e) {
    if (e.offsetParent === null) { return; }
    if (e.type === 'checkbox' || e.type === 'radio') { return; }
    var who = ((e.name || '') + ' ' + (e.id || '') + ' ' + (e.className || '')).toLowerCase();
    if (/captcha|recaptcha|hcaptcha|turnstile/.test(who)) { return; }
    var v = (e.value || '').trim();
    var empty = !v;
    if (!empty && e.tagName === 'SELECT') {
        var o = e.options[e.selectedIndex] || {};
        if (/^\s*(---|select |choose |please )/i.test(o.text || '')) { empty = true; }
    }
    if (!empty) { return; }
    var f = e.closest('.wpforms-field,.gfield,.form-group,li,div');
    var l = f ? ((f.querySelector('label') || {}).innerText || '') : '';
    l = (l || e.name || e.id || 'field').trim().replace(/\s+/g, ' ').slice(0, 50);
    if (/captcha/i.test(l)) { return; }
    if (out.indexOf(l) < 0) { out.push(l); }
});
return out.slice(0, LIMIT);
"""
    try:
        return page.run_js(js.replace("LIMIT", str(limit))) or []
    except Exception:
        return []
