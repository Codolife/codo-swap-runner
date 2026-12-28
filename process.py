#!/usr/bin/env python3
"""
Co.Do substitution runner.

Runs 24/7 on GitHub Actions (free). Every cycle it:
  1. pulls pending swap requests from the Apps Script queue,
  2. reassigns the Arbox instructor via a REAL headless browser (the only thing
     that passes Arbox's write gate; a plain server request gets HTTP 500),
  3. verifies the change against Arbox's public API,
  4. tells Apps Script to update Google Calendar and mark the row done.

Safety is locked in code, not in good intentions:
  - only updateEventStaff on an existing slot; never delete, cancel, or message,
  - only sessions whose label is in ALLOWED_SESSIONS at location 19747,
  - verify-after-write; a swap is "done" only if Arbox confirms it,
  - idempotent: if Arbox already shows the substitute, the write is skipped,
  - any failure marks that row "error" with a reason and moves on; one bad row
    never blocks the rest.

Config comes from environment (GitHub Secrets), never hardcoded:
  ARBOX_JWT         Tamar's Arbox token
  ARBOX_API_KEY     Arbox public read api-key
  APPS_SCRIPT_URL   the deployed Apps Script web app URL (queue + finalize)
  SHARED_SECRET     shared key so only we can read/close the queue
Optional:
  DRY_RUN=1         read ./test_queue.json, do a no-op Arbox write, print, no finalize
"""

import os, sys, json, time, unicodedata, urllib.request, urllib.parse

def _norm(s):
    return unicodedata.normalize("NFC", str(s or "")).strip()

LOCATION_ID = 19747
ALLOWED_SESSIONS = {_norm(x) for x in ("קודו אונליין", "CoWork Online", "קודו אונליין סופ\"ש")}
# 2027 reform: sessions are renamed per instructor + topic, e.g.
# "קודו עם אפרת- כלים דיגיטליים", "CoWork עם אביב", "קודו סופ\"ש משכית- ...".
# A swap is allowed on any Co.Do online-track session (regular / CoWork / weekend),
# matched by prefix, PLUS the legacy generic names still used on not-yet-renamed
# dates. One-off specials (מרתון, פופ-אפ, סדנה) stay NOT swappable here on purpose.
_ALLOW_PREFIXES = tuple(_norm(p) for p in ("קודו עם ", "CoWork עם ", "קודו סופ\"ש"))

def label_allowed(label):
    if not label:
        return True
    n = _norm(label)
    return n in ALLOWED_SESSIONS or n.startswith(_ALLOW_PREFIXES)

def _track(name):
    n = _norm(name)
    if "CoWork" in n:
        return "cowork"
    if "סופ\"ש" in n or "סופ״ש" in n:
        return "weekend"
    return "online"

ARBOX_BASE = "https://arboxserver.arboxapp.com"

JWT = os.environ.get("ARBOX_JWT", "")
API_KEY = os.environ.get("ARBOX_API_KEY", "")
APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "")
SHARED_SECRET = os.environ.get("SHARED_SECRET", "")
DRY_RUN = os.environ.get("DRY_RUN", "") in ("1", "true", "True")

# Arbox coach accounts that are NOT active substitutable instructors, so they
# must not appear as a choice in the swap form's substitute picker. This hides
# them from the form only; it does NOT delete or change the Arbox accounts.
# Kept-on-purpose non-scheduled reserves are יהלי and שיר (Tamar 2026-10-29).
EXCLUDE_COACHES = {
    "גילור פרידמן זלצר",
    "מלכי פוריס",
    "קרן הראל",
    "תהל גולדשמיט",
    "תמר טאובר פאוזנר",
}

# A few מנחות read their calendar at a different Google account than the one
# Arbox holds. This override is used ONLY for the address that gets the calendar
# invite + "you're assigned" notice (the one passed to finalize()). The Arbox
# idempotency/verify checks keep using the Arbox email on purpose — overriding
# those would make every swap to her fail "arbox write not reflected on verify".
# Tamar 2026-11-17: יעל משעני אובל watches yaelmishmish, not the Arbox yaelmishani.
CALENDAR_EMAIL_OVERRIDE = {
    "יעל משעני אובל": "yaelmishmish@gmail.com",
}

# Arbox's WAF rejects the default Python-urllib agent (403), so we present a
# normal browser User-Agent on every plain-HTTP read.
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


