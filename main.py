#!/usr/bin/env python3
"""TG-AutoPoster v2: sources -> dedupe -> filter -> LLM JSON -> verify -> Telegram (text/photo/preview). Free tier only."""
import os, re, io, json, time, html, hashlib, traceback, random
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
MODELS = [m for m in dict.fromkeys([E("MODEL_NAME", "").strip(), "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                                    "gemini-3.8-flash", "gemini-2.5-flash-lite"]) if m]
GROQ_DEAD = {"llama-3.3-70b-versatile", "llama-3.1-8b-instant", "qwen/qwen3.6-27b"}
GROQ_MODELS = [m for m in dict.fromkeys([E("GROQ_MODEL", "").strip(), "openai/gpt-oss-120b", "openai/gpt-oss-20b"]) if m and m not in GROQ_DEAD]
LLM_RUN_CAP, LLM_DAY_CAP = int(E("LLM_RUN_CAP") or 48), int(E("LLM_DAILY_CAP") or 520)
H = {"User-Agent": "Mozilla/5.0 (compatible; TGAutoPoster/2.0)"}
LIM = {"flash": 280, "standard": 600, "detailed": 1000}
ICON = {"notification": "📢", "result": "🏆", "admit_card": "🎫", "answer_key": "📝", "date_change": "🗓️", "news": "📰",
        "explainer": "💡", "launch": "📱", "update": "🔄", "release_update": "🗓️", "ott": "📺", "box_office": "💰", "casting": "🎭",
        "match": "🏏", "ipl": "🏆", "auction": "🔨", "squad": "📋", "injury": "🩹", "record": "📈"}
DEFAULT_ICON = {"news": "📢", "filmy": "🎬", "tech": "📱", "cricket": "🏏"}
FACT_ICON = [(r"display|screen", "🖥"), (r"processor|chip|soc", "⚙️"), (r"\bram\b|storage|memory", "🧠"), (r"camera", "📸"),
             (r"battery|charging", "🔋"), (r"\bos\b|software|android|\bios\b", "🧩"), (r"\bprice\b|\bcost\b|\bmrp\b", "💰"),
             (r"ott|stream|platform", "📺"), (r"release|theatre|theater", "🎞"), (r"availab|sale|launch|date", "📅"),
             (r"cast|star|actor|actress|lead", "🎭"), (r"director", "🎬"), (r"producer", "🎥"), (r"music|composer|singer|song", "🎵"),
             (r"writer|story", "✍️"), (r"choreograph", "💃"), (r"costume|designer", "👗"),
             (r"collection|box|gross|\bnet\b", "💰"), (r"budget", "💵"), (r"rating|imdb", "⭐"),
             (r"weight|thickness", "⚖️"), (r"build|\bip\d", "🛡"), (r"view|record|stat|sales|users|runs|wicket|average|strike", "📊")]
URGENT_RE = re.compile(r"admit card|city slip|answer key|result|revised|re-?schedul|postpone|corrigendum|extend|cancel", re.I)
HYPE_RE = re.compile(r"record|historic|all-time|biggest|highest|most[- ]watched|crore|million views|\bviews\b|blockbuster|viral|trending|first-ever|milestone|fastest|hat-?trick|\bcentury\b|double century|world record|sold out|billion|shatter|smash|surpass|opening day|day \d+ collection|first look|motion poster|poster|title reveal|sensation", re.I)
POSTER_RE = re.compile(r"poster|first look|look reveal|title reveal|character reveal|release date", re.I)
CANON = [("display", r"display|screen"), ("processor", r"processor|chip|\bsoc\b|cpu"), ("ram", r"\bram\b|storage|memory"),
         ("camera", r"camera|selfie"), ("battery", r"battery|charging"), ("os", r"\bos\b|software|android|\bios\b"),
         ("weight", r"weight|thickness|dimension"), ("build", r"\bip\d|build|protection|dust|water"),
         ("price", r"price|cost|mrp"), ("avail", r"availab|sale|launch|date")]
SPEC_LABEL = {"display": "Display", "processor": "Processor", "ram": "RAM/Storage", "camera": "Camera", "battery": "Battery",
              "os": "OS", "weight": "Weight", "build": "Build"}
SPEC_ORDER = ["display", "processor", "ram", "camera", "battery", "os", "weight", "build", "price", "avail"]
POSTER_STRICT = re.compile(r"\b(first look|motion poster|poster|look reveal|title reveal|character (?:poster|reveal|look))\b", re.I)
SPACE_FACTS = False  # True = specs/facts lines ke beech bhi khali line
YT_STATE = {"last": 0.0, "fails": 0}
_feed_cache = {}
OFFICIAL_ONLY = {"notification", "result", "admit_card", "answer_key", "date_change"}
MON = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)
LANG = {"hinglish": "Hinglish (Hindi written in Roman script, mixed with simple English words, like WhatsApp)",
        "hindi": "Hindi in Devanagari script", "english": "simple English"}


def pick_lang(ch, it, text):
    lg = (it["src"].get("lang") or ch.get("language") or "auto").lower()
    if lg in LANG:
        return lg
    blob = (it["title"] + " " + text[:800])
    letters = [c for c in blob if c.isalpha()]
    deva = sum(1 for c in letters if "\u0900" <= c <= "\u097f")
    return "hinglish" if letters and deva / len(letters) > 0.2 else "english"
STYLE = {
    "news": ("notification|result|admit_card|answer_key|date_change|news|explainer", """- key_points: max 4, only NEW information. Never repeat what is already in summary or important_dates; leave empty if nothing new.
- Write dates ONLY inside important_dates, not in headline/summary/key_points.
- facts: only for notification/result/answer_key, STATS only, max 4 {label,value} (e.g. Vacancies, Candidates, Cut-off, Pass %), and only numbers printed in the article; otherwise leave empty.
- HYPE: big, widely-followed developments (record numbers, major results, large vacancy counts) are worth posting.
- quote: only for a statement by a named official/minister; otherwise empty."""),
    "filmy": ("news|release_update|ott|box_office|casting|explainer", """CHANNEL STYLE (film/series/game/OTT news, Indian audience):
- Cover movies, web series, cast/casting, shooting/production updates, release dates (theatre and OTT), box office and upcoming-film discussion.
- Big moments (records, collections, most-viewed, milestones) are worth posting; write the key number in the summary. Use facts ONLY for a box_office story with several figures (Day 1, Day 2, Total...), max 4, exactly as printed.
- OFFICIAL POSTERS, first-look posters, motion posters, title reveals, character posters and release-date announcements ARE in scope (not promotional): depth=flash, headline names the film/series and what was revealed.
- facts: empty for every category except box_office.
- quote: a star/director/producer statement that is the news -> use quote (exact words).
- important_dates: only a release or OTT-premiere date that the story is about, at most 1. No event dates, past dates, or dates already given in the summary; otherwise empty.
- RUMOURS about films/series/casting/sequels are ALLOWED: set unconfirmed=true. Do NOT write the words 'rumour' or 'unconfirmed' in the post (a hashtag is added automatically); just attribute it naturally ('reportedly' / 'reports ke mutabiq') and never state it as a confirmed fact. Official announcements: unconfirmed=false.
- box_office: use exact figures from the article, keep words like 'estimate' if the article says so. Skip tiny releases nobody follows.
- Personal-life gossip (dating, breakup, divorce, family drama) and clickbait: skip=true.
- Video games: skip=true unless the item is directly about a movie/series adaptation or a movie tie-in game.
- depth: flash or standard only. Tone: lively but factual."""),
    "cricket": ("match|ipl|auction|squad|injury|record|news|explainer", """CHANNEL STYLE (IPL and Indian cricket news, Indian audience):
- Scope: IPL (all franchises, auction, retention, trades, squads, matches) and the Indian national teams (men, women, U19) incl. their players, BCCI decisions, series and results.
- IPL auction/retention/trade stories are IN scope even when they are about uncapped domestic players. skip=true for: stories about domestic tournaments themselves (Ranji Trophy, Syed Mushtaq Ali, Vijay Hazare, Duleep, state teams), international cricket that does not involve India or the IPL, fantasy/Dream11 tips, match predictions, betting, personal-life gossip, rumours and speculation.
- Records, milestones, big hauls and chases are worth posting; write the key numbers in the summary. Use facts ONLY for auction stories with several player prices, max 4.
- Never add labels like Team, Player, Result, Venue or Match; put results and performers in the summary. Keep scores exactly as written.
- quote: a player/coach/captain/BCCI statement that is the news -> use quote (exact words).
- important_dates: only an upcoming match/auction/series date the story announces; otherwise empty.
- Match reports: result and key performers only. depth: flash or standard."""),
    "tech": ("launch|news|update|explainer", """CHANNEL STYLE (consumer tech news, Indian audience):
- Scope: phones/tablets/laptops/wearables, AI tools and models, apps and software features (WhatsApp, Instagram, YouTube, Google, Android, iOS, Windows), telecom (Jio, Airtel, Vi, 5G, satellite internet, TRAI/DoT rules), cybersecurity incidents or scams that affect ordinary users, chips and gaming hardware.
- Prefer news relevant to India or globally major. skip=true for: US-only offers/carrier plans/store openings, startup funding, valuations, stock or earnings news, layoffs, B2B/enterprise IT deals.
- For everything that is not a device launch: facts = []; the summary explains in simple words what changed and why it matters to users.
- facts: for phone/tablet/laptop/wearable launches give up to 12 {label,value} in this order: Display (size, panel, refresh rate), Processor, RAM/Storage, Camera (rear + front), Battery (capacity + charging watts), OS, Weight (and thickness), Build (IP rating), Price (India), Availability. NEVER skip a spec the article states: go through this list one by one and include every item that is present. Values short (<=90 chars), copied faithfully from the article.
- Record sales, user milestones and big viral features are worth posting; write the number in the summary.
- quote: a CEO/executive/official statement that is the news -> use quote (exact words).
- Rumours/leaks/'tipped'/'expected' items: skip=true unless it is an official company announcement.
- Deal lists, discount/sale roundups, buying guides, reviews, comparisons, promotional content: skip=true.
- Company PR about CSR, events, invitations, user stories, camera/feature promotions: skip=true unless it announces a product launch, India price or India availability.
- key_points: max 3, only features NOT already listed in facts; never repeat facts.
- depth: flash for small news, standard for news, detailed for launches with specs."""),
}
SYSTEM = """You write posts for a Telegram channel about: {niche}.
Return ONLY one JSON object, no markdown, no extra text.
STRICT RULES:
- Use ONLY facts written in the article. Never add or guess dates, prices, vacancies, fees, eligibility, specs, links.
- Never copy more than 10 consecutive words from the article. Rewrite in your own words. (Only quote.text is allowed to be copied, see below.)
- quote: DEFAULT IS EMPTY. Most posts must have NO quote. Use one only when a named person's direct statement is itself the main news (a decision, announcement, controversy, strong reaction). If a named person (player, actor, official, CEO, minister) made such a statement, copy its most important part EXACTLY as printed in the article: same words, same language, ONE continuous excerpt of 4-40 words, no ellipsis, no paraphrase, no merging of two quotes. Put the speaker name in quote.speaker. Do not repeat its words in summary/key_points. Otherwise quote = {{"speaker":"","text":""}}.
- summary: if it has more than 2 sentences, split it into short paragraphs separated by a blank line (\\n\\n). key_points: each one short line.
- Numbers that matter to the story (price, collection, score, vacancies) belong INSIDE the summary sentences. facts and important_dates are OPTIONAL and usually EMPTY; never fill them just because the schema has them, and never put there a minor number the story is not about.
- quote_is_main: true ONLY if the news itself is what that person said (without the statement there is no story). Otherwise false and leave quote empty.
- Language: {lang}. Write the whole post (headline, summary, key_points, labels) in this language only; keep names, titles and technical terms as they appear in the article.
- skip=true if the item is rumour/speculation, off-topic, vague, clickbait or promotional.
- depth: "flash" = tiny update (summary <=250 chars, no key_points); "standard" = normal news (summary <=500 chars);
  "detailed" = full notification/launch (summary <=300 chars + up to 6 short key_points with only facts present in the article).
- category: one of {cats}
- confidence: 0 to 1, how sure you are that everything is supported by the article.
{style}
JSON schema: {{"skip":false,"skip_reason":"","category":"","depth":"","headline":"","summary":"","key_points":[],"important_dates":[{{"label":"","date":""}}],"facts":[{{"label":"","value":""}}],"quote":{{"speaker":"","text":""}},"quote_is_main":false,"unconfirmed":false,"confidence":0.0}}"""

seen, log, CH = {}, {}, ""
llm_calls = 0
ch_calls, CH_RUN_CAP, CH_DAY_CAP = 0, 5, 30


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


def is_pdf(url):
    return (url or "").lower().split("?")[0].split("#")[0].endswith(".pdf")


def tg_file(method, data, files):
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data, files=files, timeout=120)
        if r.status_code == 429:
            time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1, 60))
            continue
        if not r.ok:
            raise RuntimeError(f"Telegram {method} {r.status_code}: {r.text[:200]}")
        return r.json()["result"]
    raise RuntimeError("Telegram 429 baar baar")


