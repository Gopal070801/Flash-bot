#!/usr/bin/env python3
"""TG-AutoPoster P1: sources -> dedupe -> filter -> LLM JSON -> verify -> Telegram. Free tier only."""
import os, re, io, json, time, html, hashlib, traceback
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from urllib.parse import urljoin
import requests, feedparser
from bs4 import BeautifulSoup

IST = timezone(timedelta(hours=5, minutes=30))
E = os.environ.get
TOKEN, OWNER = E("TELEGRAM_BOT_TOKEN", ""), E("OWNER_ID", "")
GEMINI_KEY, GROQ_KEY = E("GEMINI_API_KEY", ""), E("GROQ_API_KEY", "")
DRY = E("DRY_RUN", "false").lower() == "true"
MODELS = [m for m in dict.fromkeys([E("MODEL_NAME", "").strip(), "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]) if m]
GROQ_MODEL = E("GROQ_MODEL") or "llama-3.3-70b-versatile"
LLM_RUN_CAP, LLM_DAY_CAP = 10, int(E("LLM_DAILY_CAP") or 60)
H = {"User-Agent": "Mozilla/5.0 (compatible; TGAutoPoster/1.0)"}
LIM = {"flash": 280, "standard": 600, "detailed": 1000}
ICON = {"notification": "📢", "result": "🏆", "admit_card": "🎫", "answer_key": "📝", "date_change": "🗓️", "news": "📰", "explainer": "💡"}
URGENT_RE = re.compile(r"admit card|city slip|answer key|result|revised|re-?schedul|postpone|corrigendum|extend|cancel", re.I)
OFFICIAL_ONLY = {"notification", "result", "admit_card", "answer_key", "date_change"}
LANG = {"hinglish": "Hinglish (Hindi in Roman script mixed with simple English, like WhatsApp)",
        "hindi": "Hindi in Devanagari script", "english": "simple English"}
SYSTEM = """You write posts for a Telegram channel about: {niche}.
Return ONLY one JSON object, no markdown, no extra text.
STRICT RULES:
- Use ONLY facts written in the article. Never add or guess dates, vacancies, fees, eligibility, links.
- Never copy more than 10 consecutive words from the article. Rewrite in your own words.
- Write every date ONLY inside important_dates (label + date exactly as in the article). Do NOT put dates in headline/summary/key_points.
- Language: {lang}.
- skip=true if the item is rumour/speculation, off-topic, vague, clickbait or promotional.
- depth: "flash" = tiny update/reminder/extension (summary <=250 chars, no key_points);
  "standard" = normal news (summary <=500 chars); "detailed" = official notification/result (summary <=300 chars + up to 6 short key_points
  covering only fields present in article: post name, vacancies, eligibility, fee, how to apply).
- category: notification|result|admit_card|answer_key|date_change|news|explainer
- confidence: 0 to 1, how sure you are that everything is supported by the article.
JSON schema: {{"skip":false,"skip_reason":"","category":"","depth":"","headline":"","summary":"","key_points":[],"important_dates":[{{"label":"","date":""}}],"confidence":0.0}}"""

seen, log = {}, {}
llm_calls = 0


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def tg(method, **params):
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params, timeout=30)
        if r.status_code == 429:
            time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1, 60))
            continue
        if not r.ok:
            raise RuntimeError(f"Telegram {method} {r.status_code}: {r.text[:200]}")
        return r.json()["result"]
    raise RuntimeError("Telegram 429 baar baar")


def notify(text, parse_html=False):
    print(text)
    if TOKEN and OWNER:
        try:
            kw = {"parse_mode": "HTML"} if parse_html else {}
            tg("sendMessage", chat_id=OWNER, text=text[:3900], link_preview_options={"is_disabled": True}, **kw)
        except Exception as e:
            print("notify fail:", e)


# ---------- sources ----------
def find_rows(j, key):
    if isinstance(j, list):
        if j and isinstance(j[0], dict) and key in j[0]:
            return j
        for x in j:
            r = find_rows(x, key)
            if r:
                return r
    elif isinstance(j, dict):
        for v in j.values():
            r = find_rows(v, key)
            if r:
                return r
    return []


