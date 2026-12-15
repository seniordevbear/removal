"""
Confirmation-mailbox sweep (2026-10-06).

Runs inside manage.py every SWEEP_INTERVAL seconds (also usable standalone:
    Scripts\\python.exe -c "import lib.mailbox_sweep as s; s.sweep_once()"
).

What it does with every UNREAD message in INBOX / Spam / Spam_Rejected:

  1. Bounces ("Undeliverable", "Delivery Status Notification") -- reads the
     dead recipient address and the X-PD-Broker / X-PD-User headers our CCPA
     mails carry, marks that customer's row for that broker step=3 with the
     reason, and records the address in dead_privacy_emails.json so
     run_ccpa_email_optout stops sending to it (the broker then parks as
     "no automation" instead of being reported as removed).
  2. Confirmation / verification mails that no live run is waiting for (the
     run already timed out, or the mail arrived hours later) -- opens the
     confirmation link with a plain GET, marks the message read, and marks
     the matching row removed when the mail names the customer alias and
     the broker can be identified.
  3. Everything else is left unread for a person to look at.

Nothing here sends mail.
"""
import email
import json
import logging
import os
import re
import threading
import time
from email import policy

log = logging.getLogger("pd.mailbox_sweep")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEAD_FILE = os.path.join(_ROOT, "dead_privacy_emails.json")
_lock = threading.Lock()

_CONFIRM_SUBJECT = re.compile(r"verify|confirm|complete (your )?opt|validate", re.I)
_BOUNCE_SUBJECT = re.compile(r"undeliverable|delivery status notification|delivery failure|mail delivery failed|returned mail", re.I)


def load_dead():
    try:
        with open(DEAD_FILE, encoding="utf-8") as f:
            return {k.lower(): v for k, v in json.load(f).items()}
    except Exception:
        return {}


def record_dead(address, reason):
    address = (address or "").lower().strip()
    if not address or "@" not in address:
        return
    with _lock:
        d = load_dead()
        if address not in d:
            d[address] = {"since": time.strftime("%Y-%m-%d"), "reason": reason[:120]}
            with open(DEAD_FILE, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1, sort_keys=True)
            log.warning("privacy address marked dead: %s (%s)", address, reason[:80])


def is_dead(address):
    return (address or "").lower().strip() in load_dead()


def _text(msg):
    parts = []
    for p in msg.walk():
        ct = p.get_content_type()
        if ct in ("text/plain", "text/html", "message/delivery-status"):
            try:
                parts.append(p.get_content())
            except Exception:
                try:
                    parts.append(p.get_payload(decode=True).decode("utf-8", "replace"))
                except Exception:
                    pass
        elif ct == "message/rfc822":
            try:
                inner = p.get_payload()[0]
                parts.append("X-PD-Broker: %s\nX-PD-User: %s\nTo: %s\n" % (
                    inner.get("X-PD-Broker", ""), inner.get("X-PD-User", ""), inner.get("To", "")))
            except Exception:
                pass
    return "\n".join(str(x) for x in parts)


def _bounced_address(text):
    for pat in (r"Final-Recipient:\s*rfc822;\s*([\w.+-]+@[\w.-]+\.\w+)",
                r"Original-Recipient:\s*rfc822;\s*([\w.+-]+@[\w.-]+\.\w+)",
                r"(?:wasn't delivered to|couldn't be delivered to|Your message to)\s+([\w.+-]+@[\w.-]+\.\w+)"):
        m = re.search(pat, text, re.I)
        if m and "privacypros" not in m.group(1).lower():
            return m.group(1).lower()
    return None


def _mark_row(conn, user_id, broker, step, reason, only_steps=None):
    """only_steps: restrict to rows currently at these steps. A broker reply
    that un-removes a row must touch step=2 only - the same (user, broker)
    pair can hold a retired step=4 or a missing-PII step=5 row, and those
    must not be dragged back into the retry queue by a stray e-mail."""
    if not (conn and user_id and broker):
        return 0
    cur = conn.cursor()
    try:
        guard = ""
        params_tail = (user_id, broker)
        if only_steps:
            guard = " AND step IN (%s)" % ",".join(["%s"] * len(only_steps))
            params_tail = params_tail + tuple(int(x) for x in only_steps)
        if reason:
            cur.execute(
                "UPDATE results SET step = %s, data = JSON_SET(COALESCE(data, '{}'), "
                "'$.pipeline_last_error', %s, '$.pipeline_last_error_at', NOW()) "
                "WHERE user_id = %s AND target_domain = %s AND kind = 1" + guard,
                (step, reason[:255]) + params_tail)
        else:
            cur.execute(
                "UPDATE results SET step = %s, last_removed_at = NOW(), data = JSON_REMOVE(COALESCE(data, '{}'), "
                "'$.pipeline_last_error', '$.pipeline_last_error_at') "
                "WHERE user_id = %s AND target_domain = %s AND kind = 1" + guard,
                (step,) + params_tail)
        conn.commit()
        return cur.rowcount
    finally:
        cur.close()