def download_pdf(url):
    r = requests.get(url, headers=H, timeout=60)
    r.raise_for_status()
    if not r.content.startswith(b"%PDF") or len(r.content) > 45_000_000:
        raise RuntimeError("PDF nahi hai ya bahut bada")
    return r.content


def send_post(chat, text, image=None, preview=None, doc=None, doc_text=None, fname="notice.pdf"):
    """doc (PDF url) ho toh direct PDF file bhejo (caption<=1024), warna photo/text."""
    if doc:
        cap = doc_text if doc_text and len(doc_text) <= 1024 else None
        blob = None
        try:
            blob = download_pdf(doc)
        except Exception as e:
            print("pdf download fail:", e)

        def put(caption):
            d = {"chat_id": chat}
            if caption:
                d.update(caption=caption, parse_mode="HTML")
            if blob:
                return tg_file("sendDocument", d, {"document": (fname, blob, "application/pdf")})
            d2 = {"chat_id": chat, "document": doc}
            if caption:
                d2.update(caption=caption, parse_mode="HTML")
            return tg("sendDocument", **d2)

        if cap:
            try:
                return put(cap)
            except Exception as e:
                print("sendDocument fail, text fallback:", e)
        else:
            r = tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True})
            try:
                put(None)
            except Exception as e:
                print("sendDocument (no caption) fail:", e)
            return r
        image = None
    """photo (caption<=1024) -> long text with image preview -> plain text. preview = url for large link preview."""
    if image:
        try:
            if len(text) <= 1024:
                return tg("sendPhoto", chat_id=chat, photo=image, caption=text, parse_mode="HTML")
            return tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                      link_preview_options={"url": image, "show_above_text": True, "prefer_large_media": True})
        except Exception as e:
            print("image send fail, text-only fallback:", e)
    opts = {"url": preview, "show_above_text": False, "prefer_large_media": True} if preview else {"is_disabled": True}
    return tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", link_preview_options=opts)


