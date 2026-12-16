# __removal.py — orchestration entry for kind=1 (removal) work.
#
# Responsibilities (this layer only):
#   1. Validate PII coming from the DB. NEVER fabricate defaults that go
#      out to a broker. If we don't have a city/zip/etc., we REFUSE and let
#      the caller mark the row failed — sending a real opt-out request with
#      "Los Angeles / California / 90029" against the wrong identity is
#      both wrong (we'd match the wrong record) and a likely ToS violation.
#   2. Import the broker module from `sites/<target_domain>`. Catch
#      ModuleNotFoundError specifically and raise a distinct exception so
#      the caller can mark the row as "module not implemented" (step=4)
#      rather than "failed" (step=3). This keeps the dashboards from
#      counting unimplemented brokers as failures.
#   3. Call the broker's entrypoint inside a timeout. If it raises, the
#      exception propagates with full traceback for upstream logging.
#
# Hard rule: this file MUST NOT contain hardcoded credentials, PII
# defaults, or fallback values that get sent to brokers.
import datetime
import importlib

# 2026-12-11: the removal payload used to carry the customer's own e-mail as
# "User Email", and most broker scripts type that into the form's e-mail field
# - so the broker's acknowledgement went to the customer. The owner's rule is
# that NO customer ever receives opt-out mail. The default contact address is
# now ours (a monitored mailbox). The real address is still available as
# "User Email Real" for the handful of data/e-mail brokers whose opt-out
# deletes a record identified BY e-mail - there, submitting ours would delete
# the wrong thing, and a confirmation is the removal working, not spam.
try:
    from lib.email_sender import FROM_EMAIL as _AGENT_CONTACT_EMAIL
except Exception:
    _AGENT_CONTACT_EMAIL = "confirmation@privacypros.com"
import os
import sys
import threading
import traceback


# Globally required across ALL brokers. Kept intentionally narrow: only
# fields that EVERY broker needs. Per-broker scripts can (and do) demand
# additional fields by raising IncompletePII themselves -- a broker that
# specifically needs Birth Year will skip itself for a user without one
# while every other broker still runs.
#
# Policy change May 2026: was previously the full
# (Name, City, State, Zipcode, Address, Birth Day, Birth Month, Birth Year)
# which caused the pipeline to refuse to even TRY ~80% of brokers for any
# paid user with so much as a missing ZIP. New behavior: try everything,
# let per-broker validation reject what it actually needs.
REQUIRED_FIELDS = (
    "Name",
)


class ModuleMissing(Exception):
    """Raised when sites.<target_domain> doesn't exist on disk.
    Caller should mark the row with a distinct status (not generic failure)."""


class IncompletePII(Exception):
    """Raised when a removal row is missing fields needed to safely contact
    the broker. Caller should mark the row as needing user attention."""


# 2026-12-15: the owner's rule, verbatim: "make sure none of our clients get
# removal emails at all ... use a generated email address ... not touch the
# customer." The real address therefore does not travel in the payload at
# all unless a broker is explicitly allow-listed by the owner (env
# REAL_EMAIL_BROKERS, comma-separated) - by construction, not by each of 649
# scripts remembering the rule. That is what makes the leak impossible rather
# than merely unlikely.
#
# The brokers below key their records BY e-mail: submit our address and they
# delete nothing while we mark the row removed. Submitting the customer's
# address makes them e-mail the customer, which is the thing forbidden. There
# is no honest automated path for them without the owner's say-so, so they
# stop at step=5 with the reason spelled out, and the row says "needs the
# customer's own e-mail" instead of "removed". Allow-listing one in
# REAL_EMAIL_BROKERS lets it run with the real address again.
# 2026-12-16, after the owner asked whether these are really e-mail-only:
# they are not. Seven of the eight take the name as well (endato and fetcher:
# first/last/e-mail; data axle and audience acuity: name, address, phone;
# crunchbase, liveramp, people data labs: name). The 11 Dec claim that they
# "delete the record identified BY e-mail" was an assumption. Those seven now
# run with the name and our generated address, and the broker's reply says
# whether it found the person - the mailbox sweep records no_data_found. Only
# getemails.com asks for nothing but an e-mail and a zip, so it alone stays
# parked until the owner allow-lists it.
EMAIL_KEYED_BROKERS = frozenset({
    "getemailscom",
})


def _real_email_allowed(target_domain):
    allow = {x.strip().lower() for x in os.getenv("REAL_EMAIL_BROKERS", "").split(",") if x.strip()}
    return (target_domain or "").lower() in allow


def _contact_email_for(name_full, user_id):
    """A per-customer address on the forwarding domain, never the customer's own.

    2026-12-12: brokers were e-mailing and phoning customers directly because
    the payload carried their real address and number. The owner's rule is that
    the removal code must never touch the customer. This mirrors what 245
    scripts already did as a fallback (generate_email), but DETERMINISTIC - the
    same customer always gets the same address, so a broker's confirmation can
    still be traced back to them, and a retry does not mint a new identity.
    """
    import re as _re
    base = _re.sub(r"[^A-Za-z0-9]+", "_", (name_full or "customer").strip()).strip("_").lower() or "customer"
    uid = str(user_id or "0")
    return "%s_u%s@privacyprosremoval.com" % (base[:40], uid)


