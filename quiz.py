#!/usr/bin/env python3
"""SSC Daily Quiz + Current Affairs bot.
MODE=digest | quiz.  DRY_RUN=true (default) -> sirf OWNER_ID ki private chat mein preview, state nahi badalta."""
import calendar
import hashlib
import html
import json
import math
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests
import trafilatura

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "quiz.json"
STATE_FILE = ROOT / "state" / "quiz.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; SSCQuizBot/1.0)"}

MODE = os.environ.get("MODE", "quiz").strip().lower()
DRY = os.environ.get("DRY_RUN", "true").strip().lower() != "false"  # sirf "false" likhne par live
TOKEN = os.environ.get("QUIZ_BOT_TOKEN", "").strip()
OWNER = os.environ.get("OWNER_ID", "").strip()
GEMINI_KEY = (os.environ.get("QUIZ_GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
_models = [os.environ.get("QUIZ_MODEL_NAME", "").strip(), os.environ.get("MODEL_NAME", "").strip(),
           "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
MODELS = list(dict.fromkeys(m for m in _models if m))

STOP = set("the a an of in on at to for and or is are was were be been by with from as that this it its into "
           "over after before has have had will would their his her they he she which who what".split())
BAD_OPT = re.compile(r"\b(all of the above|none of the above|both|neither|above)\b", re.I)
FEED_FAILS = []


# ---------- helpers ----------
def now_ist():
    return datetime.now(IST)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(s or "")))).strip()


def esc(s):
    return html.escape(s, quote=False)


def words(s):
    return re.findall(r"[a-z0-9]+", s.lower())


def nums(s):
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", s)}


def to_int(x):
    try:
        return int(x)
    except Exception:
        return None


def too_similar(title, others):
    a = {w for w in words(title) if w not in STOP}
    for o in others:
        b = {w for w in words(o) if w not in STOP}
        if a and b and len(a & b) / len(a | b) > 0.6:
            return True
    return False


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


def alert(msg):
    print("ALERT:", msg)
    if OWNER and TOKEN:
        try:
            tg("sendMessage", chat_id=OWNER, text=("🧪 " if DRY else "⚠️ ") + "Quiz bot: " + str(msg)[:3500])
        except Exception as e:
            print("alert bhejne mein fail:", e)


def parse_json(txt):
    txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
    a, b = txt.find("{"), txt.rfind("}")
    try:
        j = json.loads(txt[a:b + 1])
        return j if isinstance(j, dict) else None
    except Exception:
        return None


# ---------- state ----------
def load_state():
    try:
        s = json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        s = {}
    for k, v in {"date": "", "polls_today": 0, "llm_today": 0, "digest_date": "", "last_batch": 0,
                 "q_hashes": [], "used_urls": []}.items():
        s.setdefault(k, v)
    today = now_ist().strftime("%Y-%m-%d")
    if s["date"] != today:
        s.update(date=today, polls_today=0, llm_today=0)
    return s


def save_state(s):
    s["q_hashes"] = s["q_hashes"][-800:]
    s["used_urls"] = s["used_urls"][-1500:]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=1), "utf-8")