def find_link(v):
    if isinstance(v, str):
        return v if re.search(r"\.pdf|uploads/", v, re.I) else ""
    for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else []):
        r = find_link(x)
        if r:
            return r
    return ""


def fetch_source(src):
    r = requests.get(src["url"], headers=H, timeout=30)
    r.raise_for_status()
    out = []
    if src["type"] == "rss":
        for e in feedparser.parse(r.content).entries[:40]:
            pub = datetime(*e.published_parsed[:6], tzinfo=timezone.utc) if e.get("published_parsed") else None
            summ = BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True)
            out.append({"title": e.get("title", "").strip(), "link": e.get("link", "").strip(), "summary": summ, "pub": pub})
    elif src["type"] == "json":
        j = r.json()
        tk, lk, dk = src.get("title_key", "headline"), src.get("link_key", "redirectUrl"), src.get("date_key", "createdAt")
        rows = find_rows(j, tk)[:40]
        if rows:
            src["_sample"] = json.dumps(rows[0], ensure_ascii=False)[:900]
        for row in rows:
            t = str(row.get(tk) or "").strip()
            if not t:
                continue
            link = row.get(lk) if isinstance(row.get(lk), str) else ""
            if not link:
                for att in (row.get("attachments") or []):
                    pth = str(att.get("path") or att.get("fileName") or "") if isinstance(att, dict) else ""
                    if pth.lower().endswith(".pdf"):
                        link = pth
                        break
            link = (link or find_link(row)).strip().replace("\\", "/")
            if not link.startswith("http"):
                link = re.sub(r"/+", "/", link)
            if not link:  # PDF path nahi mila: notice-board page + id (unique)
                link = src.get("page_url", src["url"]).split("#")[0] + "#" + str(row.get("id") or hashlib.sha1(t.encode()).hexdigest()[:10])
            elif not link.startswith("http"):
                link = src.get("link_prefix", "") + link.lstrip("/")
            pub = None
            for k in (dk, "startDate", "createdAt"):
                try:
                    pub = datetime.fromisoformat(str(row.get(k)).replace("Z", "+00:00"))
                    pub = pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
                    break
                except Exception:
                    pub = None
            out.append({"title": t, "link": requests.utils.requote_uri(link), "summary": "", "pub": pub})
        if not out:
            raise RuntimeError(f"0 items mile | HTTP {r.status_code}, JSON top: {str(j)[:300]}")
    else:
        soup, got = BeautifulSoup(r.text, "html.parser"), set()
        for a in soup.select(src.get("item_selector", "a")):
            href, t = a.get("href"), a.get_text(" ", strip=True)
            if not href or len(t) < 15:
                continue
            link = urljoin(src["url"], href)
            if link in got:
                continue
            got.add(link)
            out.append({"title": t, "link": link, "summary": "", "pub": None})
            if len(out) >= 40:
                break
    out = [o for o in out if o["title"] and o["link"]]
    if not out:
        extra = ""
        if src["type"] != "rss":
            all_a = soup.find_all("a") if hasattr(soup, "find_all") else []
            extra = f" | HTTP {r.status_code}, page {len(r.text)} chars, <a> tags {len(all_a)}, .pdf links {sum('.pdf' in (a.get('href') or '').lower() for a in all_a)}"
        raise RuntimeError("0 items mile (feed/selector check karo)" + extra)
    for o in out:
        o["src"] = src
    return out


def collect(ch):
    items, diag = [], {}
    for src in ch["sources"]:
        name = src.get("name", src["url"])
        try:
            its = fetch_source(src)
            log["src_fail"][src["url"]] = 0
            items += its
            diag[name] = its
        except Exception as e:
            n = log["src_fail"][src["url"]] = log["src_fail"].get(src["url"], 0) + 1
            diag[name] = f"❌ {str(e)[:250]}"
            if n == 3 and not DRY:
                notify(f"⚠️ {ch['id']} source 3 baar fail: {name}: {str(e)[:200]}")
    return items, diag