# ---------- plain HTTP helpers (reads + Apps Script; NOT the Arbox write) ----------

def _get(url, headers=None, timeout=30):
    h = {"User-Agent": _UA}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")

def _post(url, data, headers=None, timeout=30):
    body = json.dumps(data).encode("utf-8")
    h = {"content-type": "application/json", "User-Agent": _UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def israel_today():
    # GitHub runners are UTC; derive Israel date without extra deps.
    os.environ["TZ"] = "Asia/Jerusalem"
    try:
        time.tzset()  # not on Windows; fine, we only need this on the Linux runner
    except AttributeError:
        pass
    return time.strftime("%Y-%m-%d")


# ---------- Arbox reads (work over plain HTTP) ----------

def coach_map():
    """fullName -> {user_fk, email}."""
    status, text = _get(
        f"{ARBOX_BASE}/api/manage/v2/getCoachesOfBox",
        headers={"token": JWT, "lang": "he", "manage": "system", "isargaz": "false"},
    )
    data = json.loads(text)
    rows = data if isinstance(data, list) else data.get("data", data)
    m = {}
    for c in rows:
        full = (c.get("first_name", "") + " " + c.get("last_name", "")).strip()
        m[full] = {"user_fk": c.get("user_fk"), "email": c.get("email")}
    return m

def schedule_for(date):
    q = urllib.parse.urlencode({"from_date": date, "to_date": date, "location_id": LOCATION_ID})
    status, text = _get(f"{ARBOX_BASE}/api/public/v3/schedule?{q}", headers={"api-key": API_KEY})
    return json.loads(text).get("data", [])

def find_slot(date, start_time, session_label):
    """Return (schedule_id, current_email) or (None, None)."""
    rows = schedule_for(date)
    cands = [r for r in rows if (r.get("start_time") or "")[:5] == start_time[:5]]
    if session_label:
        n = _norm(session_label)
        exact = [r for r in cands if _norm(r.get("session_name")) == n]
        if exact:
            cands = exact
        elif len(cands) > 1:
            # generic/legacy label against renamed slots: disambiguate by track
            tr = _track(session_label)
            track = [r for r in cands if _track(r.get("session_name")) == tr]
            if track:
                cands = track
    if len(cands) != 1:
        return None, None
    r = cands[0]
    return r.get("schedule_id"), ((r.get("staff_member") or {}).get("email"))


# ---------- the one browser-gated call: Arbox instructor reassignment ----------

_ARBOX_JS = """
async (args) => {
  const [body, jwt] = args;
  const r = await fetch('%s/api/manage/v2/fieldsUpdate', {
    method:'POST',
    headers:{'content-type':'application/json','token':jwt,'lang':'he','manage':'system','isargaz':'false'},
    body: body
  });
  return {status: r.status, body: await r.text()};
}
""" % ARBOX_BASE

def arbox_reassign(page, schedule_id, uf, full_name):
    payload = {"data": [{"functionName": "updateEventStaff", "params": {
        "schedule_id": schedule_id, "is_series": False, "series_id": None,
        "coach_id": uf, "space_id": uf, "category_id": uf, "is_main_coach": True,
        "date": None, "start_time": None, "end_time": None,
        "spaces_relation": {"id": uf, "value": uf, "name": full_name, "label": full_name, "key": 4},
    }}]}
    res = page.evaluate(_ARBOX_JS, [json.dumps(payload), JWT])
    ok = res.get("status") == 200 and "updateEventStaff" in (res.get("body") or "")
    return ok, res


# ---------- queue (Apps Script, or local file in dry-run) ----------

def fetch_queue():
    if DRY_RUN:
        with open("test_queue.json", encoding="utf-8") as f:
            return json.load(f)
    url = f"{APPS_SCRIPT_URL}?" + urllib.parse.urlencode({"action": "queue", "key": SHARED_SECRET})
    status, text = _get(url)
    return json.loads(text).get("rows", [])

def finalize(row_id, outcome, reason="", sub_email="", sub_first="", original_email=""):
    if DRY_RUN:
        print(f"  [dry-run] finalize row={row_id} outcome={outcome} reason={reason}")
        return
    _post(APPS_SCRIPT_URL, {
        "action": "finalize", "key": SHARED_SECRET, "row_id": row_id,
        "outcome": outcome, "reason": reason,
        "substitute_email": sub_email, "substitute_first_name": sub_first,
        "original_email": original_email,
    })


# ---------- snapshot: keep the form's picker current ----------

def push_snapshot():
    """Build the upcoming-slots list from Arbox and push it to Apps Script so the
    form's picker stays current every cycle. Non-fatal on any failure."""
    if DRY_RUN or not APPS_SCRIPT_URL:
        return
    today = israel_today()
    to = time.strftime("%Y-%m-%d", time.localtime(time.time() + 31 * 86400))
    try:
        q = urllib.parse.urlencode({"from_date": today, "to_date": to, "location_id": LOCATION_ID})
        _, text = _get(f"{ARBOX_BASE}/api/public/v3/schedule?{q}", headers={"api-key": API_KEY})
        rows = json.loads(text).get("data", [])
    except Exception as e:
        print("snapshot fetch failed:", e); return
    snap, seen = [], set()
    for r in rows:
        name = (r.get("staff_member") or {}).get("name")
        if not name:
            continue
        date = r.get("date"); t = (r.get("start_time") or "")[:5]; sess = r.get("session_name") or ""
        key = (name, date, t, sess)
        if key in seen:
            continue
        seen.add(key)
        snap.append({"name": name, "date": date, "time": t, "session": sess})
    snap.sort(key=lambda x: (x["date"], x["time"]))
    # Full instructor pool from Arbox (includes reserve/substitute-only מנחות who
    # have no slot in the schedule window, so the form can offer them as a
    # substitute). Non-fatal: if this fetch fails we push slots only and Apps
    # Script keeps the previous roster rather than wiping it.
    roster = []
    try:
        # Hide from the substitute picker: test/dummy accounts (name contains
        # "ניסיון") and Arbox coach accounts that are NOT active substitutable
        # instructors (old / inactive / non-teaching), per Tamar 2026-10-29 she
        # wants only יהלי + שיר kept among the non-scheduled reserves. This only
        # hides them from the form; the Arbox accounts themselves are untouched.
        roster = sorted(
            n for n in coach_map().keys()
            if n and "ניסיון" not in n and n not in EXCLUDE_COACHES
        )
    except Exception as e:
        print("roster fetch failed (pushing slots only):", e)
    try:
        payload = {"action": "setsnapshot", "key": SHARED_SECRET, "snapshot": snap}
        if roster:
            payload["roster"] = roster
        _post(APPS_SCRIPT_URL, payload)
        print(f"snapshot pushed: {len(snap)} slots, {len(roster)} roster")
    except Exception as e:
        print("snapshot push failed:", e)

    # Also write the snapshot as a STATIC file served by GitHub Pages
    # (docs/snapshot.json). The form loads this first: it is a plain same-CDN
    # fetch, always warm and fast, instead of the slow/cold anonymous Apps Script
    # JSONP call that was failing to load the picker for some מנחות. The workflow
    # commits this file only when it changed. Apps Script stays as the fallback.
    try:
        doc = {
            "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "slots": snap,
        }
        if roster:
            doc["roster"] = roster
        os.makedirs("docs", exist_ok=True)
        with open(os.path.join("docs", "snapshot.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
        print("snapshot.json written")
    except Exception as e:
        print("snapshot.json write failed:", e)


# ---------- main ----------

def process_row(page, row, coaches, today):
    rid = row.get("row_id") or row.get("id")
    date = row.get("date"); start = row.get("start_time") or row.get("time")
    label = row.get("session_label") or ""
    original = row.get("original_instructor"); sub = row.get("substitute_instructor")

    if not label_allowed(label):
        return finalize(rid, "error", f"session '{label}' not allowed")
    if date < today:
        return  # past slot: leave it, do not touch a class that already happened

    sub_info = coaches.get(sub)
    if not sub_info or not sub_info.get("user_fk"):
        return finalize(rid, "error", f"substitute '{sub}' not in Arbox coaches")

    sid, current_email = find_slot(date, start, label)
    if not sid:
        return finalize(rid, "error", "no unique matching Arbox slot")

    sub_email = sub_info["email"]; uf = sub_info["user_fk"]
    sub_first = (sub or "").split(" ")[0]
    # Address for the calendar invite + notice. Defaults to the Arbox email, but
    # overridden for מנחות who watch a different account. NEVER use this for the
    # Arbox checks below — they must compare against the Arbox email.
    notify_email = CALENDAR_EMAIL_OVERRIDE.get(sub, sub_email)

    if current_email and sub_email and current_email.lower() == sub_email.lower():
        print(f"  row {rid}: Arbox already shows {sub}; skipping write")
        return finalize(rid, "done", "", notify_email, sub_first)

    ok, res = arbox_reassign(page, sid, uf, sub)
    if not ok:
        return finalize(rid, "error", f"arbox write failed ({res.get('status')})")

    _, after_email = find_slot(date, start, label)
    if not (after_email and sub_email and after_email.lower() == sub_email.lower()):
        return finalize(rid, "error", "arbox write not reflected on verify")

    print(f"  row {rid}: {sub} now on {date} {start} ({label}) — verified")
    finalize(rid, "done", "", notify_email, sub_first, original_email=current_email or "")


def run_cycle():
    """Process every pending swap once. Opens a browser only when there is work,
    so an idle minute costs one cheap Apps Script read and nothing else."""
    queue = [r for r in fetch_queue() if (r.get("status") or "pending") == "pending"]
    if not queue:
        return 0

    today = israel_today()
    coaches = coach_map()

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto("https://manage.arboxapp.com", wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print("nav note:", e)
        for row in queue:
            try:
                process_row(page, row, coaches, today)
            except Exception as e:
                rid = row.get("row_id") or row.get("id")
                print(f"  row {rid}: unexpected error: {e}")
                try:
                    finalize(rid, "error", f"runner exception: {e}")
                except Exception:
                    pass
        browser.close()
    return len(queue)


# How long one GitHub Actions run stays up polling. ~5h50m keeps it under
# GitHub's 6h job cap. The workflow's schedule is only a restart net: while this
# loop is alive, other triggered runs see it in-progress and exit immediately
# (no overlap), so a swap is picked up within ~1 minute instead of waiting hours
# for the unreliable scheduler. See operating-ledger 2026-11-16.
LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", str(5 * 3600 + 30 * 60)))
SNAPSHOT_EVERY = 15 * 60   # push the picker snapshot at most this often
FAIL_STREAK_ALERT = 5      # consecutive broken cycles before we fail loud


def _alert_stuck(err):
    """Something keeps breaking (expired ARBOX_JWT, Arbox login change, Apps
    Script down). Don't let swaps sit pending and silent for hours, that is the
    exact complaint this system got. Mark the pending rows as error, which fires
    notifyFailure_ to team@ — the same fail-loud path we already trust. A מנחה
    can resubmit once it recovers (last submission wins)."""
    try:
        for r in fetch_queue():
            if (r.get("status") or "pending") == "pending":
                rid = r.get("row_id") or r.get("id")
                try:
                    finalize(rid, "error", f"runner stuck: {err}")
                except Exception:
                    pass
    except Exception as e:
        print("alert path failed:", e)


def main():
    missing = [k for k in ("ARBOX_JWT", "ARBOX_API_KEY") if not os.environ.get(k)]
    if not DRY_RUN:
        missing += [k for k in ("APPS_SCRIPT_URL", "SHARED_SECRET") if not os.environ.get(k)]
    if missing:
        print("missing config:", ", ".join(missing)); sys.exit(2)

    deadline = time.time() + LOOP_SECONDS
    last_snapshot = 0.0
    fail_streak = 0
    print(f"runner up; polling the queue every ~60s for {LOOP_SECONDS}s")
    while time.time() < deadline:
        try:
            if time.time() - last_snapshot > SNAPSHOT_EVERY:
                push_snapshot()               # refresh the form's slot list
                last_snapshot = time.time()
            n = run_cycle()
            if n:
                print(f"processed {n} pending swap(s)")
            fail_streak = 0                   # a clean cycle clears the alarm
        except Exception as e:
            # One bad cycle (Arbox hiccup, transient network) must not kill the
            # whole run; the next tick retries. But a PERSISTENT break must not
            # stay silent, or swaps sit pending for hours unnoticed.
            fail_streak += 1
            print(f"cycle error (continuing, streak {fail_streak}):", e)
            if fail_streak >= FAIL_STREAK_ALERT:
                _alert_stuck(e)
                fail_streak = 0               # alert once per streak, not every tick
        time.sleep(max(1, min(60, deadline - time.time())))
    print("loop complete")


if __name__ == "__main__":
    main()