# ---------- per-channel seen ----------
def bucket():
    return seen["by"].setdefault(CH, {"ids": [], "titles": []})


def sid(it):
    return hashlib.sha1(it["link"].encode()).hexdigest()[:16]


def mark_seen(it):
    b = bucket()
    b["ids"].append(sid(it))
    b["titles"].append(it["title"])
    b["ids"], b["titles"] = b["ids"][-3000:], b["titles"][-400:]


def dup_title(it):
    t = it["title"].lower()
    return any(SequenceMatcher(None, t, x.lower()).ratio() >= 0.85 for x in bucket()["titles"][-300:])


STOP = set("the and for with from after over into out his her their its has have will says say said new not that this are was were been who how why what when about than more most just also all one two now vs".split())


def toks(t):
    return {w for w in re.findall(r"[a-z0-9]{3,}", t.lower()) if w not in STOP}


def story_dup(k, run):
    if len(k) < 3:
        return False
    refs = list(run) + [set(x["k"]) for x in bucket().get("stories", []) if time.time() - x["t"] < 36 * 3600]
    nk = {w for w in k if re.search(r"\d", w)}
    for r in refs:
        inter = len(k & r)
        if inter >= 3 and inter / min(len(k), len(r)) >= 0.6:
            nr = {w for w in r if re.search(r"\d", w)}
            if nk and nr and nk != nr:
                continue
            return True
    return False


def add_story(run, *texts):
    for t in texts:
        k = toks(t)
        if not k:
            continue
        run.append(k)
        if not DRY:
            b = bucket()
            b.setdefault("stories", []).append({"t": time.time(), "k": sorted(k)})
            b["stories"] = b["stories"][-80:]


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


def yt_feed(src):
    h = src["handle"].lstrip("@")
    cache = log.setdefault("yt", {})
    if h not in cache:
        r = requests.get(f"https://www.youtube.com/@{h}", headers={**H, "Accept-Language": "en", "Cookie": "CONSENT=YES+1; SOCS=CAI"}, timeout=30)
        m = (re.search(r'"externalId":"(UC[\w-]{22})"', r.text) or re.search(r'youtube\.com/channel/(UC[\w-]{22})', r.text)
             or re.search(r'"channelId":"(UC[\w-]{22})"', r.text))
        if not m:
            raise RuntimeError(f"YouTube handle @{h} resolve nahi hua (HTTP {r.status_code})")
        cache[h] = m.group(1)
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={cache[h]}"


def feed_image(e):
    for k in ("media_content", "media_thumbnail"):
        v = e.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("url"):
            return v[0]["url"]
    for l in list(e.get("links", [])) + list(e.get("enclosures", [])):
        if str(l.get("type", "")).startswith("image") and l.get("href"):
            return l["href"]
    return ""


class _Resp:
    def __init__(self, content):
        self.content, self.status_code = content, 200
        self.text = content.decode("utf-8", "ignore")


def yt_get(url):
    """YouTube feed: throttle + backoff + per-run cache + circuit breaker (503/429 se bachne ke liye)."""
    if url in _feed_cache:
        return _feed_cache[url]
    if YT_STATE["fails"] >= 3:
        raise RuntimeError("503 YouTube rate-limit: baaki feeds agle run mein (skip)")
    for wait in (0, 5, 15):
        time.sleep(max(0.0, YT_STATE["last"] + random.uniform(1.3, 2.6) - time.time()) + wait)
        YT_STATE["last"] = time.time()
        r = requests.get(url, headers=H, timeout=30)
        if r.status_code in (429, 503):
            continue
        r.raise_for_status()
        YT_STATE["fails"] = 0
        _feed_cache[url] = r.content
        return r.content
    YT_STATE["fails"] += 1
    raise RuntimeError("503 Server Error: Service Unavailable (YouTube rate-limit)")


def fetch_source(src):
    url = yt_feed(src) if src["type"] == "youtube" else src["url"]
    if src["type"] == "youtube":
        r = _Resp(yt_get(url))
    else:
        r = requests.get(url, headers=H, timeout=30)
        r.raise_for_status()
    out = []
    if src["type"] in ("rss", "youtube"):
        for e in feedparser.parse(r.content).entries[:40]:
            pub = datetime(*e.published_parsed[:6], tzinfo=timezone.utc) if e.get("published_parsed") else None
            summ = BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True)
            now = datetime.now(timezone.utc)
            if pub and pub > now:  # kuch feeds IST time ko GMT likhte hain
                ist = pub - timedelta(hours=5, minutes=30)
                pub = ist if ist <= now else now
            out.append({"title": e.get("title", "").strip(), "link": e.get("link", "").strip(), "summary": summ, "pub": pub,
                        "image": feed_image(e), "author": e.get("author", "")})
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
            if not link:
                link = src.get("page_url", src["url"]).split("#")[0] + "#" + str(row.get("id") or hashlib.sha1(t.encode()).hexdigest()[:10])
            elif not link.startswith("http"):
                link = src.get("link_prefix", "") + re.sub(r"/+", "/", link).lstrip("/")
            pub = None
            for k in (dk, "startDate", "createdAt"):
                try:
                    pub = datetime.fromisoformat(str(row.get(k)).replace("Z", "+00:00"))
                    pub = pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
                    break
                except Exception:
                    pub = None
            out.append({"title": t, "link": requests.utils.requote_uri(link), "summary": "", "pub": pub, "image": "", "author": ""})
        if not out:
            raise RuntimeError(f"0 items mile | HTTP {r.status_code}, JSON top: {str(j)[:300]}")
    else:
        soup, got = BeautifulSoup(r.text, "html.parser"), set()
        all_a = soup.find_all("a")
        for a in soup.select(src.get("item_selector", "a")):
            href, t = a.get("href"), a.get_text(" ", strip=True)
            if not href or len(t) < 15:
                continue
            link = urljoin(src["url"], href)
            if link in got:
                continue
            got.add(link)
            out.append({"title": t, "link": requests.utils.requote_uri(link), "summary": "", "pub": None, "image": "", "author": ""})
            if len(out) >= 40:
                break
        if not out:
            smp = " ; ".join(f"{a.get_text(' ', strip=True)[:40]} -> {(a.get('href') or '')[:50]}" for a in all_a
                             if len(a.get_text(' ', strip=True)) >= 15)[:700]
            raise RuntimeError(f"0 items mile (selector check karo) | HTTP {r.status_code}, page {len(r.text)} chars, <a> tags {len(all_a)}, "
                               f".pdf links {sum('.pdf' in (a.get('href') or '').lower() for a in all_a)} | anchors: {smp}")
    out = [o for o in out if o["title"] and o["link"]]
    if not out:
        raise RuntimeError("0 items mile (feed check karo)")
    for o in out:
        o["src"] = src
    return out


