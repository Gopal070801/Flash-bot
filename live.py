#!/usr/bin/env python3
"""Live scorecard: India (men) + IPL. ESPN public JSON (unofficial). Match shuru hone par ek message, har run pe edit."""
import os, re, json, html, time
import requests

E = os.environ.get
TOKEN, OWNER = E("TELEGRAM_BOT_TOKEN", ""), E("OWNER_ID", "")
DRY = E("DRY_RUN", "false").lower() == "true"
H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
HEADER = "https://site.web.api.espn.com/apis/personalized/v2/scoreboard/header?sport=cricket&region=in&tz=Asia/Calcutta"
SUMMARY = "https://site.web.api.espn.com/apis/site/v2/sports/cricket/{lg}/summary?event={ev}&lang=en&region=in"
STATE = "state/live.json"
IPL = {"Chennai Super Kings", "Delhi Capitals", "Gujarat Titans", "Kolkata Knight Riders", "Lucknow Super Giants",
       "Mumbai Indians", "Punjab Kings", "Rajasthan Royals", "Royal Challengers Bengaluru", "Sunrisers Hyderabad"}
BAND = re.compile(r"women|under-?19|\bu-?19\b|legends|masters|blind", re.I)


def tg(method, **p):
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=p, timeout=30)
        if r.status_code == 429:
            time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1, 60))
            continue
        if not r.ok:
            raise RuntimeError(f"Telegram {method} {r.status_code}: {r.text[:200]}")
        return r.json()["result"]
    raise RuntimeError("Telegram 429")


def get(url):
    r = requests.get(url, headers=H, timeout=30)
    r.raise_for_status()
    return r.json()


def note(text, fmt_html=False):
    print(text)
    if OWNER:
        try:
            tg("sendMessage", chat_id=OWNER, text=text[:3900], **({"parse_mode": "HTML"} if fmt_html else {}))
        except Exception as e:
            print(e)


def events():
    for sp in get(HEADER).get("sports", []):
        for lg in sp.get("leagues", []):
            for ev in lg.get("events", []):
                st = ev.get("fullStatus") or {}
                yield {"ev": str(ev.get("id")), "lg": str(lg.get("id")), "league": lg.get("name", ""),
                       "desc": ev.get("description") or ev.get("title") or "",
                       "state": (st.get("type") or {}).get("state") or str(ev.get("status") or ""),
                       "status": ev.get("summary") or st.get("summary") or "",
                       "teams": [(c.get("displayName") or c.get("name") or "", str(c.get("score") or "")) for c in ev.get("competitors", [])]}


def from_summary(j, ev, lg):
    """Header list se match hat gaya ho toh summary se hi haal nikalo."""
    head = j.get("header") or {}
    comp = (head.get("competitions") or [{}])[0]
    st = comp.get("status") or {}
    return {"ev": ev, "lg": lg, "league": (head.get("league") or {}).get("name", ""), "desc": head.get("description") or "",
            "state": (st.get("type") or {}).get("state", ""), "status": st.get("summary") or "",
            "teams": [((c.get("team") or {}).get("displayName", ""), str(c.get("score") or "")) for c in comp.get("competitors", [])]}


def wanted(m):
    names = [t[0] for t in m["teams"]]
    if BAND.search(m["league"] + " " + m["desc"] + " " + " ".join(names)):
        return False
    return "India" in names or (len(names) == 2 and all(n in IPL for n in names))


def num(x):
    try:
        return int(float(x))
    except Exception:
        return 0


def flat_stats(o, out):
    if isinstance(o, dict):
        if "name" in o and ("value" in o or "displayValue" in o):
            out.setdefault(o["name"], o.get("value", o.get("displayValue")))
        for v in o.values():
            flat_stats(v, out)
    elif isinstance(o, list):
        for v in o:
            flat_stats(v, out)
    return out


def batters(j):
    """Current not-out batters: pehle matchcards, warna rosters."""
    cards = [c for c in j.get("matchcards") or [] if str(c.get("headline", "")).lower() == "batting"]
    if cards:
        card = max(cards, key=lambda c: num(c.get("inningsNumber")))
        out = [(p.get("playerName", ""), num(p.get("runs")), num(p.get("ballsFaced")))
               for p in card.get("playerDetails") or []
               if str(p.get("dismissal", "")).strip().lower() in ("not out", "batting")]
        if out:
            return out[-2:]
    rows = []
    for team in j.get("rosters") or []:
        for p in team.get("roster") or []:
            for ls in p.get("linescores") or []:
                s = flat_stats(ls, {})
                if num(s.get("batted")) and "ballsFaced" in s:
                    a = p.get("athlete") or {}
                    rows.append((num(ls.get("period")), num(s.get("outs")), a.get("displayName") or a.get("shortName") or "",
                                 num(s.get("runs")), num(s.get("ballsFaced"))))
    if not rows:
        return []
    last = max(r[0] for r in rows)
    return [(n, rn, b) for per, outs, n, rn, b in rows if per == last and not outs][-2:]


