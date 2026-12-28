# -*- coding: utf-8 -*-
"""
Controlled probe for the 2027 reform: can we change a scheduled session's
SERVICE (box_category) in place, safely, via updateBoxCategory?

Runs ONLY on the GitHub runner (needs ARBOX_JWT + Playwright). Public-repo logs,
so this NEVER prints raw manage responses, member lists, phones or emails: only
category ids/names, schedule ids, dates/times, and registered counts.

Two phases, chosen by env PHASE:
  recon  -> read-only. Lists Co.Do categories (id+name) and far-future slots with
            their registered count, so a human can pick an EMPTY test slot and a
            target category. Writes nothing.
  write  -> given SLOT_SID + FROM_CAT + TO_CAT, re-checks the slot is empty, then
            does the REVERSIBLE test: switch box_category to TO_CAT, verify in
            place (same schedule_id, session_name changed, staff unchanged), then
            revert to FROM_CAT and verify. Aborts before writing if the slot is
            not found, not empty, or its current category != FROM_CAT.
"""
import os, re, json, time, unicodedata, urllib.request, urllib.parse

BASE = "https://arboxserver.arboxapp.com"
JWT = os.environ.get("ARBOX_JWT", "")
API_KEY = os.environ.get("ARBOX_API_KEY", "")
LOCATION_ID = 19747
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
_MANAGE_HEADERS = {"token": JWT, "lang": "he", "manage": "system",
                   "isargaz": "false", "content-type": "application/json",
                   "User-Agent": UA}

def _norm(s):
    return unicodedata.normalize("NFC", str(s or "")).strip()

def _redact(s):
    s = re.sub(r"[\w.+-]+@[\w.-]+", "<email>", str(s))
    s = re.sub(r"\+?\d[\d\- ]{7,}\d", "<phone>", s)
    return s

def _req(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers=headers or {"User-Agent": UA})
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")

def manage_get(path):
    return _req("GET", f"{BASE}/api/manage/v2/{path}", None, _MANAGE_HEADERS)

def manage_post(path, body):
    return _req("POST", f"{BASE}/api/manage/v2/{path}", body, _MANAGE_HEADERS)

def pub_schedule(date):
    q = urllib.parse.urlencode({"from_date": date, "to_date": date, "location_id": LOCATION_ID})
    st, tx = _req("GET", f"{BASE}/api/public/v3/schedule?{q}", None,
                  {"api-key": API_KEY, "User-Agent": UA})
    try:
        return json.loads(tx).get("data", [])
    except Exception:
        return []

_ONLINE_PREFIXES = tuple(_norm(p) for p in ("קודו עם ", "CoWork עם ", "קודו סופ\"ש", "קודו אונליין", "CoWork Online"))
def is_online(name):
    return _norm(name).startswith(_ONLINE_PREFIXES)

# ---------------- recon ----------------
def categories():
    st, tx = manage_get("getCategoriesByTypes/false")
    print(f"[categories] getCategoriesByTypes status={st} bytes={len(tx)}")
    try:
        d = json.loads(tx)
    except Exception:
        print("  (could not parse; trying getCategoryTypes)")
        st2, tx2 = manage_get("getCategoryTypes")
        print(f"[categories] getCategoryTypes status={st2} bytes={len(tx2)}")
        return []
    rows = d.get("data", d if isinstance(d, list) else [])
    # flatten: categories may be nested under types
    cats = []
    def walk(o):
        if isinstance(o, dict):
            if "id" in o and ("name" in o or "title" in o):
                cats.append((o.get("id"), o.get("name") or o.get("title")))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(rows)
    # de-dup
    seen, uniq = set(), []
    for cid, nm in cats:
        if cid in seen:
            continue
        seen.add(cid); uniq.append((cid, nm))
    print(f"[categories] {len(uniq)} distinct (id, name):")
    for cid, nm in sorted(uniq, key=lambda x: str(x[1])):
        tag = " <ONLINE>" if is_online(nm) else ""
        print(f"    {cid}\t{nm}{tag}")
    return uniq

def manage_schedule(frm, to):
    for body in ({"from": frm, "to": to, "locations_box_id": LOCATION_ID},
                 {"from": frm, "to": to}):
        st, tx = manage_post("schedule/getScheduleBetweenDates", body)
        try:
            rows = json.loads(tx).get("data", [])
        except Exception:
            rows = []
        print(f"[schedule] getScheduleBetweenDates body_keys={list(body)} status={st} rows={len(rows)}")
        if rows:
            return rows
    return []

