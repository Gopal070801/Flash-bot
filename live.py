#!/usr/bin/env python3
"""Live scorecard: ESPNcricinfo live-scores RSS (score line) + match page (current batters, need/trail status).
Ek match = ek Telegram message (pin hota hai), har run pe edit. Sirf India (men's international) + IPL.
Women's, U19, India A, domestic, doosri leagues: nahi."""
import os, re, json, time, html
from datetime import datetime, timezone, timedelta
import xml.etree.ElementTree as ET
import requests

IST = timezone(timedelta(hours=5, minutes=30))
E = os.environ.get
TOKEN, OWNER = E("TELEGRAM_BOT_TOKEN", ""), E("OWNER_ID", "")
DRY = E("DRY_RUN", "false").lower() == "true"
FEED = "https://www.espncricinfo.com/rss/livescores.xml"
H = {"User-Agent": "Mozilla/5.0 (compatible; TGAutoPoster/2.0)", "Accept-Language": "en"}
STATE = "state/live.json"
IPL = {"chennai super kings", "delhi capitals", "gujarat titans", "kolkata knight riders", "lucknow super giants", "mumbai indians",
       "punjab kings", "rajasthan royals", "royal challengers bengaluru", "royal challengers bangalore", "sunrisers hyderabad"}
BAD_RE = re.compile(r"\bwomen\b|\bwomens\b|\bwomen's\b|\(w\)|\bu-?\d{2}\b|\bunder[- ]?\d{2}\b|\bemerging\b|\blegends\b|\bmasters\b|\bacademy\b", re.I)
END_RE = re.compile(r"\b(won by|win by|wins by|match drawn|match tied|no result|abandoned|won the match|won via)\b", re.I)


def tg(method, **p):
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=p, timeout=30)
        if r.status_code == 429:
            time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1, 30))
            continue
        if not r.ok:
            raise RuntimeError(f"{method} {r.status_code}: {r.text[:160]}")
        return r.json()["result"]
    raise RuntimeError("429 baar baar")


def load():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except Exception:
        return {"m": {}}


def save(st):
    os.makedirs("state", exist_ok=True)
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def fetch():
    r = requests.get(FEED, headers=H, timeout=25)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for it in root.iter("item"):
        g = lambda k: (it.findtext(k) or "").strip()
        out.append({"title": clean(g("title")), "desc": clean(g("description")), "link": g("link")})
    return out


def sides(title):
    parts = re.split(r"\s+v(?:s|\.)?\s+", title, maxsplit=1)
    return parts if len(parts) == 2 else [title]


def team(side):
    side = side.replace("*", " ").strip()
    return re.split(r"\s+(?=\d)|\s*\(", side, maxsplit=1)[0].strip().lower()


def wanted(title):
    """India (men's senior) ya IPL vs IPL. Baaki sab (women, U19, A, domestic, T20 leagues) nahi."""
    if BAD_RE.search(title):
        return False
    t = [team(s) for s in sides(title)]
    if len(t) != 2:
        return False
    return "india" in t or (t[0] in IPL and t[1] in IPL)


# ---------- match page se batters + status ----------
def walk(o, key):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                yield v
            yield from walk(v, key)
    elif isinstance(o, list):
        for x in o:
            yield from walk(x, key)


def scorecard_url(link):
    m = re.match(r"(https?://www\.espncricinfo\.com/series/[^/]+/[^/]+)/", link or "")
    return m.group(1) + "/full-scorecard" if m else None


def detail(link):
    """{'status': str, 'batters': [(name, runs, balls)]} ya {} agar page parse na ho."""
    url = scorecard_url(link)
    if not url:
        return {}
    r = requests.get(url, headers=H, timeout=25)
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        return {}
    d = json.loads(m.group(1))
    status = next((clean(v) for v in walk(d, "statusText") if isinstance(v, str) and v.strip()), "")
    inns = next((l for l in walk(d, "innings") if isinstance(l, list) and l and isinstance(l[0], dict) and "inningBatsmen" in l[0]), [])
    batters = []
    for inn in reversed(inns):
        now_in = [b for b in (inn.get("inningBatsmen") or []) if b.get("isNotOut") is True and b.get("runs") is not None]
        if now_in:
            for b in now_in[:2]:
                p = b.get("player") or {}
                nm = p.get("battingName") or p.get("name") or p.get("longName") or "Batter"
                batters.append((nm, b.get("runs"), b.get("balls")))
            break
    return {"status": status, "batters": batters}