def render(m, bats, final=False):
    e = html.escape
    lines = [f"{'🏁 <b>FINAL' if final else '🟢 <b>LIVE'} · {e(m['league'])}</b>"]
    if m["desc"]:
        lines.append(f"<b>{e(m['desc'])}</b>")
    lines.append("")
    lines += [f"🏏 <b>{e(n)}: {e(s or 'yet to bat')}</b>" for n, s in m["teams"]]
    if bats and not final and "innings break" not in m["status"].lower():
        lines += [""] + [f"<b>▫️ {e(n)} {r}* ({b})</b>" for n, r, b in bats]
    if m["status"]:
        lines += ["", f"<b>{e(m['status'])}</b>"]
    lines += ["", "#CrickyFlash #Cricket"]
    return "\n".join(lines)


def quiet(method, **p):
    try:
        return tg(method, **p)
    except Exception as ex:
        if "not modified" not in str(ex):
            print(ex)


def main():
    cfg = json.load(open("channels.json", encoding="utf-8"))
    ch = next((c for c in cfg["channels"] if (c.get("live") or {}).get("enabled")), None)
    if not ch:
        return
    chat, pin = ch["chat_id"], ch["live"].get("pin")
    try:
        state = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        state = {}
    prev = state.get("m") if isinstance(state.get("m"), dict) else {}
    # purane live.py ki entries (alag format) chhod do
    live = {k: v for k, v in prev.items() if isinstance(v, dict) and v.get("lg") and v.get("msg")}
    changed = not os.path.exists(STATE) or len(live) != len(prev)
    try:
        evs = list(events())
    except Exception as ex:
        note(f"⚠️ live score: ESPN list fail: {str(ex)[:200]}") if DRY else print(ex)
        return
    found = {m["ev"]: m for m in evs}
    picks = [m for m in evs if m["ev"] in live or (wanted(m) and m["state"] == "in" and any(re.search(r"\d", s) for _, s in m["teams"]))]
    if DRY and not picks:  # test: koi bhi live match dikha do
        started = [m for m in evs if m["state"] == "in" and any(re.search(r"\d", s) for _, s in m["teams"])]
        for m in started[:6]:  # aisa match dhundo jisme batters milte hon
            picks = [m]
            try:
                if batters(get(SUMMARY.format(lg=m["lg"], ev=m["ev"]))):
                    break
            except Exception as ex:
                print(ex)
        if not picks:
            note("live dry-run: abhi koi match aisa nahi jisme score shuru hua ho, thodi der baad chalao")
    for ev, rec in live.items():
        if ev not in found:
            picks.append({"ev": ev, "lg": rec["lg"], "gone": True})
    for m in picks:
        ev = m["ev"]
        summ, err = {}, ""
        try:
            summ = get(SUMMARY.format(lg=m["lg"], ev=ev))
        except Exception as ex:
            err = str(ex)[:200]
        if m.get("gone"):
            if not summ:
                continue
            m = from_summary(summ, ev, m["lg"])
        bats = batters(summ) if summ else []
        rec = live.get(ev)
        debug = f"batters nahi mile. error: {err or '-'} | keys: {list(summ)[:12]} | cards: {[c.get('headline') for c in summ.get('matchcards') or []]}"
        if DRY:
            note("🧪 DRY LIVE\n" + render(m, bats) + ("" if bats else "\n\n" + html.escape(debug)), True)
            continue
        if m["state"] == "post":
            if rec:
                text = render(m, bats, final=True)
                quiet("editMessageText", chat_id=chat, message_id=rec["msg"], text=text, parse_mode="HTML")
                if pin:
                    quiet("unpinChatMessage", chat_id=chat, message_id=rec["msg"])
                quiet("sendMessage", chat_id=chat, text=text, parse_mode="HTML")
                del live[ev]
                changed = True
            continue
        if not rec:
            r = tg("sendMessage", chat_id=chat, text=render(m, bats), parse_mode="HTML")
            rec = live[ev] = {"lg": m["lg"], "msg": r["message_id"]}
            changed = True
            if pin:
                quiet("pinChatMessage", chat_id=chat, message_id=r["message_id"], disable_notification=True)
        else:
            quiet("editMessageText", chat_id=chat, message_id=rec["msg"], text=render(m, bats), parse_mode="HTML")
        if not bats and not rec.get("warned"):
            rec["warned"] = True
            changed = True
            note(f"⚠️ live: {debug}")
    if changed and not DRY:
        os.makedirs("state", exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump({"m": live}, f)


if __name__ == "__main__":
    main()