def collect(ch):
    items, diag = [], {}
    srcs = list(ch["sources"])
    random.shuffle(srcs)  # rate-limit lage toh hamesha wahi sources na chhutein
    for src in srcs:
        name = src.get("name", src.get("url", "?"))
        key = src.get("url") or src.get("handle")
        err = None
        for attempt in range(2):
            try:
                its = fetch_source(src)
                log["src_fail"][key] = 0
                log.setdefault("src_soft", {})[key] = 0
                items += its
                diag[name] = its
                err = None
                break
            except Exception as e:
                err = e
                if "503" in str(e) or "429" in str(e) or "rate-limit" in str(e):
                    break  # yt_get already retry kar chuka
                time.sleep(2)
        if err:
            diag[name] = f"❌ {str(err)[:250]}"
            if "503" in str(err) or "429" in str(err) or "rate-limit" in str(err):
                n = log.setdefault("src_soft", {})[key] = log.setdefault("src_soft", {}).get(key, 0) + 1
                if n == 24 and not DRY:  # ~12 ghante lagataar
                    notify(f"⚠️ {ch['id']} source 12 ghante se rate-limit/503: {name}")
            else:
                n = log["src_fail"][key] = log["src_fail"].get(key, 0) + 1
                if n == 3 and not DRY:
                    notify(f"⚠️ {ch['id']} source 3 baar fail: {name}: {str(err)[:200]}")
    return items, diag


