#!/usr/bin/env python3
"""Live scorecard: ESPNcricinfo live-scores RSS -> ek match = ek Telegram message, har run pe usi message ko edit.
Sirf IPL + India (men/women/U19/A) matches. Alag workflow (live.yml) se chalta hai, har ~5 min."""
import os, re, json, time, html
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import requests

IST = timezone(timedelta(hours=5, minutes=30))
E = os.environ.get
TOKEN, OWNER = E("TELEGRAM_BOT_TOKEN", ""), E("OWNER_ID", "")
DRY = E("DRY_RUN", "false").lower() == "true"
FEED = "https://www.espncricinfo.com/rss/livescores.xml"
H = {"User-Agent": "Mozilla/5.0 (compatible; TGAutoPoster/2.0)"}
STATE = "state/live.json"
TEAM_RE = re.compile(r"\b(India|IPL|Chennai Super Kings|Mumbai Indians|Royal Challengers|Kolkata Knight Riders|Sunrisers|Delhi Capitals|"
                     r"Punjab Kings|Rajasthan Royals|Gujarat Titans|Lucknow Super Giants|CSK|RCB|KKR|SRH|PBKS|LSG)\b", re.I)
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


def render(m, tags, final=False):
    now = datetime.now(IST).strftime("%I:%M %p").lstrip("0")
    head = "🏁 <b>FINAL SCORE</b>" if final else "🔴 <b>LIVE SCORE</b>"
    lines = [head, ""]
    for s in sides(m["title"]):
        bat = "*" in s
        s = html.escape(re.sub(r"\s+", " ", s.replace("*", " ")).strip())
        lines.append(f"<b>{'🏏 ' if bat and not final else '▪️ '}{s}</b>")
    d = m["desc"]
    if d and d.lower() != m["title"].lower() and len(d) < 220:
        extra = d.replace(m["title"], "").strip(" -–|:") or ""
        if extra and extra.lower() != m["title"].lower():
            lines += ["", f"<b>📌 {html.escape(extra)}</b>"]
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
    matches = [m for m in fetch() if m["title"] and TEAM_RE.search(m["title"])]
    print(f"{len(matches)} IPL/India matches feed mein")
    keys = set()
    for ch in chans:
        chat, tags = ch["chat_id"], ch.get("hashtags", [])[:2] + ["#LiveScore"]
        rx = (ch.get("live") or {}).get("match_regex")
        for m in matches:
            if rx and not re.search(rx, m["title"], re.I):
                continue
            key = f"{ch['id']}|{m['link'] or m['title'][:40]}"
            keys.add(key)
            rec = st["m"].get(key)
            final = bool(END_RE.search(m["title"] + " " + m["desc"]))
            if rec and rec.get("done"):
                continue
            if not rec and final:  # jo match humne live dekha hi nahi, uska result yahan post nahi (news pipeline karti hai)
                st["m"][key] = {"id": 0, "t": time.time(), "done": True}
                changed = True
                continue
            text = render(m, tags, final)
            if DRY:
                tg("sendMessage", chat_id=OWNER, text="🧪 DRY LIVE\n\n" + text, parse_mode="HTML", link_preview_options={"is_disabled": True})
                continue
            if not rec:
                mid = send_new(chat, text)
                rec = st["m"][key] = {"id": mid, "t": time.time(), "done": False}
                changed = True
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
                try:
                    send_new(chat, text)  # naya message = subscribers ko notification
                except Exception as e:
                    print("final msg fail:", e)
    # purane / gayab hue matches saaf
    for k, rec in list(st["m"].items()):
        age = time.time() - rec.get("t", 0)
        if (k not in keys and not rec.get("done") and age > 20 * 3600) or age > 4 * 86400:
            if age > 4 * 86400:
                del st["m"][k]
            else:
                rec["done"] = True
            changed = True
    if changed and not DRY:
        save(st)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("live fail:", type(e).__name__, str(e)[:300])
        raise SystemExit(0)  # failure se workflow red nahi, agla run try karega