def has_kw(text, kws):
    return any((k.lower() in text.lower()) if not k.isascii() else re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", text, re.I) for k in kws)


def sid(it):
    return hashlib.sha1(it["link"].encode()).hexdigest()[:16]


def mark_seen(it):
    seen["ids"].append(sid(it))
    seen["titles"].append(it["title"])
    seen["ids"], seen["titles"] = seen["ids"][-3000:], seen["titles"][-400:]


def dup_title(it):
    t = it["title"].lower()
    return any(SequenceMatcher(None, t, b.lower()).ratio() >= 0.85 for b in seen["titles"][-300:])


def keep(it, ch, now):
    src, blob = it["src"], it["title"] + " " + it["summary"]
    inc = src.get("include_keywords") or ([] if src.get("trust") == "official" else ch.get("include_keywords", []))
    if inc and not has_kw(blob, inc):
        return False
    if has_kw(blob, ch.get("exclude_keywords", []) + src.get("exclude_keywords", [])):
        return False
    if it["pub"] and now - it["pub"] > timedelta(hours=24 * 14 if DRY else ch["schedule"].get("max_age_hours", 48)):
        return False
    return True


# ---------- article text ----------
def article_text(it):
    url, text = it["link"], ""
    try:
        if url.lower().split("?")[0].endswith(".pdf"):
            from pypdf import PdfReader
            r = requests.get(url, headers=H, timeout=40)
            if len(r.content) < 8_000_000:
                text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(r.content)).pages[:4])
        else:
            import trafilatura
            r = requests.get(url, headers=H, timeout=30)
            text = trafilatura.extract(r.text, include_comments=False, include_tables=True) or ""
    except Exception as e:
        print("text fail:", url, e)
    if len(text) < 300:
        text = (text + "\n" + it["summary"]).strip()
    return re.sub(r"\n{3,}", "\n\n", text)[:6000]


# ---------- LLM ----------
def parse_json(txt):
    txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
    a, b = txt.find("{"), txt.rfind("}")
    try:
        j = json.loads(txt[a:b + 1])
        return j if isinstance(j, dict) else None
    except Exception:
        return None


def llm(system, user):
    global llm_calls
    d = log["llm"]
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if d.get("day") != today:
        d.update(day=today, count=0)
    if llm_calls >= LLM_RUN_CAP or d["count"] >= LLM_DAY_CAP:
        return None, "LLM cap (run/day) puri"
    llm_calls += 1
    d["count"] += 1
    time.sleep(4)
    errs = []
    if GEMINI_KEY:
        for m in MODELS:
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                    headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                    json={"systemInstruction": {"parts": [{"text": system}]},
                          "contents": [{"role": "user", "parts": [{"text": user}]}],
                          "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}},
                    timeout=90)
                if r.status_code != 200:
                    errs.append(f"{m}:{r.status_code}")
                    continue
                j = parse_json(r.json()["candidates"][0]["content"]["parts"][0]["text"])
                if j:
                    return j, m
                errs.append(f"{m}:badjson")
            except Exception as e:
                errs.append(f"{m}:{type(e).__name__}")
    if GROQ_KEY:
        try:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                              headers={"Authorization": f"Bearer {GROQ_KEY}"},
                              json={"model": GROQ_MODEL, "temperature": 0.2, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                              timeout=90)
            if r.status_code == 200:
                j = parse_json(r.json()["choices"][0]["message"]["content"])
                if j:
                    return j, "groq"
            errs.append(f"groq:{r.status_code}")
        except Exception as e:
            errs.append(f"groq:{type(e).__name__}")
    return None, ", ".join(errs) or "koi LLM key set nahi"