def _build_data_row(email, firstname, lastname, city, zip, state, age,
                    address, phone, birth_day, birth_month, birth_year,
                    area_code, street, county, user_id=None):
    """Build the dataRow dict broker scripts expect. ALL values are passed
    through unchanged: if the caller has e.g. county="" then we pass "".
    We do NOT substitute defaults here. Validation happens in
    `validate_required_pii` below."""
    name_full = "{} {}".format((firstname or "").strip(), (lastname or "").strip()).strip()
    # 2026-10-16: a JSON null in the row snapshot comes out of JSON_UNQUOTE as
    # the four-letter string "null", not as SQL NULL - 865 pending rows held
    # one for age - and a script would have typed it into a form. Treat the
    # literal as empty for every field.
    _nul = ("null", "None", "NULL")
    (email, firstname, lastname, city, zip, state, age, address, phone,
     birth_day, birth_month, birth_year, area_code, street, county) = [
        "" if (isinstance(v, str) and v.strip() in _nul) else v
        for v in (email, firstname, lastname, city, zip, state, age, address, phone,
                  birth_day, birth_month, birth_year, area_code, street, county)]
    return {
        "Verification Email": "webremovals@privacypros.com",
        # Contact details the broker sees. NEVER the customer's own - see
        # _contact_email_for(). The "* Real" keys carry the customer's actual
        # details and are read only by the handful of brokers whose opt-out
        # deletes the record identified BY that e-mail or phone number.
        "User Email": _contact_email_for(name_full, user_id),
        "User Email Real": email or "",
        "Title": "Ms.",
        "Name": name_full,
        "Age": age if age else "",
        "Birth Day": birth_day or "",
        "Birth Month": birth_month or "",
        "Birth Year": birth_year or "",
        "Address": address or "",
        # The real number stays: the owner confirmed (2026-12-13) that brokers
        # need it to match the listing, and calls were not what customers were
        # complaining about. Only the e-mail address is substituted - see
        # _contact_email_for() above.
        "Area Code": area_code or "",
        "Phone Number": phone or "",
        # 2026-10-04: the PHP seeders never write data->'$.street', so Street
        # was "" for every customer and brokers that read dataRow["Street"]
        # (beenverified, bumper, demyst, affinitysolutions) typed nothing.
        "Street": street or address or "",
        "Apartment": "",
        "City": city or "",
        "State": state or "",
        "Zipcode": zip or "",
        "County": county or "",
        # These four were previously hardcoded fake values that got POSTed to
        # brokers. Empty strings are safer: broker scripts will either accept
        # them or visibly fail validation, but at least we're not impersonating
        # someone else with plausible-looking data.
        "Advertising Id": "",
        "Job Title": "",
        "Business Name": "",
        "LinkedIn Profile": "",
        "Status": "",
    }


def validate_required_pii(data_row, target_domain):
    """Returns (ok: bool, missing: list[str]). Empty/None counts as missing."""
    missing = []
    for field in REQUIRED_FIELDS:
        val = data_row.get(field)
        if val is None or (isinstance(val, str) and val.strip() == ""):
            missing.append(field)
    return (len(missing) == 0), missing


def _import_broker(target_domain):
    """Import sites.<target_domain>. Distinguishes 'module file missing' from
    'module file exists but has an import-time error' — the latter is a bug
    in the broker script and shouldn't be silenced as "not implemented"."""
    module_name = "sites." + target_domain
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as e:
        # e.name tells us *which* module was missing. If it's our broker module
        # itself, that's "not implemented". If something downstream is
        # missing (e.g. `from twocaptcha import TwoCaptcha` failed), that's a
        # real bug to surface.
        if getattr(e, "name", None) == module_name:
            raise ModuleMissing(target_domain) from e
        # downstream import error — re-raise so it shows up as a real failure
        raise


# --- screenshot folder: resolve per-run, not per-process ---------------------
#
# Nearly every script in sites/ computes, at *module import* time:
#
#     now            = datetime.datetime.now()
#     current_date   = now.strftime("%Y-%m-%d")
#     screentShotDir = os.path.join(base_dir, "ScreenShot", current_date)
#     os.makedirs(screentShotDir, exist_ok=True)
#
# Python imports each module once per process. This service runs for weeks
# without a restart, so `current_date` froze on the day the service happened
# to start: every screenshot for the entire run piled into that one folder,
# mislabelled for every day after the first, and NTFS degrades badly once a
# directory holds hundreds of thousands of entries.
#
# The broker functions read these names as module *globals* at call time, so
# rebinding them here — once per removal, at the single point where every
# broker module is imported — fixes all 277 scripts without editing any of
# them. Only names the script already defines are rebound, so a script that
# does its own thing is left alone.
_SCREENSHOT_DIR_LOCK = threading.Lock()