def render(m, tags, det, final=False):
    now = datetime.now(IST).strftime("%I:%M %p").lstrip("0")
    lines = ["🏁 <b>FINAL SCORE</b>" if final else "🟢 <b>LIVE SCORE</b>", ""]
    for s in sides(m["title"]):
        bat = "*" in s
        s = html.escape(re.sub(r"\s+", " ", s.replace("*", " ")).strip())
        lines.append(f"<b>{'🏏 ' if bat and not final else '▪️ '}{s}</b>")
    if det.get("batters") and not final:
        lines += ["", "<b>👥 At the crease</b>"]
        for nm, runs, balls in det["batters"]:
            lines.append(f"<b>• {html.escape(str(nm))}  {runs}*" + (f" ({balls})" if balls is not None else "") + "</b>")
    status = det.get("status") or ""
    if not status:
        d = m["desc"]
        if d and d.lower() != m["title"].lower() and len(d) < 220:
            status = d.replace(m["title"], "").strip(" -–|:")
    if status and status.lower() != m["title"].lower():
        lines += ["", f"<b>🎯 {html.escape(status)}</b>"]
    lines += ["", f"<b>⏱ Updated {now} IST</b>"]
    if m["link"]:
        lines.append(f'<b>📊 <a href="{html.escape(m["link"], quote=True)}">Full scorecard</a></b>')
    if tags:
        lines.append(html.escape(" ".join(tags)))
    return "\n".join(lines)


def send_new(chat, text):
    return tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True})["message_id"]


def main():
    cfg = json.load(open("channels.json", encoding="utf-8"))
    chans = [c for c in cfg["channels"] if c.get("enabled") and (c.get("live") or {}).get("enabled")]
    if not chans:
        print("koi channel live-enabled nahi")
        return
    st, changed = load(), False
    allm = fetch()
    matches = [m for m in allm if m["title"] and wanted(m["title"])]
    print(f"feed {len(allm)} matches, allowed {len(matches)}")
    keys = set()
    for ch in chans:
        chat, tags = ch["chat_id"], ch.get("hashtags", [])[:2] + ["#LiveScore"]
        live_cfg = ch.get("live") or {}
        for m in matches:
            key = f"{ch['id']}|{m['link'] or m['title'][:40]}"
            keys.add(key)
            rec = st["m"].get(key)
            final = bool(END_RE.search(m["title"] + " " + m["desc"]))
            if rec and rec.get("done"):
                continue
            if not rec and final:  # jo match live dekha hi nahi, uska result yahan nahi
                st["m"][key] = {"id": 0, "t": time.time(), "done": True}
                changed = True
                continue
            try:
                det = detail(m["link"])
            except Exception as e:
                print("detail fail:", type(e).__name__, str(e)[:120])
                det = {}
            text = render(m, tags, det, final)
            if DRY:
                tg("sendMessage", chat_id=OWNER, text="🧪 DRY LIVE\n\n" + text, parse_mode="HTML", link_preview_options={"is_disabled": True})
                continue
            if not rec:
                mid = send_new(chat, text)
                rec = st["m"][key] = {"id": mid, "t": time.time(), "done": False}
                changed = True
                if live_cfg.get("pin", True):
                    try:
                        tg("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
                    except Exception as e:
                        print("pin fail (bot ko Pin Messages permission do):", str(e)[:120])
            else:
                try:
                    tg("editMessageText", chat_id=chat, message_id=rec["id"], text=text, parse_mode="HTML",
                       link_preview_options={"is_disabled": True})
                except RuntimeError as e:
                    if "not modified" in str(e):
                        pass
                    elif "not found" in str(e).lower() or "can't be edited" in str(e).lower():
                        rec["id"] = send_new(chat, text)
                        changed = True
                    else:
                        print("edit fail:", e)
            if final:
                rec["done"] = True
                changed = True
                if live_cfg.get("pin", True):
                    try:
                        tg("unpinChatMessage", chat_id=chat, message_id=rec["id"])
                    except Exception as e:
                        print("unpin fail:", str(e)[:120])
                try:
                    send_new(chat, text)  # naya message = notification
                except Exception as e:
                    print("final msg fail:", e)
    for k, rec in list(st["m"].items()):
        age = time.time() - rec.get("t", 0)
        if age > 4 * 86400:
            del st["m"][k]
            changed = True
        elif k not in keys and not rec.get("done") and age > 20 * 3600:
            rec["done"] = True
            changed = True
    if changed and not DRY:
        save(st)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("live fail:", type(e).__name__, str(e)[:300])
        raise SystemExit(0)