# ---------- verification ----------
def num_set(t):
    return {int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", t) if x.replace(",", "").isdigit()}


def date_ok(val, text_l, tnums):
    nums = [int(x) for x in re.findall(r"\d+", val)]
    mon = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    if not nums:
        return False
    for n in nums:
        # month number (1-12) bhi chalega agar text mein us mahine ka naam likha ho
        if n not in tnums and not (1 <= n <= 12 and re.search(r"\b" + mon[n - 1], text_l)):
            return False
    for w in re.findall(r"[a-z]{3,}", val.lower()):
        if w[:3] in ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec") \
                and not re.search(r"\b" + w[:3], text_l):
            return False
    return True


def copied(out, src, n=15):
    sw, ow = re.findall(r"\w+", src.lower()), re.findall(r"\w+", out.lower())
    if len(ow) < n:
        return False
    grams = {" ".join(sw[i:i + n]) for i in range(len(sw) - n + 1)}
    return any(" ".join(ow[i:i + n]) in grams for i in range(len(ow) - n + 1))


def fmt(head, summ, pts, dates, cat, depth, it, ch):
    esc, lim = html.escape, LIM[depth]
    if depth == "flash":
        pts = []
    while pts and len(summ) + sum(len(p) + 3 for p in pts) > lim:
        pts.pop()
    if len(summ) > lim:
        summ = summ[:lim - 1].rsplit(" ", 1)[0] + "…"
    parts = [f"{ICON.get(cat, '📢')} <b>{esc(head)}</b>", "", esc(summ)]
    if pts:
        parts += [""] + ["• " + esc(p) for p in pts]
    if dates:
        parts += [""] + [f"📅 {esc(str(d['label']))}: {esc(str(d['date']))}" for d in dates[:5]]
    parts += ["", f'🔗 <a href="{esc(it["link"], quote=True)}">Source</a>']
    tags = list(ch.get("hashtags", []))
    for rx, tag in (ch.get("tag_rules") or {}).items():
        if re.search(rx, it["title"] + " " + head, re.I) and tag not in tags:
            tags.append(tag)
    if tags:
        parts.append(esc(" ".join(tags[:6])))
    if ch.get("footer") and (depth == "detailed" or cat == "notification"):
        parts.append(esc(ch["footer"]))
    return "\n".join(parts)[:4096]


def build_post(it, ch):
    text = article_text(it)
    titleonly = len(text) < 80
    if titleonly:
        if it["src"].get("trust") != "official" or len(it["title"]) < 40:
            return "skip", "article text bahut kam"
        text = it["title"]
    pub = it["pub"].astimezone(IST).strftime("%d-%m-%Y") if it["pub"] else "unknown"
    user = f"Source: {it['src'].get('name', '')}\nPublished: {pub}\nTitle: {it['title']}\n\nArticle:\n{text}"
    if titleonly:
        user += "\n\nNOTE: PDF text unavailable, only the title is known. Use depth=flash, no important_dates, no extra facts."
    j, info = llm(SYSTEM.format(niche=ch["niche"], lang=LANG.get(ch.get("language", "hinglish"), LANG["hinglish"])), user)
    if j is None:
        return "llmfail", info
    try:
        conf = float(j.get("confidence") or 0)
    except Exception:
        conf = 0
    if j.get("skip") or conf < 0.6:
        return "skip", j.get("skip_reason") or f"confidence {conf}"
    cat, depth = j.get("category", "news"), j.get("depth", "standard")
    depth = depth if depth in LIM else "standard"
    if it["src"].get("trust") != "official":
        if cat in OFFICIAL_ONLY:
            return "skip", "media source: official notice ka wait"
        j["important_dates"] = []
        depth = "standard" if depth == "detailed" else depth
    if titleonly:
        j["important_dates"], depth = [], "flash"
    tl, tn = text.lower(), num_set(text + " " + it["title"])
    raw = [d for d in (j.get("important_dates") or []) if isinstance(d, dict) and d.get("label") and d.get("date")]
    dates = [d for d in raw if date_ok(str(d["date"]), tl, tn)]
    if len(raw) - len(dates) >= 2:
        return "skip", "dates article se match nahi hui"
    head, summ = str(j.get("headline", "")).strip(), str(j.get("summary", "")).strip()
    pts = [str(p).strip() for p in (j.get("key_points") or []) if str(p).strip()]
    bad = lambda s: [n for n in num_set(s) if n >= 100 and n not in tn]
    if not head or not summ or bad(head) or bad(summ):
        return "skip", "number mismatch / empty"
    pts = [p for p in pts if not bad(p)]
    blob = " ".join([head, summ] + pts)
    if has_kw(blob, ch.get("exclude_keywords", [])):
        return "skip", "exclude keyword output mein"
    if copied(blob, text):
        return "skip", "article se copy"
    return "ok", fmt(head, summ, pts, dates, cat, depth, it, ch)


# ---------- channel runner ----------
def run_channel(ch):
    now = datetime.now(timezone.utc)
    nist = now.astimezone(IST)
    sch, cid = ch["schedule"], ch["id"]
    cl = log["channels"].setdefault(cid, {})
    if cl.get("day") != nist.strftime("%Y-%m-%d"):
        cl.update(day=nist.strftime("%Y-%m-%d"), count=0, urgent=0)
    if not DRY and "APNA" in str(ch["chat_id"]):
        notify(f"❌ {cid}: channels.json mein chat_id abhi placeholder hai")
        return
    items, diag = collect(ch)
    if not items:
        if DRY:
            notify("📡 " + "\n".join(f"{k}: {v if isinstance(v, str) else len(v)}" for k, v in diag.items()))
        return
    if not DRY and not seen["seeded"].get(cid):
        for it in items:
            mark_seen(it)
        seen["seeded"][cid] = True
        notify(f"🌱 {cid}: seed ho gaya ({len(items)} purane items ignore). Ab se sirf naye items post honge.")
        return
    lo, hi = sch["active_hours_ist"]
    if not DRY and not (lo <= nist.hour < hi):
        print(cid, "active hours ke bahar")
        return
    ids = set(seen["ids"])
    cands = [it for it in items if sid(it) not in ids and not dup_title(it) and keep(it, ch, now)]
    cands.sort(key=lambda i: (i["src"].get("tier", 3), -(i["pub"] or now).timestamp()))
    posted, limit = 0, (3 if DRY else 2)
    if DRY:
        lines = [f"🔎 {cid}: {len(items)} items, filter ke baad {len(cands)} candidates"]
        for k, v in diag.items():
            if isinstance(v, str):
                lines.append(f"\n{k}: {v}")
            else:
                kept = sum(1 for c in cands if c["src"].get("name") == k)
                lines.append(f"\n{k}: {len(v)} items → {kept} pass\nlatest: {v[0]['title'][:140]}\n{v[0]['link'][:160]}" + (f"\nrow: {v[0]['src']['_sample']}" if v[0]["src"].get("_sample") else ""))
        notify("\n".join(lines))
    for it in cands[:8]:
        if posted >= limit:
            break
        urgent = bool(ch.get("urgent_override") and URGENT_RE.search(it["title"]))
        over = False
        if not DRY:
            over = not (time.time() - cl.get("last", 0) >= sch["min_gap_minutes"] * 60 and cl["count"] < sch["posts_per_day"])
            if over and not (urgent and cl["urgent"] < 3):
                continue
        status, res = build_post(it, ch)
        if status == "llmfail":
            notify(f"⚠️ {cid}: LLM fail: {res}")
            break
        if status == "skip":
            if DRY:
                notify(f"⏭️ SKIP: {it['title'][:100]}\nReason: {res}")
            else:
                mark_seen(it)
            continue
        if DRY:
            notify(f"🧪 DRY RUN · {cid} · {it['src'].get('name', '')}\n\n{res}", parse_html=True)
        else:
            tg("sendMessage", chat_id=ch["chat_id"], text=res, parse_mode="HTML", link_preview_options={"is_disabled": True})
            cl["count"] += 1
            cl["urgent"] += 1 if over else 0
            cl["last"] = time.time()
            mark_seen(it)
        posted += 1


def main():
    global seen, log
    cfg = load("channels.json", {"channels": []})
    seen = load("state/seen.json", {})
    for k, v in (("ids", []), ("titles", []), ("seeded", {})):
        seen.setdefault(k, v)
    log = load("state/log.json", {})
    for k in ("channels", "llm", "src_fail"):
        log.setdefault(k, {})
    try:
        for ch in cfg["channels"]:
            if not ch.get("enabled"):
                continue
            try:
                run_channel(ch)
            except Exception as e:
                traceback.print_exc()
                notify(f"❌ {ch['id']}: {type(e).__name__}: {str(e)[:300]}")
    finally:
        if not DRY:
            save("state/seen.json", seen)
            save("state/log.json", log)


if __name__ == "__main__":
    main()