def _refresh_screenshot_dir(module):
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    if getattr(module, "current_date", None) == today:
        return  # already current — the common case, no syscall needed
    base = getattr(module, "base_dir", None) or os.getcwd()
    out_dir = os.path.join(base, "ScreenShot", today)
    try:
        with _SCREENSHOT_DIR_LOCK:
            os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        # Don't fail the removal over a screenshot folder; the broker will
        # fall back to whatever path it already had.
        print("[SCREENSHOT_DIR_FAILED] {} {}".format(out_dir, e),
              file=sys.stderr, flush=True)
        return
    if hasattr(module, "now"):
        module.now = datetime.datetime.now()
    if hasattr(module, "current_date"):
        module.current_date = today
    if hasattr(module, "screentShotDir"):
        module.screentShotDir = out_dir


def removal(sio, target_domain, site_url, req_id, user_id, email, firstname,
            lastname, city, zip, state, age, address, phone, birth_day,
            birth_month, birth_year, area_code, street, county):
    """Main entry. Returns the screenshot path on success.
    On failure, raises (caller in manage.py catches and updates DB)."""
    data_row = _build_data_row(
        email, firstname, lastname, city, zip, state, age,
        address, phone, birth_day, birth_month, birth_year,
        area_code, street, county, user_id=user_id)

    data_row["__user_id__"] = user_id  # for per-user throttles in helpers

    # The customer's own address leaves the payload here unless the owner
    # allow-listed this broker. Scripts that read "User Email Real" get
    # nothing and fall through to the generated address - and the ones for
    # which that would be a silent no-op are stopped just below.
    if not _real_email_allowed(target_domain):
        data_row["User Email Real"] = ""
        if target_domain in EMAIL_KEYED_BROKERS:
            print(
                "[REMOVAL_SKIPPED_NEEDS_CUSTOMER_EMAIL] req_id={} user_id={} domain={} "
                "broker keys records by e-mail; owner rule forbids using the customer's "
                "(set REAL_EMAIL_BROKERS to allow)".format(req_id, user_id, target_domain),
                file=sys.stderr, flush=True,
            )
            raise IncompletePII(["customer_email_consent"])
    # The listing URL the dashboard/scan recorded for this broker, if any.
    # Email-path brokers ask for it ("link to the profile" — information.com,
    # 2026-09-18) and the CCPA template includes it when present.
    data_row["Profile URL"] = (site_url or "").strip()
    ok, missing = validate_required_pii(data_row, target_domain)
    if not ok:
        # Surface a structured error so manage.py can mark the row with a
        # specific status and log which fields are missing for ops to fix.
        print(
            "[REMOVAL_SKIPPED_MISSING_PII] req_id={} user_id={} domain={} missing={}".format(
                req_id, user_id, target_domain, ",".join(missing)
            ),
            file=sys.stderr,
            flush=True,
        )
        raise IncompletePII(missing)

    try:
        module = _import_broker(target_domain)
    except ModuleMissing:
        # Don't print traceback for this — it's an expected condition we want
        # the caller to handle cleanly.
        print(
            "[REMOVAL_MODULE_MISSING] req_id={} user_id={} domain={}".format(
                req_id, user_id, target_domain
            ),
            file=sys.stderr,
            flush=True,
        )
        raise

    _refresh_screenshot_dir(module)

    fn = getattr(module, target_domain, None)
    if not callable(fn):
        # The module imported but doesn't export a function with the expected
        # name. Treat as a bug to surface (not as "missing").
        raise AttributeError(
            "sites.{}: no callable named '{}'".format(target_domain, target_domain)
        )

    clean_site_url = (site_url or "").replace("https://", "").replace("http://", "")

    try:
        return fn(data_row, clean_site_url, data_row["User Email"], run_mode="non-headless")
    except ModuleNotFoundError as e:
        # Auto-generated stubs raise this from INSIDE the function (rather
        # than at import time, which the _import_broker path above would
        # catch). Treat it the same as a missing module so the row goes to
        # step=4 (not_implemented) instead of step=3 (real failure).
        if str(e).startswith("sites."):
            print(
                "[REMOVAL_MODULE_MISSING_INVOKE] req_id={} user_id={} domain={}".format(
                    req_id, user_id, target_domain
                ),
                file=sys.stderr,
                flush=True,
            )
            raise ModuleMissing(target_domain) from e
        # any other ModuleNotFoundError = a real bug in the broker (e.g.
        # forgot a `pip install`) — keep the loud failure
        raise
    except Exception:
        # Make sure broker tracebacks land in stderr so they're captured by
        # NSSM's AppStderr rotation. The bare `print(e)` in the old manage.py
        # threw away the traceback which made bug-hunting impossible.
        print(
            "[REMOVAL_BROKER_RAISED] req_id={} user_id={} domain={}".format(
                req_id, user_id, target_domain
            ),
            file=sys.stderr,
        )
        traceback.print_exc()
        raise