def has_kw(text, kws):
    return any((k.lower() in text.lower()) if not k.isascii() else re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", text, re.I) for k in kws)


def keep(it, ch, now):
    src, blob = it["src"], it["title"] + " " + it["summary"]
    inc = src.get("include_keywords") or ([] if src.get("trust") == "official" else ch.get("include_keywords", []))
    if inc and not has_kw(blob, inc):
        return False
    if has_kw(blob, ch.get("exclude_keywords", []) + src.get("exclude_keywords", [])):
        return False
    must = src.get("must_keywords")
    if must and not has_kw(blob, must):
        return False
    if src.get("kind") in ("trailer", "song") and (old_song(it, now) or VIDEO_BLOCK.search(it["title"])):
        return False
    if it["pub"] and now - it["pub"] > timedelta(hours=24 * 14 if DRY else src.get("max_age_hours") or ch["schedule"].get("max_age_hours", 48)):
        return False
    return True


def ok_img(u):
    return bool(u) and u.startswith("http") and not re.search(r"logo|favicon|placeholder|default|sprite|\.svg|\.gif", u, re.I)


# ---------- article text ----------
def article_text(it, limit=6000):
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
            if not it.get("image") or POSTER_RE.search(it["title"]):
                soup = BeautifulSoup(r.text, "html.parser")
                m = soup.find("meta", attrs={"property": "og:image"}) or soup.find("meta", attrs={"name": "twitter:image"})
                if m and m.get("content"):
                    it["image"] = urljoin(url, m["content"])
    except Exception as e:
        print("text fail:", url, e)
    if re.search(r"access denied|forbidden|enable javascript|captcha|are you a (robot|human)|request blocked", text[:500], re.I):
        text = ""
    if len(text) < 300:
        text = (text + "\n" + it["summary"]).strip()
    return re.sub(r"\n{3,}", "\n\n", text)[:limit]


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
    global llm_calls, ch_calls
    d = log["llm"]
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if d.get("day") != today:
        d.update(day=today, count=0, warned=False)
    if d["count"] >= LLM_DAY_CAP:
        if not d.get("warned"):
            d["warned"] = True
            notify(f"⚠️ LLM daily cap ({LLM_DAY_CAP}) puri. Kal tak naye LLM posts band.")
        return None, "LLM cap"
    if llm_calls >= LLM_RUN_CAP:
        return None, "LLM cap"
    by = d.setdefault("by", {}).setdefault(CH, {"day": today, "count": 0})
    if by.get("day") != today:
        by.update(day=today, count=0)
    if not DRY and (ch_calls >= CH_RUN_CAP or by["count"] >= CH_DAY_CAP):
        return None, "LLM cap"
    llm_calls += 1
    ch_calls += 1
    by["count"] += 1
    d["count"] += 1
    time.sleep(4)
    errs = []
    for rnd in range(2):
        if rnd:
            if not any(x in e for e in errs for x in (":503", ":429", "Timeout", ":500")):
                break
            time.sleep(20)  # overload ho toh ek baar aur
        if GEMINI_KEY:
            for m in MODELS:
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                        json={"systemInstruction": {"parts": [{"text": system}]},
                              "contents": [{"role": "user", "parts": [{"text": user}]}],
                              "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}},
                        timeout=60)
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
            for m in GROQ_MODELS:
                try:
                    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                                      headers={"Authorization": f"Bearer {GROQ_KEY}"},
                                      json={"model": m, "temperature": 0.2, "response_format": {"type": "json_object"},
                                            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                                      timeout=60)
                    if r.status_code == 200:
                        j = parse_json(r.json()["choices"][0]["message"]["content"])
                        if j:
                            return j, m
                    errs.append(f"{m}:{r.status_code}")
                except Exception as e:
                    errs.append(f"{m}:{type(e).__name__}")
    return None, ", ".join(dict.fromkeys(errs)) or "koi LLM key set nahi"


# ---------- verification ----------
def num_set(t):
    return {int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", t) if x.replace(",", "").isdigit()}


def bad_nums(s, tnorm):
    out = []
    for t in (x.replace(",", "") for x in re.findall(r"\d[\d,]*(?:\.\d+)?", s)):
        if ("." in t or int(t) >= 100) and t not in tnorm:
            out.append(t)
    return out


def date_ok(val, text_l, tnums):
    nums = [int(x) for x in re.findall(r"\d+", val)]
    mon = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    if not nums:
        return False
    for n in nums:
        if n not in tnums and not (1 <= n <= 12 and re.search(r"\b" + mon[n - 1], text_l)):
            return False
    for w in re.findall(r"[a-z]{3,}", val.lower()):
        if w[:3] in mon and not re.search(r"\b" + w[:3], text_l):
            return False
    return True


def fact_ok(v, tl, tn, tnorm):
    if (MON.search(v) or re.search(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", v)) and not date_ok(v, tl, tn):
        return False
    return not bad_nums(v, tnorm)


def copied(out, src, n=15):
    sw, ow = re.findall(r"\w+", src.lower()), re.findall(r"\w+", out.lower())
    if len(ow) < n:
        return False
    grams = {" ".join(sw[i:i + n]) for i in range(len(sw) - n + 1)}
    return any(" ".join(ow[i:i + n]) in grams for i in range(len(ow) - n + 1))


def canon(label):
    for k, rx in CANON:
        if re.search(rx, label, re.I):
            return k
    return None


def spec_scan(text):
    """Regex se article ke specs nikalo (LLM chhod de toh bhi). Sirf article ke words."""
    t = re.sub(r"\s+", " ", text)
    out = {}
    m = re.search(r"(\d\.\d{1,2})\s?-?\s?(?:inch|\")", t, re.I)
    if m:
        ctx = t[max(0, m.start() - 60): m.end() + 140]
        pn = re.search(r"\b(Super AMOLED|Dynamic AMOLED(?: 2X)?|AMOLED|P-OLED|LTPO[\w ]{0,12}OLED|OLED|IPS LCD|LCD|Super Retina XDR|Liquid Retina|Retina)\b", ctx, re.I)
        hz = re.search(r"(\d{2,3})\s?Hz", ctx)
        out["display"] = f"{m.group(1)}-inch" + (f" {pn.group(1)}" if pn else "") + (f", {hz.group(1)}Hz" if hz else "")
    pm = (re.search(r"\b(Snapdragon (?:\d[\w+]*(?: Gen ?\d)?(?: Elite)?|8s? Gen ?\d|7s? Gen ?\d|6 Gen ?\d|4 Gen ?\d|8 Elite)(?: \w+)?)", t)
          or re.search(r"\b(Dimensity \d{3,5}\w*(?: \w+)?)", t) or re.search(r"\b(Exynos \d{3,4}\w*)", t)
          or re.search(r"\b((?:Google )?Tensor G\d)", t) or re.search(r"\b(Apple (?:A\d{2}|M\d)(?: Pro| Max| Ultra| Bionic)?)", t)
          or re.search(r"\b(A\d{2}(?: Pro| Bionic))", t) or re.search(r"\b(Kirin \d+\w*)", t)
          or re.search(r"\b(Helio G\d+\w*)", t) or re.search(r"\b(Unisoc \w+)", t))
    if pm:
        out["processor"] = pm.group(1).strip()
    rams = sorted(set(re.findall(r"(\d{1,2})\s?GB\s?(?:of\s)?(?:LPDDR\w*\s)?RAM", t, re.I)), key=int)
    sto = sorted({a or b + "TB" for a, b in re.findall(r"\b(?:(64|128|256|512)\s?GB|\b([12])\s?TB)\b", t)} , key=lambda x: (x.endswith("TB"), int(re.sub(r"\D", "", x))))
    sto = [x if x.endswith("TB") else x + "GB" for x in sto]
    if rams or sto:
        out["ram"] = ("/".join(r + "GB" for r in rams[:3]) + " RAM" if rams else "") + (", " if rams and sto else "") + ("/".join(sto[:4]) + " storage" if sto else "")
    rear = selfie = ""
    for sn in re.split(r"(?<=[.!?])\s", t):
        mps = re.findall(r"\d{1,3}\s?MP", sn)
        if not mps:
            continue
        if re.search(r"selfie|front", sn, re.I):
            selfie = selfie or mps[0].replace(" ", "")
        elif re.search(r"camera|rear|main|primary|sensor|lens", sn, re.I) and not rear:
            rear = " + ".join(dict.fromkeys(x.replace(" ", "") for x in mps[:3]))
    if rear or selfie:
        out["camera"] = rear + (", " if rear and selfie else "") + (f"Front {selfie}" if selfie else "")
    bm = re.search(r"(\d[\d,]{3,5})\s?mAh", t, re.I)
    if bm:
        w = re.search(r"(\d{2,3})\s?W\b(?=[^.]{0,40}charg)", t, re.I) or re.search(r"charg\w*[^.]{0,40}?(\d{2,3})\s?W\b", t, re.I)
        out["battery"] = f"{bm.group(1)} mAh" + (f", {w.group(1)}W charging" if w else "")
    wm = re.search(r"weigh\w*[^.\d]{0,40}(\d{2,4}(?:\.\d)?)\s?(g|grams|kg)\b", t, re.I)
    tm = re.search(r"(\d\.\d{1,2})\s?mm[^.]{0,20}(?:thick|thin|slim)", t, re.I) or re.search(r"(?:thick|thin|slim)\w*[^.\d]{0,30}(\d\.\d{1,2})\s?mm", t, re.I)
    if wm or tm:
        out["weight"] = (f"{wm.group(1)}{'kg' if wm.group(2).lower() == 'kg' else 'g'}" if wm else "") + (", " if wm and tm else "") + (f"{tm.group(1)}mm thick" if tm else "")
    om = re.search(r"\b(Android \d{1,2}|iOS \d{2}|One UI \d(?:\.\d)?|HyperOS \d|OxygenOS \d+|ColorOS \d+|Funtouch OS \d+|HarmonyOS ?[\w.]*|watchOS \d+|Wear OS \d)", t)
    if om:
        out["os"] = om.group(1)
    ip = re.search(r"\b(IP\s?\d{2}(?:/IP\s?\d{2})?)", t)
    if ip:
        out["build"] = ip.group(1).replace(" ", "")
    return out


def spec_fill(text, facts):
    sc = spec_scan(text)
    if sum(1 for k in ("display", "processor", "ram", "camera", "battery") if k in sc) < 3:
        return facts
    have = {canon(l) for l, _ in facts}
    for k in SPEC_ORDER:
        if k in sc and k not in have and sc[k].strip():
            facts.append((SPEC_LABEL[k], sc[k].strip()[:90]))
    return sorted(facts, key=lambda f: SPEC_ORDER.index(canon(f[0])) if canon(f[0]) in SPEC_ORDER else 99)


def _flat(s):
    s = s.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    return " " + re.sub(r"\W+", " ", s).strip() + " "


def check_quote(j, text):
    """LLM ka quote article mein hubahu hona chahiye (punctuation ignore). Warna quote hata do."""
    q = j.get("quote")
    if not isinstance(q, dict):
        return None
    qt, sp = str(q.get("text") or "").strip().strip('"“”‘’\' '), str(q.get("speaker") or "").strip()
    n = len(qt.split())
    if not qt or not sp or n < 4 or n > 45 or "…" in qt or "..." in qt:
        return None
    if _flat(qt) not in _flat(text):
        return None
    if not any(w in _flat(text) for w in _flat(sp).split() if len(w) > 2):
        return None
    return qt, sp[:60]


SPEECH_RE = re.compile(r"\b(says?|said|slams?|reveals?|opens up|reacts?|responds?|breaks silence|confirms?|claims?|hits back|believes|feels|warns?|admits?|recalls?|praises?|defends?|explains?|calls?|statement|interview)\b|[‘“\"]|कहा|बोले|बोलीं|बताया|बयान", re.I)
VIDEO_BLOCK = re.compile(r"\b(scenes?|clips?|full (?:video|song|movie)|jukebox|best of|years of|anniversary|throwback|recreat\w*|iconic|memorable|remember\w*|birthday|mashup|compilation|comedy)\b", re.I)
DATE_IN_TEXT = re.compile(r"\b(\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*|(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2})\b", re.I)


def gate_facts(style, cat, facts, blob):
    """Facts block sirf wahan jahan numbers hi khabar hain."""
    if style == "tech":
        core = {canon(l) for l, _ in facts} & {"display", "processor", "ram", "camera", "battery"}
        return facts if cat == "launch" and len(core) >= 3 else []
    allow = {"filmy": {"box_office"}, "cricket": {"auction"}, "news": {"notification", "result", "answer_key"}}
    if cat not in allow.get(style, set()):
        return []
    have = num_set(blob)
    return [(l, v) for l, v in facts if not (num_set(v) and num_set(v) <= have) and v.lower() not in blob.lower()][:4]


def gate_dates(style, cat, dates, summ):
    if style == "news":
        return dates
    if cat not in {"filmy": {"release_update", "ott"}, "tech": {"launch"}, "cricket": {"match", "auction"}}.get(style, set()):
        return []
    have = {x.lower() for x in DATE_IN_TEXT.findall(summ)}
    return [] if have else dates[:1]


def quote_allowed(j, quote, title, head):
    if not quote or j.get("quote_is_main") is not True:
        return None
    both = title + " " + head
    named = any(w.lower() in both.lower() for w in quote[1].split() if len(w) > 2)
    return quote if named and SPEECH_RE.search(both) else None


def drop_old_videos(cands):
    """YouTube uploads naye hote hain par content purana ho sakta hai: LLM se ek batch check (cache ke saath)."""
    cache = log.setdefault("vid", {})
    todo = [it for it in cands if it["src"].get("kind") in ("trailer", "song") and sid(it) not in cache]
    todo.sort(key=lambda i: -(i["pub"].timestamp() if i["pub"] else 0))
    todo = todo[:25]
    if todo:
        lines = "\n".join(f"{n}. [{it['src']['kind']}] {it['title'][:140]} || {it['summary'][:180]}" for n, it in enumerate(todo, 1))
        system = ("You filter YouTube uploads for a NEW-movies channel. Today is " + datetime.now(IST).strftime("%d %B %Y") +
                  ". Put a number in 'drop' if the video belongs to a film, series or song that released more than 6 months ago "
                  "(you recognise it, or title/description shows it), or is re-packaged old content (scene, clip, compilation, old song re-upload), "
                  "or is a song that is not from a film/series. Keep trailers, teasers, posters and songs of upcoming or just-released titles; "
                  "a title you do not recognise with no sign of age is new. Return ONLY JSON: {\"drop\":[numbers]}")
        j, info = llm(system, lines)
        if j is None or not isinstance(j.get("drop"), list):
            print("video age check fail:", info)
        else:
            drop = {int(x) for x in j["drop"] if str(x).isdigit()}
            for n, it in enumerate(todo, 1):
                cache[sid(it)] = "old" if n in drop else "new"
            for k in list(cache)[:-1500]:
                del cache[k]
    out = []
    for it in cands:
        if it["src"].get("kind") not in ("trailer", "song"):
            out.append(it)
        elif cache.get(sid(it)) == "new":
            out.append(it)
        elif cache.get(sid(it)) == "old" and not DRY:
            mark_seen(it)
    return out  # jo check nahi hua wo agle run mein


def old_song(it, now):
    """Purane gaane (title mein purana saal ya (c) saal) skip."""
    pub = it["pub"] or now
    thr = pub.year if pub.month > 2 else pub.year - 1
    yrs = [int(x) for x in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", it["title"])]
    yrs += [int(x) for x in re.findall(r"[©℗]\s*(?:&\s*[©℗]\s*)?(\d{4})", it["summary"])]
    yrs += [int(x) for x in re.findall(r"(?:copyright|\(c\)|\(p\))\s*(\d{4})", it["summary"], re.I)]
    return any(1950 <= y < thr for y in yrs)


# ---------- formatting ----------
def hashtags(ch, blob, extra=None):
    tags = list(ch.get("hashtags", []))
    for rx, tag in (ch.get("tag_rules") or {}).items():
        if re.search(rx, blob, re.I) and tag not in tags:
            tags.append(tag)
    tags = tags[:5 if extra else 6] + [t for t in (extra or []) if t not in tags]
    return html.escape(" ".join(tags)) if tags else ""


def fact_icon(label):
    for rx, ic in FACT_ICON:
        if re.search(rx, label, re.I):
            return ic
    return "🔹"


def fmt(head, summ, pts, dates, facts, cat, depth, it, ch, unc=False, lang="english", quote=None, maxlen=4096):
    esc, lim, style = html.escape, LIM[depth], ch.get("style", "news")
    if depth == "flash":
        pts = []
    while pts and len(summ) + sum(len(p) + 3 for p in pts) > lim:
        pts.pop()
    if len(summ) > lim:
        summ = summ[:lim - 1].rsplit(" ", 1)[0] + "…"
    parts = [f"{ICON.get(cat, DEFAULT_ICON.get(style, '📢'))} <b>{esc(head)}</b>"]
    paras = [p.strip() for p in re.split(r"\n+", summ) if p.strip()] or [summ]
    for p in paras:
        parts += ["", f"<b>{esc(p)}</b>"]
    if quote:
        parts += ["", f"<blockquote><b>“{esc(quote[0])}”</b>\n<b>— {esc(quote[1])}</b></blockquote>"]
    if pts:
        for p in pts:
            parts += ["", f"<b>• {esc(p)}</b>"]
    if facts:
        parts += [""] + (["<b>📋 Key specs</b>"] if style == "tech" and len(facts) >= 3 else [])
        for k, (l, v) in enumerate(facts[:12]):
            if SPACE_FACTS and k:
                parts.append("")
            parts.append(f"<b>{fact_icon(l)} {esc(l)}: {esc(v)}</b>")
    if dates:
        parts += [""] + [f"<b>📅 {esc(str(d['label']))}: {esc(str(d['date']))}</b>" for d in dates[:5]]
    if ch.get("show_source", True):
        parts += ["", f'<b>{"📄" if is_pdf(it["link"]) else "🔗"} <a href="{esc(it["link"], quote=True)}">{"PDF" if is_pdf(it["link"]) else "Source"}</a></b>']
    tags = hashtags(ch, it["title"] + " " + head, ["#Rumour"] if unc else None)
    if tags:
        parts.append(tags)
    ft = ch.get("footer")
    if isinstance(ft, dict):
        ft = ft.get(lang) or ft.get("english") or ""
    if ft and (depth == "detailed" or cat == "notification"):
        parts.append(f"<b>{esc(ft)}</b>")
    out = "\n".join(parts)
    if len(out) > maxlen:
        if pts:
            return fmt(head, summ, [], dates, facts, cat, depth, it, ch, unc, lang, quote, maxlen)
        cut = len(out) - maxlen + 20
        if len(summ) - cut >= 60:
            return fmt(head, summ[:len(summ) - cut].rsplit(" ", 1)[0] + "…", pts, dates, facts, cat, depth, it, ch, unc, lang, quote, maxlen)
    return out[:4096]


def build_trailer(it, ch):
    title = re.sub(r"\s*#\w+", "", it["title"]).strip()[:180]
    if it["src"].get("kind") == "song":
        icon, label = "🎵", "Watch song"
    else:
        icon = "🎬"
        label = ("Watch official trailer" if re.search(r"trailer", title, re.I) else
                 "Watch official teaser" if re.search(r"teaser", title, re.I) else "Watch promo")
    poster = it["src"].get("kind") != "song" and bool(POSTER_STRICT.search(title))
    parts = [f"{'🖼' if poster else icon} <b>{html.escape(title)}</b>"]
    if not poster:  # first look / poster: bas title + link
        if it.get("author"):
            parts += ["", f"<b>📺 {html.escape(it['author'])}</b>"]
        tags = hashtags(ch, title)
        if tags:
            parts.append(tags)
    parts += ["", f'<b>▶️ <a href="{html.escape(it["link"], quote=True)}">{label}</a></b>']  # link sabse niche
    return "ok", "\n".join(parts), {"preview": it["link"]}


def build_post(it, ch):
    if it["src"].get("kind") in ("trailer", "song"):
        return build_trailer(it, ch)
    text = article_text(it, 9000 if ch.get("style") == "tech" else 6000)
    titleonly = len(text) < (80 if it["src"].get("trust") == "official" else 200)
    if titleonly:
        if it["src"].get("trust") != "official" or len(it["title"]) < 40:
            return "skip", "article text bahut kam", {}
        text = it["title"]
    style = ch.get("style", "news")
    cats, srule = STYLE.get(style, STYLE["news"])
    pub = it["pub"].astimezone(IST).strftime("%d-%m-%Y") if it["pub"] else "unknown"
    user = f"Source: {it['src'].get('name', '')}\nPublished: {pub}\nTitle: {it['title']}\n\nArticle:\n{text}"
    if titleonly:
        user += "\n\nNOTE: PDF text unavailable, only the title is known. Use depth=flash, no important_dates, no facts, no extra facts."
    lang = pick_lang(ch, it, text)
    system = SYSTEM.format(niche=ch["niche"], lang=LANG[lang], cats=cats, style=srule)
    j, info = llm(system, user)
    if j is None:
        return "llmfail", info, {}
    try:
        conf = float(j.get("confidence") or 0)
    except Exception:
        conf = 0
    if j.get("skip") or conf < 0.6:
        return "skip", j.get("skip_reason") or f"confidence {conf}", {}
    cat, depth = j.get("category", "news"), j.get("depth", "standard")
    depth = depth if depth in LIM else "standard"
    if ch.get("strict_official", True) and it["src"].get("trust") != "official":
        if cat in OFFICIAL_ONLY and cat not in ch.get("media_ok_cats", []):
            return "skip", "media source: official notice ka wait", {}
        j["facts"] = []
        if cat not in ch.get("media_ok_cats", []):
            j["important_dates"] = []
        depth = "standard" if depth == "detailed" else depth
    if titleonly:
        j["important_dates"], j["facts"], depth = [], [], "flash"
    tl, tn = text.lower(), num_set(text + " " + it["title"])
    tnorm = (text + " " + it["title"]).replace(",", "")
    raw = [d for d in (j.get("important_dates") or []) if isinstance(d, dict) and d.get("label") and d.get("date")]
    dates = [d for d in raw if date_ok(str(d["date"]), tl, tn)]
    if len(raw) - len(dates) >= 2:
        return "skip", "dates article se match nahi hui", {}
    facts = []
    for f in (j.get("facts") or []):
        if isinstance(f, dict) and f.get("label") and f.get("value"):
            lab, val = str(f["label"]).strip()[:30], str(f["value"]).strip()[:90]
            if fact_ok(val, tl, tn, tnorm):
                facts.append((lab, val))
    if style == "tech" and not titleonly and cat == "launch":
        facts = [f for f in spec_fill(text, facts) if fact_ok(f[1], tl, tn, tnorm)]
    head, summ = str(j.get("headline", "")).strip(), str(j.get("summary", "")).strip()
    pts = [str(p).strip() for p in (j.get("key_points") or []) if str(p).strip()]
    if not head or not summ or bad_nums(head, tnorm) or bad_nums(summ, tnorm):
        return "skip", "number mismatch / empty", {}
    pts = [p for p in pts if not bad_nums(p, tnorm)]
    blob = " ".join([head, summ] + pts)
    if has_kw(blob, ch.get("exclude_keywords", [])):
        return "skip", "exclude keyword output mein", {}
    if copied(blob, text):
        return "skip", "article se copy", {}
    if any(not date_ok(d, tl, tn) for d in DATE_IN_TEXT.findall(blob)):
        return "skip", "summary ki date article mein nahi", {}
    facts = gate_facts(style, cat, facts, blob)
    dates = gate_dates(style, cat, dates, summ)
    quote = quote_allowed(j, check_quote(j, text), it["title"], head) if not titleonly and depth != "flash" else None
    img = it.get("image") if ch.get("image_mode") == "og" and ok_img(it.get("image", "")) else None
    unc = bool(j.get("unconfirmed")) and ch.get("style") == "filmy"
    if ch.get("style") == "filmy" and img and POSTER_STRICT.search(it["title"]):
        return "ok", f"🖼 <b>{html.escape(head)}</b>", {"image": img, "head": head}  # poster: caption mein bas title
    doc = it["link"] if ch.get("send_pdf") and is_pdf(it["link"]) else None
    extra = {"image": img, "head": head}
    if doc:
        extra.update(doc=doc, doc_text=fmt(head, summ, pts, dates, facts, cat, depth, it, ch, unc, lang, quote, 1024),
                     fname=(re.sub(r"[^\w\-]+", "_", head)[:60].strip("_") or "notice") + ".pdf")
    return "ok", fmt(head, summ, pts, dates, facts, cat, depth, it, ch, unc, lang, quote), extra


# ---------- channel runner ----------
def run_channel(ch):
    global CH, ch_calls, CH_RUN_CAP, CH_DAY_CAP
    CH = cid = ch["id"]
    ch_calls, CH_RUN_CAP, CH_DAY_CAP = 0, int(ch.get("llm_run_cap", 5)), int(ch.get("llm_day_cap", 30))
    now = datetime.now(timezone.utc)
    nist = now.astimezone(IST)
    sch = ch["schedule"]
    cl = log["channels"].setdefault(cid, {})
    if cl.get("day") != nist.strftime("%Y-%m-%d"):
        cl.update(day=nist.strftime("%Y-%m-%d"), count=0, urgent=0, kinds={})
    if not DRY and "APNA" in str(ch["chat_id"]):
        print(f"{cid}: chat_id abhi placeholder hai, skip (channels.json mein @username daalo)")
        return "placeholder chat_id"
    items, diag = collect(ch)
    if not items:
        if DRY:
            notify("📡 " + "\n".join(f"{k}: {v if isinstance(v, str) else len(v)}" for k, v in diag.items()))
        return "0 items (saare sources fail) " + "; ".join(f"{k}: {v[:60]}" for k, v in diag.items() if isinstance(v, str))
    if not DRY and not seen["seeded"].get(cid):
        for it in items:
            mark_seen(it)
        seen["seeded"][cid] = True
        notify(f"🌱 {cid}: seed ho gaya ({len(items)} purane items ignore). Ab se sirf naye items post honge.")
        return "seed hua"
    lo, hi = sch["active_hours_ist"]
    if not DRY and not (lo <= nist.hour < hi):
        print(cid, "active hours ke bahar")
        return "active hours ke bahar"
    ids = set(bucket()["ids"])
    kcaps, kdone = ch.get("kind_day_cap") or {}, cl.setdefault("kinds", {})

    def capped(it):
        k = it["src"].get("kind")
        return bool(not DRY and k in kcaps and kdone.get(k, 0) >= kcaps[k])

    cands = [it for it in items if sid(it) not in ids and not dup_title(it) and keep(it, ch, now) and not capped(it)]
    def prio(i):
        t, k = i["title"], i["src"].get("kind")
        return (2 if (k == "trailer" or POSTER_RE.search(t)) else 1 if k == "song" else 0) + (2 if HYPE_RE.search(t) else 0)

    cands = drop_old_videos(cands)
    if ch.get("strict_official", True):
        cands.sort(key=lambda i: (i["src"].get("tier", 3), -prio(i), -(i["pub"] or now).timestamp()))
    else:  # taazi khabar pehle (2 ghante ke slab), slab ke andar trailer/hype upar
        def fresh(i):
            p = i["pub"] or now - timedelta(hours=3)
            return (int(max(0, (now - p).total_seconds()) // 7200), -prio(i), -p.timestamp())
        cands.sort(key=fresh)
    fails, ages = 0, []
    posted, limit, run_titles, run_stories, blocked, skips = 0, (4 if DRY else int(ch.get("max_per_run", 5))), [], [], "", 0
    last0 = cl.get("last", 0)
    t_start, next_ok = time.time(), 0.0
    budget = int(ch.get("run_budget_min", 9)) * 60
    g_lo, g_hi = ch.get("post_gap_sec", [60, 300])
    if DRY:
        lines = [f"🔎 {cid}: {len(items)} items, filter ke baad {len(cands)} candidates"]
        for k, v in diag.items():
            if isinstance(v, str):
                lines.append(f"\n{k}: {v}")
            else:
                kept = sum(1 for c in cands if c["src"].get("name") == k)
                lines.append(f"\n{k}: {len(v)} items → {kept} pass\nlatest: {v[0]['title'][:110]}")
                if v[0]["src"].get("_sample"):
                    lines.append(f"row: {v[0]['src']['_sample']}")
        notify("\n".join(lines))
    for it in cands[:40]:
        if posted >= limit:
            break
        if any(SequenceMatcher(None, it["title"].lower(), t.lower()).ratio() >= 0.85 for t in run_titles):
            if not DRY:
                mark_seen(it)
            continue
        if capped(it):
            continue
        if not it["src"].get("kind") and story_dup(toks(it["title"]), run_stories):
            if not DRY:
                mark_seen(it)
            continue
        urgent = bool((ch.get("urgent_override") and URGENT_RE.search(it["title"])) or (ch.get("hype_override") and HYPE_RE.search(it["title"])))
        over = False
        if not DRY:
            over = not (time.time() - last0 >= sch["min_gap_minutes"] * 60 and cl["count"] < sch["posts_per_day"])
            if over and not (urgent and cl["urgent"] < int(ch.get("urgent_max", 3))):
                blocked = "gap/daily cap"
                continue
        if not DRY and posted > 0 and time.time() - t_start + max(0.0, next_ok - time.time()) > budget:
            blocked = blocked or "run time budget (baaki next run mein)"
            break
        status, res, extra = build_post(it, ch)
        if status != "llmfail":
            run_titles.append(it["title"])
        if status == "llmfail":
            if res == "LLM cap":
                break
            fails += 1
            if fails >= 2:  # lagataar 2 fail tabhi alert
                notify(f"⚠️ {cid}: LLM fail: {res}")
                break
            time.sleep(15)
            continue
        fails = 0
        if status == "skip":
            skips += 1
            if DRY:
                notify(f"⏭️ SKIP: {it['title'][:100]}\nReason: {res}")
            else:
                mark_seen(it)
            continue
        if not it["src"].get("kind"):
            if story_dup(toks(extra.get("head", "")), run_stories):
                if not DRY:
                    mark_seen(it)
                continue
            add_story(run_stories, it["title"], extra.get("head", ""))
        if DRY:
            tag = f"🧪 <i>DRY RUN · {html.escape(cid)} · {html.escape(it['src'].get('name', ''))}</i>\n\n"
            send_post(OWNER, tag + res, extra.get("image"), extra.get("preview"), extra.get("doc"), (tag + extra["doc_text"]) if extra.get("doc_text") else None, extra.get("fname", "notice.pdf"))
        else:
            if next_ok > time.time():
                time.sleep(next_ok - time.time())
            send_post(ch["chat_id"], res, extra.get("image"), extra.get("preview"), extra.get("doc"), extra.get("doc_text"), extra.get("fname", "notice.pdf"))
            next_ok = time.time() + random.uniform(g_lo, g_hi)
            cl["count"] += 1
            cl["urgent"] += 1 if over else 0
            cl["last"] = time.time()
            if it["src"].get("kind"):
                kdone[it["src"]["kind"]] = kdone.get(it["src"]["kind"], 0) + 1
            mark_seen(it)
            save("state/seen.json", seen)
            save("state/log.json", log)
        posted += 1
        if it["pub"]:
            ages.append(int((datetime.now(timezone.utc) - it["pub"]).total_seconds() // 60))
    late = f" (khabar {min(ages)}-{max(ages)} min purani)" if ages else ""
    return f"items {len(items)}, naye {len(cands)}, post {posted}{late}, llm-skip {skips}" + (f", ruka: {blocked}" if blocked else "")


def main():
    global seen, log
    cfg = load("channels.json", {"channels": []})
    seen = load("state/seen.json", {})
    seen.setdefault("by", {})
    seen.setdefault("seeded", {})
    if "ids" in seen:  # purana single-bucket state -> sscflash
        seen["by"].setdefault("sscflash", {"ids": seen.pop("ids"), "titles": seen.pop("titles", [])})
    log = load("state/log.json", {})
    for k in ("channels", "llm", "src_fail", "yt"):
        log.setdefault(k, {})
    rep_lines = []
    try:
        for ch in cfg["channels"]:
            if not ch.get("enabled"):
                continue
            try:
                rep_lines.append(f"{ch['id']}: {run_channel(ch)}")
            except Exception as e:
                traceback.print_exc()
                notify(f"❌ {ch['id']}: {type(e).__name__}: {str(e)[:300]}")
        print("\n".join(rep_lines))
        if cfg.get("run_report") and not DRY:
            notify("⏱ " + datetime.now(IST).strftime("%H:%M IST") + " run\n" + "\n".join(rep_lines))
    finally:
        if not DRY:
            save("state/seen.json", seen)
            save("state/log.json", log)


if __name__ == "__main__":
    main()