# ---------- LLM ----------
def llm_json(S, cfg, system, user):
    if S["llm_today"] >= cfg.get("llm_daily_cap", 12):
        raise RuntimeError("LLM daily cap poora ho gaya")
    S["llm_today"] += 1
    last = ""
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
                if r.ok:
                    j = parse_json(r.json()["candidates"][0]["content"]["parts"][0]["text"])
                    if j:
                        return j
                last = f"{m} {r.status_code} {r.text[:150]}"
            except Exception as e:
                last = f"{m} {e}"
            time.sleep(2)
    if GROQ_KEY:
        try:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                              headers={"Authorization": f"Bearer {GROQ_KEY}"},
                              json={"model": "llama-3.3-70b-versatile", "temperature": 0.2,
                                    "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}]}, timeout=90)
            if r.ok:
                j = parse_json(r.json()["choices"][0]["message"]["content"])
                if j:
                    return j
            last = f"groq {r.status_code} {r.text[:150]}"
        except Exception as e:
            last = f"groq {e}"
    raise RuntimeError("LLM fail: " + last)


def lang_rule(cfg):
    lang = cfg["channel"].get("language", "english").lower()
    if lang == "hinglish":
        return ("Write the question and explanation in simple Hinglish (Hindi in Roman script mixed with English). "
                "Keep names, numbers and official terms in English exactly as in the article.")
    return "Write in simple, clear English."


SYS_PICK = (
    "You are the editor of an SSC (MTS/CHSL/CGL) current-affairs channel. From the numbered headlines choose the "
    "items most useful for SSC aspirants: government schemes and policies, appointments, awards and honours, "
    "sports results and events, summits and agreements, defence exercises and acquisitions, economy numbers, "
    "reports and indexes, science and space, important days. Skip opinion, crime, local news, celebrity, party "
    "politics, rumours and duplicates. Return strict JSON only: {\"picks\":[ids]} ordered by importance, at most {N}.")

SYS_DIGEST = (
    "You write short current-affairs points for SSC aspirants. Use ONLY facts present in the given article text. "
    "Never add dates, numbers, names or details that are not in the text. Do not copy more than 12 consecutive "
    "words from the article. Each point: one or two short sentences, max 230 characters, with the key fact "
    "(who/what/where/number). {LANG} Return strict JSON only: "
    "{\"points\":[{\"article_id\":<int>,\"text\":\"...\"}]} with one point per article in the given order; "
    "skip an article if it has no clear SSC-relevant fact.")

SYS_QUIZ = (
    "You create MCQs for SSC MTS/CHSL level current-affairs practice from the given article texts. Rules: use ONLY "
    "facts stated in the article text; the question must be answerable from it and must stand alone (never write "
    "'according to the article/passage/text'). Exactly 4 options and exactly one correct; wrong options must be "
    "plausible and of the same type (names vs names, numbers vs numbers); never use 'all of the above', "
    "'none of the above' or 'both'. Ask key facts: who/what/where/which/when/how many. Prefer SSC-relevant facts "
    "(schemes, appointments, awards, summits, sports, reports/indexes, defence, economy, science). Skip articles "
    "that are opinion, crime or not exam-relevant. At most 2 questions per article. Question under 250 characters, "
    "each option under 80 characters. Keep names, numbers and official terms exactly as in the article. "
    "'evidence' = one sentence copied from the article text that proves the answer (max 30 words). "
    "'explanation' = one short line (max 150 characters). {LANG} Return strict JSON only: "
    "{\"questions\":[{\"article_id\":<int>,\"question\":\"\",\"options\":[\"\",\"\",\"\",\"\"],"
    "\"answer_index\":0,\"explanation\":\"\",\"evidence\":\"\"}]}")


# ---------- sources ----------
def fetch_articles(cfg):
    q = cfg.get("quiz", {})
    max_age = q.get("max_age_hours", 30)
    cutoff = time.time() - max_age * 3600
    ex = [k.lower() for k in cfg.get("exclude_keywords", [])]
    inc = [k.lower() for k in cfg.get("include_keywords", [])]
    out, titles = [], []
    for src in cfg["sources"]:
        try:
            r = requests.get(src["url"], headers=UA, timeout=25)
            r.raise_for_status()
            feed = feedparser.parse(r.content)
            if not feed.entries:
                raise RuntimeError("feed khaali")
        except Exception as e:
            FEED_FAILS.append(f"{src['name']}: {e}")
            continue
        for e in feed.entries[:60]:
            url, title = e.get("link", ""), clean(e.get("title", ""))
            if not url or not title:
                continue
            ts = e.get("published_parsed") or e.get("updated_parsed")
            t = calendar.timegm(ts) if ts else time.time()
            if t < cutoff:
                continue
            snippet = clean(e.get("summary", ""))
            blob = (title + " " + snippet).lower()
            if any(k in blob for k in ex) or any(x in url for x in ("/opinion/", "/editorial/", "/lead/")):
                continue
            if too_similar(title, titles):
                continue
            titles.append(title)
            score = sum(2 for k in inc if k in blob) + (3 - src.get("tier", 2)) + (t - cutoff) / (max_age * 3600)
            out.append({"title": title, "url": url, "source": src["name"], "snippet": snippet, "score": score})
    if FEED_FAILS and (len(FEED_FAILS) >= 2 or not out):
        alert("feed fail: " + " | ".join(FEED_FAILS))
    return sorted(out, key=lambda a: -a["score"])


def get_text(a, limit=3000):
    """(text, full) -- full=False matlab sirf RSS summary mila."""
    try:
        r = requests.get(a["url"], headers=UA, timeout=25)
        if r.ok:
            t = trafilatura.extract(r.text, include_tables=False) or ""
            if len(t) > 400:
                return t[:limit], True
    except Exception as e:
        print("article fetch fail:", a["url"], e)
    return (a["title"] + ". " + a["snippet"])[:limit], False


def chat_target(cfg):
    if DRY:
        return OWNER
    chat = cfg["channel"]["chat_id"]
    if "CHANGE_ME" in chat:
        raise RuntimeError("quiz.json mein channel chat_id (@username) abhi daala nahi")
    return chat


# ---------- digest ----------
def run_digest(cfg, S):
    d = cfg.get("digest", {})
    if not d.get("enabled", True):
        return
    today = now_ist().strftime("%Y-%m-%d")
    if not DRY and S["digest_date"] == today:
        print("digest aaj ho chuka")
        return
    lo, hi = d.get("points", [5, 8])
    chat = chat_target(cfg)
    arts = fetch_articles(cfg)[:30]
    if len(arts) < lo:
        alert(f"digest: sirf {len(arts)} fresh articles mile")
        return
    listing = "\n".join(f"{i} | {a['source']} | {a['title']} | {a['snippet'][:150]}" for i, a in enumerate(arts))
    sel = llm_json(S, cfg, SYS_PICK.replace("{N}", str(hi + 3)), listing)
    picks = []
    for x in sel.get("picks", []):
        i = to_int(x)
        if i is not None and 0 <= i < len(arts) and i not in picks:
            picks.append(i)
    picks = picks[:hi + 3]
    if len(picks) < lo:
        alert(f"digest: LLM ne sirf {len(picks)} relevant items chune")
        return
    texts, blocks = {}, []
    for i in picks:
        t, _ = get_text(arts[i], 2200)
        texts[i] = t
        blocks.append(f"ARTICLE id={i}\nSource: {arts[i]['source']}\nTitle: {arts[i]['title']}\nText: {t}")
    data = llm_json(S, cfg, SYS_DIGEST.replace("{LANG}", lang_rule(cfg)), "\n\n".join(blocks))
    pts, used = [], set()
    for p in data.get("points", []):
        i = to_int(p.get("article_id")) if isinstance(p, dict) else None
        txt = clean(p.get("text", "")) if isinstance(p, dict) else ""
        if i not in texts or i in used or len(txt) < 40:
            continue
        if any(n not in nums(texts[i]) for n in nums(txt) if len(n) >= 2):
            continue  # article mein na milne wala number -> point hata do
        used.add(i)
        pts.append((txt[:260], arts[i]))
        if len(pts) >= hi:
            break
    if len(pts) < d.get("min_points", 4):
        alert(f"digest: verify ke baad sirf {len(pts)} points bache, post nahi kiya")
        return
    tags = " ".join(cfg["channel"].get("hashtags", []))
    while True:
        lines = [f"🗞 <b>SSC Current Affairs | {now_ist().strftime('%d %b %Y')}</b>", ""]
        for n, (txt, a) in enumerate(pts, 1):
            lines.append(f"<b>{n}. {esc(txt)}</b> <a href=\"{html.escape(a['url'], quote=True)}\">Source</a>")
            lines.append("")
        if d.get("footer"):
            lines += [f"<b>{esc(d['footer'])}</b>", ""]
        lines.append(tags)
        text = ("🧪 DRY RUN\n\n" if DRY else "") + "\n".join(lines)
        if len(text) <= 4000 or len(pts) <= 3:
            break
        pts.pop()
    tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", link_preview_options={"is_disabled": True})
    if not DRY:
        S["digest_date"] = today
        if OWNER:
            tg("sendMessage", chat_id=OWNER, text=f"✅ Digest gaya: {len(pts)} points")


# ---------- quiz ----------
def valid_q(it, texts, S):
    try:
        aid = int(it["article_id"])
        text = texts[aid]
        qs = clean(it["question"])
        opts = [clean(o) for o in it["options"]]
        ai = int(it["answer_index"])
        ex = clean(it.get("explanation", ""))
        ev = clean(it.get("evidence", ""))
    except Exception:
        return None
    if len(opts) != 4 or not 0 <= ai < 4 or len({o.lower() for o in opts}) < 4:
        return None
    if not 15 <= len(qs) <= 290 or any(not o or len(o) > 95 for o in opts) or not ex:
        return None
    if BAD_OPT.search(" ".join(opts)) or re.search(r"\b(article|passage|the text|above)\b", qs, re.I):
        return None
    corr = opts[ai]
    if len(corr) > 3 and corr.lower() in qs.lower():
        return None  # sawal mein hi jawab
    tw, tn = set(words(text)), nums(text)
    ew = words(ev)
    if len(ew) < 5 or sum(w in tw for w in ew) / len(ew) < 0.8:
        return None  # evidence article mein nahi mila
    ct = [w for w in words(corr) if w not in STOP]
    if ct and sum(w in tw for w in ct) / len(ct) < 0.7:
        return None  # sahi option article mein nahi mila
    if any(n not in tn for n in nums(corr)) or any(n not in tn for n in nums(qs) if len(n) >= 2):
        return None
    h = hashlib.md5((qs.lower() + "|" + corr.lower()).encode()).hexdigest()[:12]
    if h in S["q_hashes"]:
        return None
    order = list(range(4))
    random.shuffle(order)
    return {"q": qs, "opts": [opts[i] for i in order], "ai": order.index(ai), "ex": ex, "hash": h, "aid": aid}


def run_quiz(cfg, S):
    q = cfg.get("quiz", {})
    per_day, batches = q.get("per_day", 10), q.get("batches", 3)
    batch_size = math.ceil(per_day / batches)
    left = per_day - S["polls_today"]
    if not DRY:
        if left <= 0:
            print("aaj ka quota poora")
            return
        if time.time() - S["last_batch"] < q.get("min_gap_minutes", 90) * 60:
            print("pichla batch abhi gaya hai, skip")
            return
    need = batch_size if DRY else min(batch_size, left)
    chat = chat_target(cfg)
    pool = [a for a in fetch_articles(cfg) if a["url"] not in S["used_urls"]]
    good, tries = [], 0
    while len(good) < need and tries < 2 and pool:
        tries += 1
        chunk, pool = pool[:4], pool[4:]
        texts, blocks, given = {}, [], []
        for a in chunk:
            t, full = get_text(a, 2500)
            if not full:
                continue
            idx = len(given)
            given.append(a)
            texts[idx] = t
            blocks.append(f"ARTICLE id={idx}\nSource: {a['source']}\nTitle: {a['title']}\nText: {t}")
        if not given:
            continue
        S["used_urls"] += [a["url"] for a in given]
        want = need - len(good) + 2
        user = f"Create up to {want} questions in total.\n\n" + "\n\n".join(blocks)
        data = llm_json(S, cfg, SYS_QUIZ.replace("{LANG}", lang_rule(cfg)), user)
        for it in data.get("questions", []):
            if not isinstance(it, dict):
                continue
            v = valid_q(it, texts, S)
            if v and v["hash"] not in {g["hash"] for g in good}:
                v["src"] = given[v["aid"]]["source"]
                good.append(v)
    if not good:
        alert("quiz: ek bhi verified question nahi bana")
        return
    if DRY:
        tg("sendMessage", chat_id=chat, text=f"🧪 DRY RUN: quiz preview ({min(len(good), need)} polls)")
    posted = 0
    for qd in good[:need]:
        suffix = f" [{qd['src']}]"
        ex = qd["ex"][:200 - len(suffix) - 3].rstrip() + suffix
        try:
            tg("sendPoll", chat_id=chat, question=qd["q"], options=qd["opts"], type="quiz",
               correct_option_id=qd["ai"], explanation=ex, is_anonymous=True)
            posted += 1
            if not DRY:
                S["q_hashes"].append(qd["hash"])
        except Exception as e:
            alert(f"poll bhejne mein fail: {e}")
        time.sleep(4)
    if not DRY:
        S["polls_today"] += posted
        S["last_batch"] = time.time()
        if OWNER:
            tg("sendMessage", chat_id=OWNER, text=f"✅ Quiz batch: {posted} polls (aaj {S['polls_today']}/{per_day})")
    if posted < need:
        alert(f"quiz: {need} chahiye the, {posted} gaye (baaki verification mein drop hue)")


def main():
    if not TOKEN:
        sys.exit("QUIZ_BOT_TOKEN secret nahi mila")
    if not (GEMINI_KEY or GROQ_KEY):
        sys.exit("GEMINI_API_KEY / QUIZ_GEMINI_API_KEY nahi mila")
    if DRY and not OWNER:
        sys.exit("DRY_RUN ke liye OWNER_ID chahiye")
    cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
    S = load_state()
    try:
        if MODE == "digest":
            run_digest(cfg, S)
        elif MODE == "quiz":
            run_quiz(cfg, S)
        else:
            sys.exit("MODE digest ya quiz hona chahiye")
    except SystemExit:
        raise
    except Exception as e:
        traceback.print_exc()
        alert(f"{MODE} fail: {e}")
    finally:
        if not DRY:
            save_state(S)


if __name__ == "__main__":
    main()
