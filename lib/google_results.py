"""Read the organic results off a Google search page.

Written 2026-12-07 from three pages captured on the VPS itself
(capture_forms.py google), not from guesswork - the last three silent bugs
in this codebase were all monkeypatches written against an assumed shape.

What the markup actually looks like today:

    <div class="yuRUbf">
      <a href="/goto?url=CAESbgHEIkXXXrAW...">      <- encrypted redirect
        <h3 class="LC20lb">John Smith (explorer)</h3>
        <cite>https://en.wikipedia.org<span> › wiki › John_Smith_(explorer)</span></cite>
      </a>
    </div>

Two limits follow from that, and both are permanent until Google changes:

  * The href is an opaque token, not the destination. It does not base64
    decode to anything - it is encrypted server-side. The only way to get an
    exact URL is to follow the redirect, one page load per result.
  * <cite> carries the readable address, but Google truncates long paths with
    an ellipsis ("https://www.nps.gov › jame › learn › historyculture › lif...").
    Across the three captures 25-50% of results were truncated.

So a result's DOMAIN and TITLE are reliable; its full PATH often is not. That
is enough to tell a customer which sites still carry them, which is the job
here. It is NOT enough for Google's own removal form, which wants exact URLs -
that needs the redirect followed, and is a separate decision because
automating it is against Google's terms of service.
"""

# Pulled from the live DOM rather than parsed out of saved HTML: the page is
# right there, and textContent sidesteps entity decoding and nested markup.
_EXTRACT_JS = r"""
var out = [], seen = {};
var root = document.querySelector('#rso') || document.body;
root.querySelectorAll('h3').forEach(function (h3) {
    var title = (h3.textContent || '').trim();
    if (!title) { return; }
    var a = h3.closest('a');
    var scope = a || h3.closest('div');
    var cite = null;
    for (var i = 0; i < 4 && scope && !cite; i++) {
        cite = scope.querySelector('cite');
        scope = scope.parentElement;
    }
    var shown = cite ? (cite.textContent || '').trim() : '';
    // "https://host › a › b" -> host, and keep the breadcrumb as given
    var domain = shown.split('›')[0].trim();
    if (!/^https?:\/\//.test(domain)) { return; }   // follower counts, ads, people-also-ask
    var key = domain + '|' + title;
    if (seen[key]) { return; }
    seen[key] = 1;
    out.push({
        domain: domain,
        title: title.slice(0, 300),
        shown_url: shown.slice(0, 400),
        truncated: /…|\.\.\./.test(shown),
        redirect: a ? (a.getAttribute('href') || '').slice(0, 400) : ''
    });
});
return out.slice(0, 40);
"""


def read_google_results(page):
    """Organic results on the page, best effort. Never raises.

    Returns a list of dicts: domain, title, shown_url, truncated, redirect.
    An empty list means the page had no readable results - a bot wall, a
    consent interstitial, or genuinely nothing - and the caller still has its
    screenshot, so a scan is never worse off than before this existed.
    """
    try:
        rows = page.run_js(_EXTRACT_JS)
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    clean = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        domain = str(r.get("domain") or "").strip()
        if not domain.startswith(("http://", "https://")):
            continue
        host = domain.split("//", 1)[-1].split("/")[0].lower()
        if host.endswith("google.com") or host.endswith("google.com.hk"):
            continue            # Google's own cards, not a third-party listing
        clean.append({
            "domain": domain,
            "host": host,
            "title": str(r.get("title") or "")[:300],
            "shown_url": str(r.get("shown_url") or "")[:400],
            "truncated": bool(r.get("truncated")),
        })
    return clean


def summarise(results, first_name="", last_name=""):
    """A compact record for results.data: what was found, and what matched.

    `matched` is the subset whose title mentions the customer's name, which is
    the set worth showing them first. It is a hint, not a judgement - a listing
    can concern someone without naming them in the title.
    """
    first = (first_name or "").strip().lower()
    last = (last_name or "").strip().lower()
    matched = []
    for r in results:
        t = (r.get("title") or "").lower()
        if (first and first in t) or (last and last in t):
            matched.append(r["host"])
    return {
        "count": len(results),
        "hosts": sorted({r["host"] for r in results}),
        "named": sorted(set(matched)),
        "truncated": sum(1 for r in results if r.get("truncated")),
        "results": results[:25],
    }