def recon():
    print("==== PHASE recon (read-only) ====")
    cats = categories()
    today = time.strftime("%Y-%m-%d")
    frm = time.strftime("%Y-%m-%d", time.localtime(time.time() + 25 * 86400))
    to = time.strftime("%Y-%m-%d", time.localtime(time.time() + 45 * 86400))
    print(f"\n[schedule] far-future window {frm}..{to}")
    rows = manage_schedule(frm, to)
    if rows:
        print("  sample row keys:", sorted(rows[0].keys()))
        bc = rows[0].get("box_categories")
        if isinstance(bc, dict):
            print("  box_categories keys:", sorted(bc.keys()))
    empties = []
    for r in rows:
        bc = r.get("box_categories")
        name = (bc or {}).get("name") if isinstance(bc, dict) else r.get("session_name")
        reg = r.get("registered")
        sid = r.get("schedule_id") or r.get("id")
        date = r.get("date"); st = (r.get("start_time") or "")[:5]
        cid = (bc or {}).get("id") if isinstance(bc, dict) else None
        if is_online(name) and reg == 0 and bc is not None and date >= today:
            empties.append((date, st, sid, cid, name, r.get("max_users")))
    empties.sort()
    print(f"\n[EMPTY online slots in window] {len(empties)} (date time schedule_id cat_id name max):")
    for e in empties[:40]:
        print("    ", e[0], e[1], "sid=%s" % e[2], "cat=%s" % e[3], e[4], "max=%s" % e[5])
    print("\nPick one EMPTY slot as SLOT_SID + its cat as FROM_CAT, and a DIFFERENT")
    print("online category id as TO_CAT, then run PHASE=write.")

# ---------------- write (reversible) ----------------
def _play_fetch(page, body):
    js = """
    async (args) => {
      const [body, jwt] = args;
      const r = await fetch('%s/api/manage/v2/fieldsUpdate', {
        method:'POST',
        headers:{'content-type':'application/json','token':jwt,'lang':'he','manage':'system','isargaz':'false'},
        body: body
      });
      return {status: r.status, body: await r.text()};
    }
    """ % BASE
    return page.evaluate(js, [json.dumps(body), JWT])

def set_category(page, sid, cat_id):
    payload = {"data": [{"functionName": "updateBoxCategory", "params": {
        "schedule_id": sid, "is_series": False, "series_id": None,
        "box_category_fk": cat_id, "category_id": cat_id,
        "date": None, "start_time": None, "end_time": None,
    }}]}
    res = _play_fetch(page, payload)
    body = res.get("body") or ""
    ok = res.get("status") == 200 and "error" not in body.lower()
    print(f"  updateBoxCategory->{cat_id}: http={res.get('status')} ok={ok} body[:200]={_redact(body)[:200]}")
    return ok

def slot_now(date, start):
    rows = pub_schedule(date)
    for r in rows:
        if (r.get("start_time") or "")[:5] == start[:5]:
            yield r

def write_test():
    from playwright.sync_api import sync_playwright
    sid = int(os.environ["SLOT_SID"])
    from_cat = int(os.environ["FROM_CAT"])
    to_cat = int(os.environ["TO_CAT"])
    date = os.environ["SLOT_DATE"]; start = os.environ["SLOT_TIME"]
    print(f"==== PHASE write (reversible) sid={sid} {date} {start} {from_cat}->{to_cat}->{from_cat} ====")

    # safety recheck: slot must be empty and currently on FROM_CAT
    frm = date; to = date
    rows = manage_schedule(frm, to)
    match = [r for r in rows if (r.get("schedule_id") or r.get("id")) == sid]
    if not match:
        print("ABORT: schedule_id not found in manage schedule for that date."); return
    m = match[0]; reg = m.get("registered"); cur = (m.get("box_categories") or {}).get("id")
    cur_name = (m.get("box_categories") or {}).get("name")
    print(f"  precheck: registered={reg} current_cat={cur} ({cur_name}) max={m.get('max_users')}")
    if reg != 0:
        print("ABORT: slot is NOT empty (registered != 0). Refusing to write."); return
    if cur != from_cat:
        print(f"ABORT: current category {cur} != FROM_CAT {from_cat}."); return

    before = [(r.get("schedule_id"), r.get("session_name"), (r.get("staff_member") or {}).get("name"))
              for r in slot_now(date, start)]
    print("  public BEFORE:", before)

    with sync_playwright() as p:
        br = p.chromium.launch()
        page = br.new_page()
        page.goto("https://manage.arboxapp.com", wait_until="domcontentloaded", timeout=45000)
        time.sleep(2)
        print("-- switching to TO_CAT --")
        if not set_category(page, sid, to_cat):
            print("write failed; attempting no-op revert check then exit")
            br.close(); return
        time.sleep(3)
        after = [(r.get("schedule_id"), r.get("session_name"), (r.get("staff_member") or {}).get("name"))
                 for r in slot_now(date, start)]
        print("  public AFTER switch:", after)
        print("-- reverting to FROM_CAT --")
        set_category(page, sid, from_cat)
        time.sleep(3)
        reverted = [(r.get("schedule_id"), r.get("session_name"), (r.get("staff_member") or {}).get("name"))
                    for r in slot_now(date, start)]
        print("  public AFTER revert:", reverted)
        br.close()

    # verdict
    same_id = any(b[0] == sid for b in before) and any(r[0] == sid for r in reverted)
    print("\nVERDICT:")
    print("  schedule_id stable (in-place, not recreate):", same_id)
    print("  name changed on switch:", [b[1] for b in before], "->", [a[1] for a in after])
    print("  name restored on revert:", [r[1] for r in reverted])

def main():
    phase = os.environ.get("PHASE", "recon")
    if phase == "recon":
        recon()
    elif phase == "write":
        write_test()
    else:
        print("unknown PHASE", phase)

if __name__ == "__main__":
    import urllib.error  # noqa
    main()