def _broker_from_sender(sender):
    host = (re.search(r"@([\w.-]+)", sender or "") or [None, ""])[1].lower()
    host = re.sub(r"^(mail|m|e|noreply|no-reply|privacy|support)\.", "", host)
    return re.sub(r"[^a-z0-9]", "", host) if host else ""


def _record_reply(conn, user_id, broker, category, subject):
    """Write what the broker said onto that customer's row for that broker.

    The step is deliberately left alone. "We hold no data about this person"
    probably means the customer was never listed, which is a fine outcome and
    a bad label - but turning 7,620 rows from "removed" into something else is
    the owner's call, not a sweep's. What the sweep can do is stop the answer
    being thrown away: the row now carries the broker's own verdict and the
    date, so a report, an audit or a person can tell "we removed you" from
    "they had nothing on you" instead of printing the same word for both.
    """
    if not (conn and user_id and broker and category):
        return 0
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE results SET data = JSON_SET(COALESCE(data, '{}'), "
            "  '$.broker_reply', %s, "
            "  '$.broker_reply_at', NOW(), "
            "  '$.broker_reply_subject', %s), "
            "  updated_at = updated_at "
            "WHERE user_id = %s AND target_domain IN (%s, %s, %s) AND kind = 1",
            (category, (subject or "")[:180], user_id, broker, broker + "us", broker + "eu"))
        conn.commit()
        return cur.rowcount
    finally:
        cur.close()


_QUOTED_EMAIL = re.compile(r"Email:\s*<?([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})>?", re.I)
_SUBJECT_NAME = re.compile(r"Request\s*-\s*(.+?)\s*$", re.I)
# 2026-12-08: the reference token we now put in the subject (and the
# contact-form body) - "[PD-U<id>]". Since broker replies no longer
# quote the customer's email (they never see it), this is the primary
# way a reply is tied back to a customer. Exact id, no ambiguity.
_REF_TOKEN = re.compile(r"PD-U(\d+)")


def _resolve_user(conn, text, subject):
    """Find which customer a broker reply is about.

    The sweep recorded nothing for its first two days - 'skipped': 424 on
    every run - because it wanted X-PD-User, and that header only survives
    inside a bounce's attached original. A broker answering by hand does not
    attach our mail; it quotes it. Two things in the quote identify the
    customer, in order of trust:

      1. the body line we wrote, "  Email:   jane@example.com" - exact match
         against users.email;
      2. the subject we wrote, "... Request - Jane Smith", carried back as
         "Re: ... Request - Jane Smith" - used only when exactly one account
         has that first+last name, because two Jane Smiths would mean guessing.
    """
    if not conn:
        return None
    # 1. the reference token we control, carried in the subject (survives
    #    "Re:") or the quoted body. Primary since 2026-12-08: replies no longer
    #    contain the customer's email, because the customer is never exposed.
    tok = _REF_TOKEN.search(subject or "") or _REF_TOKEN.search(text or "")
    if tok:
        cur = conn.cursor()
        try:
            cur.execute("SELECT id FROM users WHERE id = %s LIMIT 1", (int(tok.group(1)),))
            hit = cur.fetchone()
        finally:
            cur.close()
        if hit:
            return int(hit[0])
    m = _QUOTED_EMAIL.search(text or "")
    if m:
        cur = conn.cursor()
        try:
            cur.execute("SELECT id FROM users WHERE email = %s LIMIT 2", (m.group(1).strip().lower(),))
            hits = cur.fetchall()
        finally:
            cur.close()
        if len(hits) == 1:
            return int(hits[0][0])
    _subj = _REF_TOKEN.sub("", subject or "").replace("[PD-U]", "")
    _subj = re.sub(r"\[\s*\]", "", _subj)
    m = _SUBJECT_NAME.search(re.sub(r"^\s*(re|fw|fwd)\s*:\s*", "", _subj, flags=re.I))
    if m:
        parts = m.group(1).split()
        if len(parts) >= 2:
            cur = conn.cursor()
            try:
                cur.execute("SELECT id FROM users WHERE firstname = %s AND lastname = %s LIMIT 2",
                            (parts[0], parts[-1]))
                hits = cur.fetchall()
            finally:
                cur.close()
            if len(hits) == 1:
                return int(hits[0][0])
    return None


def sweep_once(conn=None):
    from lib.email_verification import imap_connect, FOLDERS, extract_links, pick_link, _IMAP_SLOTS
    from lib.broker_replies import classify, is_broker_reply
    import requests
    stats = {"bounces": 0, "confirmations_opened": 0, "rows_failed": 0, "rows_removed": 0, "skipped": 0}
    # Share the process-wide IMAP session cap with the confirmation waits, so
    # the sweep can never be the connection that tips Gmail into throttling.
    _IMAP_SLOTS.acquire()
    try:
        m = imap_connect()
    except Exception:
        _IMAP_SLOTS.release()
        raise
    try:
        for folder in FOLDERS:
            try:
                typ, _ = m.select('"%s"' % folder, readonly=False)
            except Exception:
                continue
            if typ != "OK":
                continue
            typ, data = m.search(None, "UNSEEN")
            ids = data[0].split() if typ == "OK" else []
            for i in ids[-200:]:
                try:
                    typ, d = m.fetch(i, "(BODY.PEEK[])")
                    if not d or not d[0]:
                        continue
                    msg = email.message_from_bytes(d[0][1], policy=policy.default)
                except Exception:
                    continue
                subject = str(msg.get("Subject", ""))
                sender = str(msg.get("From", ""))
                to = str(msg.get("To", ""))
                text = _text(msg)

                if _BOUNCE_SUBJECT.search(subject):
                    addr = _bounced_address(text)
                    broker = (re.search(r"X-PD-Broker:\s*(\S+)", text) or [None, ""])[1]
                    user_id = (re.search(r"X-PD-User:\s*(\d+)", text) or [None, ""])[1]
                    stats["bounces"] += 1
                    if addr:
                        record_dead(addr, "bounced: " + subject[:60])
                    if broker and user_id:
                        stats["rows_failed"] += _mark_row(conn, int(user_id), broker, 3, "privacy email bounced: " + (addr or "?"))
                    m.store(i, "+FLAGS", "\\Seen")
                    continue

                if _CONFIRM_SUBJECT.search(subject):
                    link = pick_link(extract_links(text))
                    if not link:
                        stats["skipped"] += 1
                        continue
                    try:
                        r = requests.get(link, timeout=30, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                        ok = r.status_code < 400
                    except Exception as e:
                        ok = False
                        log.warning("confirmation link failed for %r: %s", subject[:60], e)
                    stats["confirmations_opened"] += 1 if ok else 0
                    log.info("confirmation %s: %r -> %s (%s)", "opened" if ok else "FAILED", subject[:70], link[:90], folder)
                    m.store(i, "+FLAGS", "\\Seen")
                    continue

                # Everything else used to be left unread "for a person to look
                # at", and nobody did. Classify it and put the broker's answer
                # on the row. Still left unread, so a person can review it.
                sender = str(msg.get("From", ""))
                if is_broker_reply(sender):
                    category = classify(subject, text)
                    broker = (re.search(r"X-PD-Broker:\s*(\S+)", text) or [None, ""])[1]
                    user_id = (re.search(r"X-PD-User:\s*(\d+)", text) or [None, ""])[1]
                    if not broker:
                        broker = _broker_from_sender(sender)
                    if not user_id and category not in ("autoreply", "unclassified"):
                        user_id = _resolve_user(conn, text, subject)
                    if broker and user_id and category not in ("autoreply", "unclassified"):
                        n = _record_reply(conn, int(user_id), broker, category, subject)
                        # 2026-12-15: "refused" and "needs_verification" both
                        # mean the removal has NOT happened (lib/broker_replies
                        # MEANING), yet 41 such rows sat at step=2 "removed" -
                        # 38 of them paying customers - because a row is marked
                        # removed the moment the script returns, before the
                        # broker has said anything. no_data_found stays the
                        # owner's call (it is often "you were never listed").
                        # These two are not ambiguous: the row goes to step=3
                        # with the broker's own words as the reason, so it is
                        # retried or escalated instead of reported as done.
                        if category in ("refused", "needs_verification"):
                            try:
                                flipped = _mark_row(conn, int(user_id), broker, 3,
                                                    "broker says %s: %s" % (category, (subject or "")[:120]),
                                                    only_steps=(2,))
                                if flipped:
                                    stats["rows_unremoved"] = stats.get("rows_unremoved", 0) + flipped
                            except Exception:
                                log.exception("could not flip %s/%s after %s", user_id, broker, category)
                        if n:
                            stats["replies_recorded"] = stats.get("replies_recorded", 0) + n
                            stats.setdefault("by_category", {})
                            stats["by_category"][category] = stats["by_category"].get(category, 0) + 1
                            continue
                stats["skipped"] += 1
    finally:
        try:
            m.logout()
        except Exception:
            pass
        _IMAP_SLOTS.release()
    log.info("mailbox sweep: %s", stats)
    return stats


def sweep_loop(connect, interval=900):
    """Run sweep_once forever; `connect` returns a fresh DB connection."""
    time.sleep(60)
    while True:
        conn = None
        try:
            conn = connect()
            sweep_once(conn)
        except Exception as e:
            log.warning("mailbox sweep failed: %s: %s", type(e).__name__, e)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        time.sleep(interval)
