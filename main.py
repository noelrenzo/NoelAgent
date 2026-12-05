import os, re, json, time, base64, random, colorsys, traceback, datetime as dt
from urllib.parse import urljoin, urlparse
import requests, feedparser
from bs4 import BeautifulSoup

TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]
GKEY = os.environ["GEMINI_API_KEY"]
GKEYS = [k for k in (GKEY, os.environ.get("GEMINI_API_KEY_2", ""), os.environ.get("GEMINI_API_KEY_3", "")) if k]
GIDX = 0          # key currently in use this run
G_ALERTED = False
WKEY = os.environ.get("WEIR_API_KEY", "")
# Two tiers. BEST = strongest free models (small daily limits, used for drafting, chat, video). FAST = high-limit Flash-Lite models (used first for cheap triage).
# Each tier can be overridden with comma-separated repo variables GEMINI_BEST_MODEL / GEMINI_MODEL. A model that hits its limit (429) or is missing (404) is skipped until it resets.
def _models(var, default): return [m.strip() for m in (os.environ.get(var) or default).split(",") if m.strip()]
FAST = _models("GEMINI_MODEL", "gemini-3.1-flash-lite,gemini-2.5-flash-lite")
BEST = _models("GEMINI_BEST_MODEL", "gemini-3.5-flash,gemini-3-flash-preview,gemini-2.5-flash")
MODEL = FAST[0]
COOL = {}         # "model|keyindex" -> ISO time until which it is skipped (persisted in state.json)
RUN_BUDGET_S = 270          # a run must finish well inside the 5-minute schedule, so one slow job can never block the queue
DEADLINE = 0.0
def time_left(): return (DEADLINE - time.time()) if DEADLINE else 9999.0
SEARCH_MODELS = _models("GEMINI_SEARCH_MODEL", "gemini-3.5-flash,gemini-3-flash-preview,gemini-2.5-flash,gemini-3.1-flash-lite,gemini-2.5-flash-lite")   # models tried in order for Google Search
UA = {"User-Agent": "Mozilla/5.0 (ai-news-bot)"}
STATE_FILE = "state.json"

# ---- settings you can change ----
DIGEST_HOURS = 3            # news batch window
SCAN_HOURS = 6              # X watchlist scan interval (credit-aware)
IDEAS_HOUR_UTC = 7          # daily idea list
WEEKLY_DAY, WEEKLY_HOUR = 6, 17   # Sunday 17:00 UTC (recap + health)
MAX_NEW_PER_SOURCE = 5
WEIR_MIN_LIKES = 100        # only watchlist posts with at least this many likes
WEIR_FREE = 5000            # free credits per month
SCAN_CAP, AGENT_CAP, HARD_CAP = 3500, 4700, 4900   # credit ceilings per use
CATEGORIES = ["Claude/Opus & coding tips", "Creative AI (3D, animation, design)",
              "AI video", "Industry", "Resource lists", "Agents", "Models & benchmarks"]

BASE_STYLE = """Write like a real person on X: plain, short, natural. No hashtags. No emoji spam (max 1, only if natural).
Do NOT start with BREAKING unless major=true and it is genuinely huge. Use ONLY facts in the source text.
Never write something false or misleading on purpose, and never change facts (countries, names, numbers, dates) to provoke replies; rumors must come from a named source and be labelled as unverified. Never invent personal credentials, income, earnings or results ("I made $X", "written by an expert"): write only claims the user could truthfully make. Never add a number, price, date or model name that is not in the source. Include practical details
(price, availability, who gets access) when present. Each tweet <= 280 chars; use up to 4 tweets only if needed."""
STYLE = BASE_STYLE
MUTE = ""        # "", "pause" or "quiet"
SENT_N = 0       # messages actually delivered during this run
HELD = []        # messages held back while muted

def now(): return dt.datetime.now(dt.timezone.utc)
def load():
    try: return json.load(open(STATE_FILE))
    except Exception: return {}
def save(s): json.dump(s, open(STATE_FILE, "w"), indent=1)

# ---------------- Telegram ----------------
def tg(text, force=False, urgent=False, buttons=None):
    """Returns True if sent, False if held (pause/quiet hours). force=True always sends."""
    global SENT_N
    if not force and (MUTE == "pause" or (MUTE == "quiet" and not urgent)):
        HELD.append({"text": text, "buttons": buttons}); del HELD[:-40]; return False
    plain = text[:3300] if "⟦T⟧" in text else text[:4000]
    data = {"chat_id": TG_CHAT, "text": plain, "disable_web_page_preview": "true"}
    if "⟦T⟧" in plain: data["text"] = _html_body(plain); data["parse_mode"] = "HTML"
    if buttons:
        rows = buttons if isinstance(buttons[0], (list, tuple)) and isinstance(buttons[0][0], (list, tuple)) else [buttons]
        data["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]})
    requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, timeout=30).raise_for_status()
    SENT_N += 1
    return True

def tg_photo(path, caption=""):
    with open(path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data={"chat_id": TG_CHAT, "caption": caption[:1000]},
                      files={"photo": f}, timeout=60).raise_for_status()

# ---------------- Gemini ----------------
def _next_reset():
    n = now(); t = n.replace(hour=8, minute=5, second=0, microsecond=0)   # Gemini daily quotas reset at midnight Pacific
    return t if t > n else t + dt.timedelta(days=1)

def gpost(url, tier="best", **kw):
    """POST to Gemini with fallback across models and keys. Moves on to the next model when one is out of quota (429), missing (404), overloaded or down (5xx) or too slow (timeout)."""
    multi = f"models/{MODEL}:" in url
    models = list(dict.fromkeys((BEST + FAST if tier == "best" else FAST + BEST) if multi else [None]))
    tries = len(models) * len(GKEYS); last = None; global GIDX
    kw["timeout"] = min(kw.get("timeout", 60), 150)
    for m in models:
        for j in range(len(GKEYS)):
            if time_left() < 8: raise RuntimeError("run time budget used up")
            ki = (GIDX + j) % len(GKEYS); tag = f"{m}|{ki}"
            if multi and COOL.get(tag, "") > now().isoformat(): continue
            u = url.replace(f"models/{MODEL}:", f"models/{m}:") if multi else url
            try: r = requests.post(u, headers={"x-goog-api-key": GKEYS[ki]}, **kw)
            except requests.RequestException as e:
                last = e
                if multi: COOL[tag] = (now() + dt.timedelta(minutes=3)).isoformat()
                continue
            if r.status_code in (429, 404) and tries > 1:
                last = r
                if multi:
                    daily = r.status_code == 404 or "PerDay" in r.text or "limit: 0" in r.text
                    COOL[tag] = (_next_reset() if daily else now() + dt.timedelta(minutes=2)).isoformat()
                    if daily: tg(f"⚠️ {m} (key {ki+1}) is out of daily quota or unavailable. Skipping it until it resets.", urgent=True)
                continue
            if r.status_code >= 500 and tries > 1:                 # Google overloaded or down: try the next model right away
                last = r
                if multi: COOL[tag] = (now() + dt.timedelta(minutes=5)).isoformat()
                continue
            GIDX = ki
            return r
    if isinstance(last, Exception): raise last
    if last is None: raise RuntimeError("no Gemini model is available right now (all are cooling down)")
    return last

def gemini(prompt, image=None, tier="best"):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    parts = [{"text": prompt}]
    if image: parts.append({"inline_data": {"mime_type": "image/jpeg", "data": image}})
    body = {"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}}
    last = None
    for i in range(2):
        try:
            r = gpost(url, tier=tier, json=body, timeout=75); r.raise_for_status()
            return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        except Exception as e:
            last = e
            if "time budget" in str(e) or time_left() < 15: break
            time.sleep(2)
    raise RuntimeError(f"Gemini failed: {last}")

def gemini_search(prompt):
    """Gemini + Google Search. Tries each search-capable model and key in turn; a model that is missing (404), unsupported (400/403) or out of quota (429) is skipped for a while."""
    body = {"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}]}
    last = None
    for m in SEARCH_MODELS:
        for ki, key in enumerate(GKEYS):
            tag = f"search|{m}|{ki}"
            if COOL.get(tag, "") > now().isoformat(): continue
            if time_left() < 10: raise RuntimeError("run time budget used up")
            try: r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent", headers={"x-goog-api-key": key}, json=body, timeout=90)
            except requests.RequestException as e:
                last = f"{m}: {type(e).__name__}"; COOL[tag] = (now() + dt.timedelta(minutes=3)).isoformat(); continue
            if r.status_code >= 500:
                last = f"{m}: HTTP {r.status_code}"; COOL[tag] = (now() + dt.timedelta(minutes=5)).isoformat(); continue
            if r.status_code in (429, 404, 400, 403):
                last = f"{m}: HTTP {r.status_code}"
                daily = r.status_code != 429 or "PerDay" in r.text or "limit: 0" in r.text
                COOL[tag] = (_next_reset() if daily else now() + dt.timedelta(minutes=2)).isoformat(); continue
            r.raise_for_status()
            return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    raise RuntimeError("no search-capable Gemini model is available right now (" + str(last) + ")")

# ---------------- Weir (X data, credit-aware) ----------------
def weir(st, path, body=None, cap=HARD_CAP):
    """Credit-aware Weir call. Supports up to 3 keys (WEIR_API_KEY, _2, _3): moves to the next key when one is at the cap or out of credits."""
    keys = [k for k in (os.environ.get(n, "") for n in ("WEIR_API_KEY", "WEIR_API_KEY_2", "WEIR_API_KEY_3")) if k]
    if not keys: raise RuntimeError("WEIR_API_KEY not set")
    c = st.setdefault("credits", {}); month = now().strftime("%Y-%m")
    if c.get("month") != month: c.clear(); c.update({"month": month, "used": [0] * len(keys), "alerted": []})
    if not isinstance(c.get("used"), list): c["used"] = [int(c.get("used") or 0)]
    c["used"] += [0] * (len(keys) - len(c["used"]))
    last = None
    for i, key in enumerate(keys):
        if c["used"][i] >= cap: continue
        r = requests.request("POST" if body is not None else "GET", "https://api.weirapp.io" + path,
                             headers={"Authorization": f"Bearer {key}"}, json=body, timeout=40)
        if r.status_code == 402: c["used"][i] = WEIR_FREE; last = f"Weir key {i+1} out of credits"; continue
        r.raise_for_status()
        c["used"][i] += int(r.headers.get("x-credits-charged") or 0)
        for pct in (80, 95):
            tag = f"{i}:{pct}"
            if c["used"][i] >= WEIR_FREE * pct / 100 and tag not in c["alerted"]:
                c["alerted"].append(tag); tg(f"⚠️ Weir key {i+1} at {pct}%: {c['used'][i]}/{WEIR_FREE} credits used this month.", urgent=True)
        return r.json()
    raise RuntimeError(last or f"all {len(keys)} Weir key(s) at the {cap} credit cap")

def weir_posts(page):
    out = []
    for p in page.get("data", []):
        try:
            ts = dt.datetime.fromisoformat(p["createdAt"].replace("Z", "+00:00"))
            u = p["author"]["username"]
            out.append({"id": str(p["id"]), "url": f"https://x.com/{u}/status/{p['id']}", "ts": ts,
                        "text": f"@{u}: {p['text']}", "likes": p.get("likeCount")})
        except Exception: continue
    return out

# ---------------- fetching news ----------------
def page_text(url):
    r = requests.get(url, headers=UA, timeout=25); r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    for t in soup(["script", "style", "nav", "footer", "header", "svg"]): t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()[:9000]

def discover_feed(src, html):
    l = BeautifulSoup(html, "html.parser").find("link", attrs={"type": re.compile("rss|atom")})
    return urljoin(src["url"], l["href"]) if l and l.get("href") else ""

def scrape_links(src, html):
    base, out, seen_l = urlparse(src["url"]).netloc, [], set()
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        u = urljoin(src["url"], a["href"]).split("#")[0]; p = urlparse(u)
        if p.netloc == base and p.path.startswith(src["link_prefix"]) and p.path.rstrip("/") != src["link_prefix"].rstrip("/") and u not in seen_l:
            seen_l.add(u); out.append((u, a.get_text(" ", strip=True)[:120]))
    return out

PUB = {}          # link -> published time (from feeds), used to tell breaking news from old news

def item_age_hours(url):
    p = PUB.get(url)
    return (now() - p).total_seconds() / 3600 if p else None

def feed_items(url):
    r = requests.get(url, headers=UA, timeout=25); r.raise_for_status(); out = []
    for e in feedparser.parse(r.content).entries[:30]:
        link = e.get("link")
        if link and e.get("published_parsed"):
            try: PUB[link] = dt.datetime(*e["published_parsed"][:6], tzinfo=dt.timezone.utc)
            except Exception: pass
        out.append((link, e.get("title", "")))
    return out

def new_items(src, st):
    """RSS first (also auto-discovers feeds on pages); page scraping only as fallback."""
    feed = src["url"] if src["type"] == "rss" else st["feeds"].get(src["name"])
    html, items = None, []
    if src["type"] == "page" and feed is None:
        r = requests.get(src["url"], headers=UA, timeout=25); r.raise_for_status(); html = r.text
        feed = st["feeds"][src["name"]] = discover_feed(src, html)
    if feed:
        try: items = feed_items(feed)
        except Exception:
            if src["type"] == "rss": raise
    if not items and src["type"] == "page":
        if html is None:
            r = requests.get(src["url"], headers=UA, timeout=25); r.raise_for_status(); html = r.text
        items = scrape_links(src, html)
    seen = set(st["seen"]); first = src["name"] not in st["init"]
    fresh = [(u, t) for u, t in items if u and u not in seen]
    if first:
        st["init"].append(src["name"]); st["seen"].extend(u for u, _ in fresh); return []
    fresh = fresh[:MAX_NEW_PER_SOURCE]
    st["seen"].extend(u for u, _ in fresh)      # leftovers are picked up on the next run
    return fresh

# ---------------- verification, chart, drafting ----------------
def classify(title, url, text, prefs=""):
    return gemini(f"""You triage AI news from an OFFICIAL source.{prefs} Title: {title}\nURL: {url}\nText: {text}\n
Return JSON: {{"skip": true if this is not real AI news (jobs, events, marketing fluff, policy boilerplate),
"category": one of {CATEGORIES}, "topic": short lowercase key for the main model/tool/event (e.g. "gpt-6.2"),
"major_score": a number 1-10 (10 = a flagship frontier model release or upgrade from a top lab, a major security breach at a top company, or an industry-shaking announcement everyone in AI will discuss today; 5 or less for niche or non-flagship models, speech/audio/vision models, benchmark articles, safety indexes, tools, research papers and routine updates), "major": true only if major_score is 8 or higher, "release": true if this is an actual new model release or upgrade (not just an announcement of an event),
"facts": up to 8 short factual strings taken from the text}}""", tier="fast")

def nums(s): return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*\.?\d*", s)}
def names(s): return {n.lower() for n in re.findall(r"[A-Za-z]+-?\d+(?:\.\d+)*", s)}
NUMW = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
        "fifteen": "15", "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50", "hundred": "100"}

def verify(tweets, source):
    blob = source.replace(",", ""); low = source.lower(); t = " ".join(tweets)
    blob += " " + " ".join(n for w, n in NUMW.items() if re.search(rf"\b{w}\b", low))
    return [n for n in nums(t) if n not in blob] + [n for n in names(t) if n not in low]

def draft_buttons(did): return [[("✅ Used it", "ok:" + did), ("✏️ Edit", "ed:" + did), ("⏭ Skip", "sk:" + did)], [("🖼 Make an image for this", "im:" + did)]]

NORMAL_POST = "➡️ WHAT TO DO: NORMAL POST (a new post of your own, not a quote or reply)"
IMG_NONE = "🖼 IMAGE: none needed"
IMG_CHART = "🖼 IMAGE: attach the chart that arrives right after this message (numbers checked against the sources)"
IMG_ART = "🖼 IMAGE: attach the AI-generated picture that arrives right after this message (label it as AI-generated). If it can't be made, I'll send you a prompt to make it yourself."

def quote_line(link, action="quote", why=""):
    verb = "QUOTE TWEET this post" if action == "quote" else "REPLY (comment) under this post"
    where = ("\n🔗 " + link) if link else "\n(the post shown in your screenshot)"
    return f"➡️ WHAT TO DO: {verb}{where}" + (f"\nWhy: {why}" if why else "") + "\n🖼 IMAGE: none needed (the original post shows)"

def draft_message(head, tweets, links, bad, img_line=IMG_NONE, src_line="", tag_line="", tagged=None):
    flag = f"\n⚠️ Could not verify: {', '.join(bad)} — check before posting" if bad else ""
    sty = f"\n✍️ Style used: {', '.join(LAST_STYLES)}" if LAST_STYLES else ""
    top = f"{head}\n{NORMAL_POST}\n{img_line}" + (f"\n{src_line}" if src_line else "") + (f"\n{tag_line}" if tag_line else "")
    boxes = lambda xs: "\n\n".join(f"⟦T⟧{t}⟦/T⟧" for t in xs)
    if tagged and len(tagged) == len(tweets):
        return top + "\n\n" + boxes(tagged) + "\n\nWithout tags (same post, no @mentions):\n" + boxes(tweets) + f"\n\nSources:\n{links}{flag}{sty}"
    return top + "\n\n" + boxes(tweets) + f"\n\nSources:\n{links}{flag}{sty}"

def write_and_send(st, group, category, major):
    use_style(st, "news")
    source = " ".join(" ".join(i["facts"]) + " " + i["text"] for i in group)
    srcs = "\n".join(f"- {i['title']} ({i['url']})\n  facts: {i['facts']}\n  text: {i['text'][:3500]}" for i in group)
    prompt = f"""{STYLE}\nmajor={major}. Category: {category}.
Write ONE X post (or short thread) that combines these related items:\n{srcs}\n
Return JSON: {{"tweets": [strings], "comparison": null or {{"metric": "...", "entries": [{{"name": "...", "score": number}}]}}}}
Only include comparison if the source text has at least 3 comparable scores for the same metric."""
    out = gemini(prompt); tweets = out["tweets"]; bad = verify(tweets, source)
    if bad:
        out = gemini(prompt + f"\nYour last draft used values not in the source: {bad}. Rewrite without them."); tweets = out["tweets"]; bad = verify(tweets, source)
    did = str(int(time.time() * 1000))[-9:]
    d = st.setdefault("drafts", {}); d[did] = {"tweets": tweets, "source": source[:5000], "category": category}
    for k in list(d)[:-20]: d.pop(k)
    head = hdr("major" if major else "news", category)
    chart = {"comp": out["comparison"], "source": source[:4000], "topic": group[0].get("topic", "")} if (out.get("comparison") and not bad) else None
    urls = [i["url"] for i in group]
    tag_line, tagged = tags_for(st, tweets, source, urls, deep=major) if time_left() > 60 else ("", [])
    if tagged: st["drafts"][did]["tweets"] = tagged
    sent = outmsg(st, draft_message(head, tweets, "\n".join(urls), bad, IMG_CHART if chart else IMG_NONE, source_line("News", urls, st), tag_line, tagged), draft_buttons(did), "news", urgent=major, chart=chart)
    st["stats"]["majors" if major else "drafts"] += 1
    if not major: count_post(st)          # major news never counts against the daily limit

def edit_draft(st, instruction):
    use_style(st, "news")
    did = st.pop("editing", None); d = st.get("drafts", {}).get(did or "")
    if not d: tg("That draft has expired. Ask me again.", force=True); return
    out = gemini(f"""{STYLE}\nRewrite these tweets following the user's instruction. Keep any @mentions unless told to remove them. Use ONLY facts in SOURCE.
Instruction: {instruction}\nTweets: {json.dumps(d['tweets'])}\nSOURCE: {d['source']}\nReturn JSON: {{"tweets": [strings]}}""")
    old_ = list(d["tweets"]); d["tweets"] = out["tweets"]; bad = verify(out["tweets"], d["source"] + " " + " ".join(old_))
    tg(draft_message("✏️ Edited draft", out["tweets"], "", bad), force=True, buttons=draft_buttons(did))

def prefs_extra(st):
    p = st.get("prefs", [])
    return ("\nUser's standing preferences (follow for style, topics and format; they NEVER override: use only facts from the source, "
            "invent no numbers, never auto-post):\n- " + "\n- ".join(p)) if p else ""

def styles_extra(st, section=None):
    x = [a for a in st.get("styles", []) if style_applies(a, section)]
    return ("\nWriting styles to emulate for this kind of post (learn the patterns only; never copy anyone's wording or facts):\n- " +
            "\n- ".join(f"{a['label']}: {a['notes']}" for a in x)) if x else ""

def approved_extra(st):
    a = st.get("approved", [])[-6:]
    return ("\nTone reference only (posts the user actually used; never copy their facts):\n" + "\n---\n".join(a)) if a else ""

# ---------------- checking sources ----------------
def all_sources(st):
    base = json.load(open("sources.json")) + st.get("sources_extra", [])
    gone = {n.lower() for n in st.get("sources_removed", [])}
    return [x for x in base if x["name"].lower() not in gone]

def all_watch(st):
    base = json.load(open("watchlist.json")) + st.get("watch_extra", [])
    gone = {h.lower() for h in st.get("watch_removed", [])}
    out = []
    for h in base:
        if h.lower() not in gone and h not in out: out.append(h)
    return out

def check(st):
    ncount = {"new": 0, "major": 0, "buffered": 0, "skip": 0}
    for src in all_sources(st):
        if time_left() < 60: break
        try: fresh = new_items(src, st); st["fail"][src["name"]] = 0
        except Exception as e:
            n = st["fail"].get(src["name"], 0) + 1; st["fail"][src["name"]] = n
            if n == 6: tg(f"⚠️ Source failing for 30+ min: {src['name']} ({src['url']})\n{str(e)[:200]}")
            continue
        for url, title in fresh:
            if time_left() < 40:
                if url in st["seen"]: st["seen"].remove(url)      # not processed this run: pick it up next time
                continue
            ncount["new"] += 1
            try:
                text = page_text(url); c = classify(title, url, text, prefs_extra(st) + " If the preferences say to ignore a kind of news, set skip=true for it."); st["gem_fail"] = 0
                if c.get("skip"): ncount["skip"] += 1; continue
                item = {"title": title, "url": url, "text": text, "facts": c.get("facts", []),
                        "category": c.get("category", "Industry"), "topic": (c.get("topic") or title).lower(), "t": now().isoformat()}
                st["week_log"].append({k: item[k] for k in ("t", "title", "url", "category", "facts")})
                ml = st.setdefault("month_log", []); ml.append({"t": item["t"], "title": item["title"], "url": url, "category": item["category"], "facts": item["facts"][:4]}); del ml[:-500]
                if c.get("release"): st.setdefault("releases", []).append({"topic": item["topic"], "t": item["t"], "urls": [url], "bundled": False})
                try: score_ = int(float(c.get("major_score") or 0))
                except Exception: score_ = 0
                is_major = bool(c.get("major")) and score_ >= 8
                age_ = item_age_hours(url)
                if is_major and age_ is not None and age_ > 8: is_major = False               # old news is not breaking news
                if is_major and in_sleep():
                    dd_ = _daily(st)
                    if dd_.get("night_major", 0) >= 2: is_major = False                       # at most 2 night alerts; the rest waits for the morning
                    else: dd_["night_major"] = dd_.get("night_major", 0) + 1
                if is_major: ncount["major"] += 1; write_and_send(st, [item], item["category"], True)
                else: ncount["buffered"] += 1; st["buffer"].append(item)
            except Exception as e:
                if url in st["seen"]: st["seen"].remove(url)
                st["gem_fail"] = st.get("gem_fail", 0) + 1
                if st["gem_fail"] == 3: tg(f"⚠️ Bot is failing to process news (Gemini/page error): {str(e)[:250]}")
    st["diag_check"] = f"{now():%H:%M} UTC official sources: {ncount['new']} new posts, {ncount['major']} major, {ncount['buffered']} kept for the next batch, {ncount['skip']} skipped as not news"

def digest(st):
    if MUTE: return False
    last = dt.datetime.fromisoformat(st["last_digest"]) if st.get("last_digest") else None
    if last and now() - last < dt.timedelta(hours=cv("digest_hours", DIGEST_HOURS)): return False
    st["last_digest"] = now().isoformat()
    cut = (now() - dt.timedelta(hours=30)).isoformat()
    buf = [i for i in st["buffer"] if i["t"] >= cut]; st["buffer"] = []
    by_cat = {}
    for i in buf: by_cat.setdefault(i["category"], {}).setdefault(i["topic"], []).append(i)
    groups = [(cat, g) for cat, topics in by_cat.items() for g in topics.values()]
    groups.sort(key=lambda cg: -(len(cg[1]) + (2 if "Models" in cg[0] else 0)))
    left = max(posts_left(st), 0)
    for cat, g in groups[left:]: st["buffer"].extend(g)          # over the daily limit: keep for tomorrow
    sent = 0
    for cat, group in groups[:left]:
        try: write_and_send(st, group, cat, False); sent += 1
        except Exception as e: st["buffer"].extend(group); tg(f"⚠️ Draft failed for '{group[0]['title']}': {str(e)[:200]}")
        time.sleep(1)
    st["diag_digest"] = f"{now():%H:%M} UTC batch: {len(buf)} items in {len(groups)} groups -> {sent} drafts queued, {len(groups) - min(len(groups), left)} kept for later (daily limit of {cv('daily_max', DAILY_MAX)})"
    return sent > 0

def recent(st, hours):
    cut = now() - dt.timedelta(hours=hours)
    return [x for x in st["week_log"] if dt.datetime.fromisoformat(x["t"]) >= cut]

# ---------------- quote tweets + X leads ----------------
def send_quote_options(st, ctx, note="", image=None, link="", force=False, lead=False, check=False):
    use_style(st, "quote")
    v = check_claim(ctx) if check else None
    if v and not v.get("verdict"): v = None
    fc = ""
    if v:
        fc = (f"FACT-CHECK RESULT: {v.get('verdict')}. Evidence: {v.get('evidence')}. Sources: {v.get('sources')}.\n"
              "Rules: supported -> agree and ADD useful context from the evidence. partly -> agree with the true part and correct the rest. contradicted -> respectfully disagree or correct, using only the evidence. "
              "unverifiable -> do not assert either way; ask for a source or frame it as your opinion. Never claim facts beyond the evidence.")
    reality = bool(v and v.get("verdict") in ("contradicted", "partly"))
    out = gemini(f"""The user wants to respond to this post from X by quote-tweeting it or replying under it. Post: {ctx}
User's angle/note (may be empty): {note}
{fc}
Write 4 quote-tweet options in the user's own voice. Decide from the facts whether the post is right: if it is, add to it; if it is wrong, politely contradict it; if unsure, ask a question.
Mix of: 1) agree + add (or correct, when the evidence says it is wrong), 2) a take with 1-2 sentences of context FIRST then a question, 3) funny/witty, 4) short natural reaction.
Rules: plain human tone, no hashtags, <=280 chars each. Use only facts visible in the post/screenshot or in the fact-check evidence; never invent numbers or put words in the author's mouth; opinions must read as opinions.
{('Tone reference: ' + approved_extra(st)) if st.get('approved') else ''}
First choose "action": "quote" when the response is a take, correction or added context meant for the user's own followers; "reply" when a short comment or question works best directly under the post. If "reply", write the options as short replies.
Return JSON: {{"action": "quote or reply", "why": "one short reason", "options": [{{"style": "...", "text": "..."}}]}}""", image)
    action = out.get("action") if out.get("action") in ("quote", "reply") else "quote"
    vline = ""
    if v:
        vline = f"🔍 Fact-check: {v.get('verdict')}. {v.get('evidence', '')}" + (" Sources: " + ", ".join(v.get("sources", [])) if v.get("sources") else "") + "\n\n"
    head = (hdr("reality" if reality else "xlead", KIND_NAMES.get(lead, lead) if isinstance(lead, str) else "X post") + " (not confirmed news)\n" if lead else hdr("quote") + "\n") + quote_line(link, action, str(out.get("why", ""))[:120]) + f"\n\nTheir post: {ctx[:300]}\n\n" + vline
    tg(head + "\n\n".join(f"{i+1}) [{o['style']}]\n⟦T⟧{o['text']}⟦/T⟧" for i, o in enumerate(out["options"])), force=force)
    st["stats"]["quotes"] += 1

def get_tweet(st, url):
    """Fallback chain for one post: FxTwitter -> Weir (search that user's recent posts)."""
    m = re.search(r"(?:x|twitter)\.com/([^/\s]+)/status/(\d+)", url)
    if not m: return None
    try:
        j = requests.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}", headers=UA, timeout=20).json()["tweet"]
        return f"@{j['author']['screen_name']}: {j['text']}"
    except Exception: pass
    try:
        for p in weir_posts(weir(st, "/v1/x/search", {"fromUsers": [m.group(1)], "limit": 20}, cap=AGENT_CAP)):
            if p["id"] == m.group(2): return p["text"]
    except Exception: pass
    return None

def quote_help(st, m):
    text = (m.get("text") or m.get("caption") or "").strip(); image = None
    if m.get("photo"):
        fid = m["photo"][-1]["file_id"]
        fp = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getFile", params={"file_id": fid}, timeout=30).json()["result"]["file_path"]
        image = base64.b64encode(requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{fp}", timeout=60).content).decode()
    if not text and not image: return
    tweet = get_tweet(st, text) if "status/" in text else None
    if "status/" in text and not tweet and not image:
        tg("Couldn't read that link. Paste the tweet text or send a screenshot instead.", force=True); return
    send_quote_options(st, tweet or text or "(see screenshot)", re.sub(r"https?://\S+", "", text).strip(), image, link=(re.search(r"https?://(?:x|twitter)\.com/\S+", text) or [""])[0] if re.search(r"https?://(?:x|twitter)\.com/\S+", text) else "", force=True, check=bool(tweet or text))

def verified_tweet(url):
    m = re.search(r"(?:x|twitter)\.com/([^/\s]+)/status/(\d+)", url)
    if not m: return None
    j = requests.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}", headers=UA, timeout=20).json().get("tweet")
    if not j or j["author"]["screen_name"].lower() != m.group(1).lower(): return None
    if now().timestamp() - j.get("created_timestamp", 0) > 24 * 3600: return None
    return {"id": m.group(2), "url": f"https://x.com/{m.group(1)}/status/{m.group(2)}", "text": f"@{j['author']['screen_name']}: {j['text']}"}

TOPIC_MIN_LIKES = 300
TOPIC_QUERIES = ["new AI model release", "AI model benchmark comparison", "same prompt two AI models side by side",
                 "I tested the new AI model", "AI agents new tool", "AI video model new", "Claude Gemini GPT Grok DeepSeek update"]

def pick_relevant(cands, limit=3):
    """Keep only posts clearly about AI and useful for the account, best first, max 2 per author, each labelled with a kind."""
    if not cands: return []
    items = [{"id": c["id"], "text": c["text"][:280]} for c in cands[:30]]
    out = gemini(f"""You pick X posts worth quote-tweeting for an AI-news account. Keep ONLY posts clearly about AI that fit one of these kinds:
news (new model release, upgrade, outage, security issue, major AI company news), comparison (side-by-side or same-prompt test of two or more AI models, benchmark results),
test (someone's hands-on test or demo of an AI model with real results), video (AI video/creative/3D demos), agents (AI agents/tools/open-source projects).
Reject everything else (cars, rockets, space, politics, general jokes, replies, anything not about AI). At most 2 posts per author. Prefer a mix of kinds.
Also set "claim": true if the post makes a specific factual claim worth fact-checking (numbers, release facts, comparisons), false for pure opinions or jokes.
Return JSON {{"picks": [{{"id": "...", "kind": "news|comparison|test|video|agents", "claim": true}}]}}, best first, at most {limit}; empty list if none qualify.
Posts: {json.dumps(items)}""", tier="fast")
    by = {c["id"]: c for c in cands}; res = []
    for p in out.get("picks", []):
        c = by.get(str(p.get("id")))
        if c: c["kind"] = str(p.get("kind", "other")); c["claim"] = bool(p.get("claim")); res.append(c)
    return res[:limit]

def scan_candidates(st):
    """X-wide AI discovery. Weir topic searches (2 rotating queries per scan) + a small watchlist search; fallback to Google Search + FxTwitter."""
    cutoff = now() - dt.timedelta(hours=24); out, notes = [], []
    i = st.get("q_idx", 0); picks = [TOPIC_QUERIES[(i + k) % len(TOPIC_QUERIES)] for k in range(2)]; st["q_idx"] = (i + 2) % len(TOPIC_QUERIES)
    for q in picks:
        try:
            ps = weir_posts(weir(st, "/v1/x/search", {"query": q, "language": "en", "minLikes": TOPIC_MIN_LIKES, "limit": 8}, cap=SCAN_CAP))
            fresh = [p for p in ps if p["ts"] >= cutoff]; out += fresh; notes.append(f"'{q}': {len(ps)} found, {len(fresh)} fresh")
        except Exception as e:
            notes.append(f"'{q}' failed: {str(e)[:60]}"); break
    try:
        ps = weir_posts(weir(st, "/v1/x/search", {"fromUsers": all_watch(st), "onlyOriginal": True, "minLikes": WEIR_MIN_LIKES, "limit": 8}, cap=SCAN_CAP))
        fresh = [p for p in ps if p["ts"] >= cutoff]; out += fresh; notes.append(f"watchlist: {len(ps)} found, {len(fresh)} fresh")
    except Exception as e:
        notes.append(f"watchlist failed: {str(e)[:60]}")
    seen_ids = set(); out = [p for p in out if not (p["id"] in seen_ids or seen_ids.add(p["id"]))]
    st["scan_note"] = "Last scan: " + " | ".join(notes)
    if out: return out, "weir"
    try:   # fallback: Google Search finds popular AI posts, FxTwitter verifies each one is real and recent
        txt = gemini_search("Using Google Search, find popular posts on X (x.com) from the last 24 hours about AI: new model releases or upgrades, side-by-side comparisons of AI models, "
                            "hands-on tests, AI video/agent demos. List the direct x.com/<user>/status/<id> URL of each post you actually found. Do not guess or invent URLs.")
    except Exception as e:
        st["scan_note"] += f" | Google fallback failed: {str(e)[:60]}"; return [], "none"
    res = []
    for u in dict.fromkeys(re.findall(r"https?://(?:x|twitter)\.com/[^/\s]+/status/\d+", txt)):
        try:
            t = verified_tweet(u)
            if t: res.append(t)
        except Exception: continue
    return res, "google"

def scan_x(st, force=False):
    if MUTE and not force: return
    last = dt.datetime.fromisoformat(st["last_scan"]) if st.get("last_scan") else None
    if not force and last and now() - last < dt.timedelta(hours=cv("scan_hours", SCAN_HOURS)): return
    st["last_scan"] = now().isoformat()
    cands, how = scan_candidates(st)
    seen = set(st.setdefault("seen_tweets", [])); sent = 0
    cands.sort(key=lambda p: -(p.get("likes") or 0))
    cands = [c for c in cands if c["id"] not in seen]
    try: cands = pick_relevant(cands, 3)
    except Exception as e: st["scan_note"] = f"lead filter failed ({str(e)[:60]})"; cands = []
    for t in cands:
        if t["id"] in seen: continue
        try:
            st["seen_tweets"].append(t["id"]); send_quote_options(st, t["text"], link=t["url"], lead=t.get("kind") or True, force=force, check=bool(t.get("claim")) and sent < 2); sent += 1
        except Exception: continue
        if sent >= 3: break
    st["seen_tweets"] = st["seen_tweets"][-500:]
    if force and not sent: tg("No AI posts worth quoting right now (try again later, or check /status for what the last scan found).", force=True)


# ---------------- web-wide research (beyond X) ----------------
WEB_HOURS = 4
WEB_DEFAULT = {"subreddits": ["LocalLLaMA", "singularity", "ClaudeAI", "OpenAI", "artificial"],
               "hn_keywords": ["AI", "LLM", "Claude", "Gemini", "GPT"], "gh_topics": ["llm", "ai-agent"]}

def web_cfg(st):
    c = st.setdefault("web", {})
    for k, v in WEB_DEFAULT.items(): c.setdefault(k, list(v))
    return c

def hn_items(st):
    ts = int((now() - dt.timedelta(hours=24)).timestamp()); out = {}
    for kw in web_cfg(st)["hn_keywords"][:6]:
        r = requests.get("https://hn.algolia.com/api/v1/search", params={"tags": "story", "query": kw, "numericFilters": f"created_at_i>{ts},points>60", "hitsPerPage": 10}, headers=UA, timeout=25)
        r.raise_for_status()
        for h in r.json().get("hits", []):
            u = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
            out[u] = {"src": "Hacker News", "title": h.get("title", ""), "url": u, "score": h.get("points", 0), "text": ""}
    return list(out.values())

def reddit_items(st):
    out = []
    for sub in web_cfg(st)["subreddits"][:8]:
        r = requests.get(f"https://www.reddit.com/r/{sub}/top/.rss?t=day&limit=8", headers=UA, timeout=25); r.raise_for_status()
        for e in feedparser.parse(r.content).entries[:8]:
            out.append({"src": f"Reddit r/{sub}", "title": e.get("title", ""), "url": e.get("link", ""), "score": 0, "text": ""})
    return out

def github_items(st):
    d = (now() - dt.timedelta(days=7)).strftime("%Y-%m-%d"); out = []
    for t in web_cfg(st)["gh_topics"][:4]:
        r = requests.get("https://api.github.com/search/repositories", params={"q": f"topic:{t} created:>{d}", "sort": "stars", "order": "desc", "per_page": 6},
                         headers={**UA, "Accept": "application/vnd.github+json"}, timeout=25); r.raise_for_status()
        for x in r.json().get("items", []):
            out.append({"src": "GitHub", "title": f"{x['full_name']}: {x.get('description') or ''}"[:200], "url": x["html_url"], "score": x.get("stargazers_count", 0), "text": x.get("description") or ""})
    return out

def hf_items(st):
    r = requests.get("https://huggingface.co/api/models", params={"sort": "trendingScore", "limit": 8}, headers=UA, timeout=25); r.raise_for_status()
    return [{"src": "Hugging Face (trending)", "title": m.get("id", ""), "url": "https://huggingface.co/" + m.get("id", ""), "score": m.get("likes", 0), "text": ""} for m in r.json()]

def sweep_items(st):
    """Live web research through Gemini + Google Search; keeps only items whose URL really appears in the search answer."""
    txt = gemini_search("Using Google Search, list the most notable AI developments from the last 24 hours: new model releases or upgrades, benchmark results, comparisons of AI models, "
                        "security incidents, major company or policy news, new tools. For each give a one-line title, what happened (with exact numbers if any) and the source URL.")
    out = gemini(f"""Extract items from this text. Return JSON {{"items": [{{"title": "", "url": "", "summary": ""}}]}}. Only include items whose URL is present in the text.\nTEXT:\n{txt[:7000]}""", tier="fast")
    return [{"src": "Web search", "title": i.get("title", ""), "url": i.get("url", ""), "score": 0, "text": i.get("summary", "")}
            for i in out.get("items", []) if i.get("url") and i["url"] in txt]

def pick_web(items, limit=4):
    its = [{"id": str(i), "src": x["src"], "title": x["title"][:160], "score": x["score"]} for i, x in enumerate(items[:40])]
    out = gemini(f"""You pick items for an AI-news X account to react to. Keep ONLY items clearly about AI of these kinds: news (model release/upgrade, outage, security issue, major company news),
comparison (model-vs-model tests, benchmarks), test (hands-on results), video (AI video/creative/3D), agents (agents/tools/open-source projects), resource (genuinely useful free courses/lists/tools).
Reject anything else, including security breaches (handled separately). Prefer a mix of kinds and sources. Return JSON {{"picks": [{{"id": "...", "kind": "news|comparison|test|video|agents|resource"}}]}}, best first, at most {limit}; empty if none qualify.
Items: {json.dumps(its)}""", tier="fast")
    res = []
    for p in out.get("picks", []):
        try: x = items[int(p["id"])]; x["kind"] = str(p.get("kind", "other")); res.append(x)
        except Exception: continue
    return res[:limit]

def official_domains(st): return {urlparse(x["url"]).netloc.replace("www.", "") for x in all_sources(st)}

def web_leads(st, force=False, limit=None, quiet=False):
    use_style(st, "web")
    if MUTE and not force: return
    if not force and posts_left(st) <= 0: return
    last = dt.datetime.fromisoformat(st["last_web"]) if st.get("last_web") else None
    if not force and last and now() - last < dt.timedelta(hours=cv("web_hours", WEB_HOURS)): return
    st["last_web"] = now().isoformat()
    notes, items = [], []
    off = {o.lower() for o in web_cfg(st).get("off", [])}
    for name, fn in [(n, f) for n, f in (("Hacker News", hn_items), ("Reddit", reddit_items), ("GitHub", github_items), ("Hugging Face", hf_items), ("Web search", sweep_items)) if n.lower() not in off]:
        try: got = fn(st) if name != "Web search" else fn(st); items += got; notes.append(f"{name}: {len(got)}")
        except Exception as e: notes.append(f"{name} failed: {str(e)[:40]}")
    pool = st.setdefault("repo_pool", [])
    for x in [x for x in items if x["src"] == "GitHub"]:
        name = urlparse(x["url"]).path.strip("/")
        if name and x["text"] and name.lower() not in {p["name"].lower() for p in pool}:
            pool.append({"name": name, "url": x["url"], "desc": x["text"][:160], "stars": x.get("score", 0), "t": now().isoformat()})
    pcut = (now() - dt.timedelta(days=21)).isoformat(); st["repo_pool"] = [p for p in pool if p["t"] >= pcut][-60:]
    items = [x for x in items if x["src"] != "GitHub"]          # GitHub finds feed the repo roundup instead of separate leads
    seen = set(st.setdefault("seen_web", []))
    fresh = [x for x in items if x["url"] and x["url"] not in seen and x["title"]]
    fresh.sort(key=lambda x: -(x.get("score") or 0))
    st["web_note"] = "Last web scan: " + " | ".join(notes) + f" | new: {len(fresh)}"
    for x in fresh: st["seen_web"].append(x["url"])
    st["seen_web"] = st["seen_web"][-800:]
    try: picks = pick_web(fresh, limit or max(1, min(4, posts_left(st)))) if fresh else []
    except Exception as e: st["web_note"] += f" | filter failed: {str(e)[:50]}"; picks = []
    sent = 0
    for x in picks:
        try:
            try: body = (x["text"] + " " + page_text(x["url"]))[:6000]
            except Exception: body = x["text"]
            source = f"{x['title']} {body}"
            out = gemini(f"""{STYLE}\nSOURCE ({x['src']}): {x['title']} {x['url']}\n{body}\n
Write JSON {{"why": "one line on why this matters to AI followers", "tweets": [2 alternative draft posts in the user's style using ONLY facts in SOURCE]}}""")
            bad = verify(out["tweets"], source); did = str(int(time.time() * 1000))[-9:]
            d = st.setdefault("drafts", {}); d[did] = {"tweets": out["tweets"], "source": source[:5000], "category": x["kind"]}
            for k in list(d)[:-20]: d.pop(k)
            off = urlparse(x["url"]).netloc.replace("www.", "") in official_domains(st)
            sc = f", {x['score']} pts/stars" if x.get("score") else ""
            outmsg(st, f"{web_hdr(x)}{sc}\n{NORMAL_POST}\n{IMG_NONE} (the link preview shows)\nShare this link in your post: {x['url']}\n\n{x['title'][:200]}\n" + ("✅ Official source\n" if off else "⚠️ Not confirmed news: check the link first\n") +
               f"\nWhy: {out.get('why','')}\n\n" + "\n\n".join(f"{i+1})\n⟦T⟧{t}⟦/T⟧" for i, t in enumerate(out["tweets"])) +
               (f"\n\n⚠️ Could not verify: {', '.join(bad)}" if bad else ""), draft_buttons(did), "web", force=force)
            st["stats"]["quotes"] += 1; sent += 1; count_post(st)
        except Exception as e: st["web_note"] += f" | draft failed: {str(e)[:50]}"
    if force and not sent and not quiet: tg("No new web leads worth posting right now. " + st["web_note"], force=True)

# ---------------- learning a style from an account ----------------
def learn_style(st, handle):
    ps = weir_posts(weir(st, "/v1/x/search", {"fromUsers": [handle], "onlyOriginal": True, "limit": 15}, cap=AGENT_CAP))
    if not ps: raise RuntimeError(f"no posts found for @{handle}")
    texts = "\n---\n".join(p["text"][:280] for p in ps)
    out = gemini(f"""Analyse how @{handle} writes on X from these recent posts. Describe PATTERNS ONLY (tone, length, openers, emoji use, structure, recurring formats, kinds of AI topics). Never quote their posts.
POSTS:\n{texts}\nReturn JSON {{"style": "1-2 sentences", "tweet_types": [up to 6 short labels], "topics": [up to 6]}}""")
    label = f"@{handle} (auto)"
    x = [a for a in st.get("styles", []) if a["label"] != label]
    x.append({"label": label, "sections": STYLE_SECTIONS.get(handle.lower(), []), "notes": (str(out.get("style", "")) + " Types: " + "; ".join(map(str, out.get("tweet_types", []))))[:350]})
    st["styles"] = x[-12:]; st.setdefault("style_refresh", {})[handle] = now().isoformat()
    return out

def ensure_styles(st):
    """Learn (and weekly refresh) the writing style of accounts in style_accounts. One per run."""
    for h in st.get("style_accounts", [])[:3]:
        last = st.get("style_refresh", {}).get(h)
        if last and now() - dt.datetime.fromisoformat(last) < dt.timedelta(days=7): continue
        try: learn_style(st, h)
        except Exception as e:
            st.setdefault("style_refresh", {})[h] = (now() - dt.timedelta(days=6)).isoformat()   # retry tomorrow
            st["web_note"] = st.get("web_note", "") + f" | style @{h} failed: {str(e)[:50]}"
        break

def t_add_style_account(st, handle, user_said):
    if not _said(user_said): return NOT_SAID
    h = (handle or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", h): return {"error": "invalid X handle"}
    try: out = learn_style(st, h)
    except Exception as e: return {"error": str(e)[:200]}
    if h.lower() not in {x.lower() for x in st.setdefault("style_accounts", [])}: st["style_accounts"].append(h)
    return {"ok": f"learned @{h}'s style (patterns only) and will refresh weekly", "style": out.get("style"), "types": out.get("tweet_types")}

def t_remove_style_account(st, handle, user_said):
    if not _said(user_said): return NOT_SAID
    h = (handle or "").strip().lstrip("@")
    st["style_accounts"] = [x for x in st.get("style_accounts", []) if x.lower() != h.lower()]
    st["styles"] = [a for a in st.get("styles", []) if a["label"].lower() != f"@{h} (auto)".lower()]
    return {"ok": "removed", "style_accounts": st["style_accounts"]}

WEB_SOURCES = ["Hacker News", "Reddit", "GitHub", "Hugging Face", "Web search"]

def t_toggle_web_source(st, name, enabled, user_said):
    if not _said(user_said): return NOT_SAID
    n = next((w for w in WEB_SOURCES if w.lower() == (name or "").strip().lower()), None)
    if not n: return {"error": f"web sources: {', '.join(WEB_SOURCES)}"}
    c = web_cfg(st); off = [o for o in c.get("off", []) if o.lower() != n.lower()]
    if not enabled: off.append(n)
    c["off"] = off
    return {"ok": f"{n} is now {'on' if enabled else 'off'}", "turned_off": off}

def t_subreddit(st, name, user_said, add=True):
    if not _said(user_said): return NOT_SAID
    n = re.sub(r"^/?r/", "", (name or "").strip()).strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_]{2,25}", n): return {"error": "invalid subreddit name"}
    subs = web_cfg(st)["subreddits"]
    if add and n.lower() not in {x.lower() for x in subs}: subs.append(n)
    if not add: web_cfg(st)["subreddits"] = [x for x in subs if x.lower() != n.lower()]
    return {"ok": "updated", "subreddits": web_cfg(st)["subreddits"]}

# ---------------- section labels and per-section writing styles ----------------
SECS = {"news": "📰 NEWS", "major": "🚨 MAJOR NEWS", "xlead": "🔎 X LEAD", "quote": "💬 QUOTE HELP", "web": "🌐 WEB LEAD", "repofind": "📦 REPO FIND",
        "modelfind": "🤗 TRENDING MODEL", "repo": "📦 REPO ROUNDUP", "article": "📝 ARTICLE", "compare": "🆚 COMPARISON IDEAS", "preview": "🗓 RELEASE PREVIEW",
        "bundle": "🌆 EVENING ROUNDUP", "rumor": "🕵️ RUMOR WATCH (unverified)", "ideas": "💡 DAILY IDEAS", "weekly": "🗓 WEEKLY RECAP", "custom": "🧩 CUSTOM", "picks": "🧠 TOP PICKS", "security": "🔐 SECURITY ALERT", "deals": "🎁 FREE DEAL (verified on the official page)", "freetools": "🧰 FREE TOOLS ROUNDUP", "reality": "🔍 REALITY CHECK (this post looks wrong or exaggerated)"}

def hdr(key, extra=""): return f"📌 {SECS[key]}" + (f" · {extra}" if extra else "")

def web_hdr(x):
    k = KIND_NAMES.get(x["kind"], x["kind"])
    if x["src"] == "GitHub": return hdr("repofind", f"{k} · GitHub")
    if x["src"].startswith("Hugging Face"): return hdr("modelfind", k)
    return hdr("web", f"{k} · {x['src']}")

STYLE_SECTIONS = {"octoberry": ["news", "web", "quote", "takes", "general"], "e1genqq": ["repo", "article"], "jony_palino": ["comparison"], "iiamjeph": ["deals", "freetools"]}
SEED_STYLES = [
 {"label": "@Octoberry (reference)", "sections": ["news", "web", "quote", "takes", "general"],
  "notes": "Casual, short, reaction-style posts: hands-on model tests with real usage stats, quick opinions on model news ('ngl', 'lol'), memes and quote tweets, shares test links."},
 {"label": "@e1genqq repo roundup", "sections": ["repo"],
  "notes": "Hook line about a whole studio or workflow built from N free GitHub repos, 1-2 punchy setup lines, then a numbered list '01 Name → what it does' each followed by its GitHub link, a closing flow line (Brief → build → polish → ship) and a short 'bookmark this' call to action. Energetic and direct."},
 {"label": "@e1genqq article", "sections": ["article"],
  "notes": "Long practical how-to article: strong thesis intro, numbered sections (01, 02...), concrete steps with examples or code snippets, a 'rule to remember', licensing or caveat notes, short punchy paragraphs, takeaway at the end."},
 {"label": "@iiamjeph free deals", "sections": ["deals", "freetools"],
  "notes": "Alert-style opener in caps with an emoji (like 'FREE X ACCESS FOR 1 MONTH'), one line on the extra perk, 'try it here' plus the link, 2-3 plain steps, and honest caveats (only continue if checkout says $0 due today, cancel before it renews, price after). For tool lists: '32 free tools, save it' style with the link."},
 {"label": "@jony_palino comparison", "sections": ["comparison"],
  "notes": "Title line 'A vs B vs C vs D.' then two or three lines starting with '>' giving short takes on the matchup that mattered and what stood out; paired with a side-by-side grid video of the same prompt's outputs."}]
STYLE_KEYS = ["news", "web", "quote", "takes", "repo", "article", "comparison", "deals", "freetools", "general"]
LAST_STYLES = []

def seed_styles(st):
    have = {x["label"] for x in st.get("styles", [])}
    missing = [x for x in SEED_STYLES if x["label"] not in have]
    if missing: st["styles"] = missing + st.get("styles", [])
    st["styles_seeded"] = True

def tag_auto_styles(st):
    """Auto-learned styles get their section tags (so e.g. the repo style is not used for news)."""
    for a in st.get("styles", []):
        if a["label"].endswith("(auto)") and not a.get("sections"):
            a["sections"] = STYLE_SECTIONS.get(a["label"][1:].split()[0].lower(), [])

def style_applies(a, section):
    secs = a.get("sections") or []
    return section is None or not secs or section in secs

def use_style(st, section):
    """Set the writing style for the current job: base rules + preferences + only the styles tied to this section."""
    global STYLE, LAST_STYLES
    mine = [a for a in st.get("styles", []) if style_applies(a, section)]
    LAST_STYLES = [a["label"] for a in mine]
    STYLE = BASE_STYLE + prefs_extra(st) + styles_extra(st, section) + approved_extra(st)

def t_set_style_sections(st, index, sections, user_said):
    if not _said(user_said): return NOT_SAID
    x = st.get("styles", [])
    if not 1 <= int(index) <= len(x): return {"error": "no such style number"}
    secs = [str(z).lower() for z in (sections or [])]
    if any(z not in STYLE_KEYS for z in secs): return {"error": f"sections must be from: {', '.join(STYLE_KEYS)}"}
    x[int(index) - 1]["sections"] = secs
    return {"ok": f"style '{x[int(index) - 1]['label']}' now applies to: {', '.join(secs) or 'all sections'}"}

# ---------------- settings, daily budget, helpers ----------------
TZ_OFFSET = 1                 # hours from UTC for "today" (Nigeria = 1); change with: "set tz_offset to 0"
DAILY_MAX, DAILY_MIN = 8, 2   # original posts per day (news batches, web leads, repo roundups, custom sections)
CFGV = {}                     # chat-changed settings (state.json "cfg")

def cv(k, d): return CFGV.get(k, d)

def day_key(st): return (now() + dt.timedelta(hours=cv("tz_offset", TZ_OFFSET))).strftime("%Y-%m-%d")

def _daily(st):
    d = st.setdefault("daily", {})
    if d.get("day") != day_key(st): d.clear(); d.update({"day": day_key(st), "n": 0, "min_done": False})
    return d

def posts_left(st): return int(cv("daily_max", DAILY_MAX)) - _daily(st)["n"]
def count_post(st): _daily(st)["n"] += 1

SETTINGS = {"daily_max": (1, 12), "daily_min": (0, 6), "digest_hours": (1, 12), "scan_hours": (2, 24), "web_hours": (2, 24), "tz_offset": (-12, 14),
            "ideas_hour_utc": (0, 23), "release_hour_utc": (0, 23), "bundle_hour_utc": (0, 23), "catchup_hour_utc": (0, 23),
            "sleep_start_utc": (0, 23), "sleep_end_utc": (0, 23), "queue_on": (0, 1), "per_slot": (1, 8), "tags_on": (0, 1), "image_gen": (0, 1), "image_gen_max": (0, 10)}

def t_set_setting(st, key, value, user_said):
    if not _said(user_said): return NOT_SAID
    if key not in SETTINGS: return {"error": f"allowed settings: {', '.join(SETTINGS)}"}
    c = st.setdefault("cfg", {})
    if str(value).lower() == "off" and key.startswith("sleep"): c[key] = "off"; return {"ok": f"{key} = off"}
    try: v = int(value)
    except Exception: return {"error": "value must be a whole number"}
    lo, hi = SETTINGS[key]
    if not lo <= v <= hi: return {"error": f"{key} must be between {lo} and {hi}"}
    c[key] = v; return {"ok": f"{key} = {v}", "cfg": c}

def tg_doc(path, caption=""):
    with open(path, "rb") as f:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendDocument", data={"chat_id": TG_CHAT, "caption": caption[:900]}, files={"document": f}, timeout=90).raise_for_status()

def send_draft(st, head, tweets, links, bad, source, category, urgent=False, count=True, force=False, kind="news", queue=False, img=None):
    did = str(int(time.time() * 1000))[-9:]
    d = st.setdefault("drafts", {}); d[did] = {"tweets": tweets, "source": source[:5000], "category": category}
    for k in list(d)[:-20]: d.pop(k)
    urls = re.findall(r"https?://[^\s]+", links or "")
    tag_line, tagged = tags_for(st, tweets, source, urls, deep=(urgent or category == "Security")) if (category in TAG_CATS and time_left() > 60) else ("", [])
    if tagged: st["drafts"][did]["tweets"] = tagged
    msg = draft_message(head, tweets, links, bad, IMG_ART if img else IMG_NONE, source_line(category, urls, st), tag_line, tagged)
    sent = outmsg(st, msg, draft_buttons(did), kind, urgent=urgent, force=force, queue=queue, img=img)
    if count: count_post(st)
    return sent

# ---------------- fact-check for quote tweets ----------------
def check_claim(text):
    try:
        ans = gemini_search("Fact-check this X post using reliable sources. Say clearly whether it is supported, partly true, contradicted, or cannot be verified. "
                            "Give the key evidence and source URLs.\nPOST: " + text[:500])
        v = gemini(f"""From this fact-check write JSON {{"verdict": "supported|partly|contradicted|unverifiable", "evidence": "1-2 sentences", "sources": [source URLs that appear in the text]}}.
TEXT:\n{ans[:4000]}""", tier="fast")
        v["sources"] = [u for u in v.get("sources", []) if u in ans][:2]
        return v
    except Exception:
        return None

# ---------------- release preview, evening bundle, benchmark comparison ----------------
def benchmark_blob(st, topic):
    parts = []
    try: parts.append(page_text("https://artificialanalysis.ai/leaderboards/models")[:5000])
    except Exception: pass
    try:
        parts.append(gemini_search(f"Current benchmark scores (Artificial Analysis Intelligence Index, LMArena, or the company's own published benchmarks) for {topic} compared with the top "
                                   "flagship AI models (GPT, Claude, Gemini, Grok, DeepSeek, Kimi). Give model names with exact scores and source URLs.")[:5000])
    except Exception: pass
    blob = " ".join(parts); comp = None
    if blob.strip():
        try:
            o = gemini(f"""From TEXT return JSON {{"comparison": null or {{"metric": "", "entries": [{{"name": "", "score": 0}}]}}}}.
Use ONLY scores literally present in TEXT, for ONE metric, at least 3 models including {topic}. Otherwise null.\nTEXT:\n{blob[:9000]}""", tier="fast")
            comp = o.get("comparison")
        except Exception: pass
    return blob, comp

def release_watch(st, force=False):
    use_style(st, "news")
    """Once a day: preview post for launches/events the COMPANY has officially announced for today or the next 2 days."""
    if not force and (MUTE or now().hour < cv("release_hour_utc", 6) or st.get("last_release_watch") == day_key(st)): return
    st["last_release_watch"] = day_key(st)
    if posts_left(st) <= 0 and not force: return
    try:
        txt = gemini_search("Using Google Search, find AI model releases, product launches or livestream events that the COMPANY ITSELF has officially announced for today or the next 2 days "
                            "(official blog, official account or event page). Exclude leaks and rumors. For each give company, what is announced, date/time and the official source URL.")
        out = gemini(f"""Extract JSON {{"events": [{{"company": "", "what": "", "when": "", "url": ""}}]}}. Only items whose URL is present in the text.\nTEXT:\n{txt[:6000]}""", tier="fast")
        ev = [e for e in out.get("events", []) if e.get("url") and e["url"] in txt][:3]
        if not ev:
            if force: tg("No officially announced launches or events found for the next 2 days.", force=True)
            return
        d = gemini(f"""{STYLE}\nWrite ONE 'what to expect today' preview post (or a very short thread) using ONLY these officially announced facts.
Say clearly it is announced and not yet released. No rumors, no guessed specs or benchmarks.\nEVENTS: {json.dumps(ev)}\nSOURCE: {txt[:5000]}\nReturn JSON {{"tweets": [strings]}}""")
        bad = verify(d["tweets"], txt)
        send_draft(st, hdr("preview", "officially announced"), d["tweets"], "\n".join(e["url"] for e in ev), bad, txt, "Release preview", force=force, img="Teaser illustration for an upcoming AI model launch event: glowing abstract neural shapes and a countdown mood.")
    except Exception as e:
        st["web_note"] = st.get("web_note", "") + f" | release watch failed: {str(e)[:50]}"

def release_bundle(st, force=False):
    use_style(st, "news")
    """Once a day in the evening: everything known about today's releases, with a benchmark comparison chart when real numbers exist."""
    n = now()
    if not force and (MUTE or n.hour < cv("bundle_hour_utc", 17) or st.get("last_bundle") == day_key(st)): return
    st["last_bundle"] = day_key(st)
    cut = (n - dt.timedelta(hours=24)).isoformat()
    todo = [r for r in st.get("releases", []) if (force or not r.get("bundled")) and r["t"] >= cut][:2]
    if force and not todo: tg("No major releases in the last 24 hours to round up.", force=True)
    for r in todo:
        r["bundled"] = True
        key = (r["topic"].split() or [""])[0].lower()
        facts = [x for x in st.get("month_log", []) if key and key in (x["title"] + " " + " ".join(x["facts"])).lower()][-10:]
        blob, comp = benchmark_blob(st, r["topic"])
        source = json.dumps(facts) + " " + blob
        try:
            d = gemini(f"""{STYLE}\nWrite an evening roundup (one post or a thread of 3-5 posts) about {r['topic']}: what was released, price/availability, and how it compares with top models.
Use ONLY facts in SOURCE. If benchmark numbers are missing say so, do not guess.\nSOURCE: {source[:9000]}\nReturn JSON {{"tweets": [strings]}}""")
            bad = verify(d["tweets"], source)
            send_draft(st, hdr("bundle", r['topic']), d["tweets"], "\n".join(r.get("urls", [])), bad, source, "Release roundup", force=force)
            if comp and not bad:
                p = chart_with_art(st, comp, source, r["topic"])
                if p: tg_photo(p, "Benchmark chart for the roundup (numbers checked against the sources)")
        except Exception as e:
            st["web_note"] = st.get("web_note", "") + f" | bundle failed: {str(e)[:50]}"

# ---------------- repo roundups ("repo section") ----------------
REPO_THEMES = ["AI agents", "AI video editing and motion graphics", "3D and animation", "UI and UX design with AI", "local LLM tools", "voice and audio AI", "coding agents", "RAG and data tools"]

def repo_roundup(st, theme=None, n=15, force=False, quiet=False):
    use_style(st, "repo")
    if not force and (MUTE or posts_left(st) <= 0): return
    i = st.get("repo_i", 0); theme = theme or REPO_THEMES[i % len(REPO_THEMES)]
    if theme == REPO_THEMES[i % len(REPO_THEMES)]: st["repo_i"] = i + 1
    since = (now() - dt.timedelta(days=365)).strftime("%Y-%m-%d")
    r = requests.get("https://api.github.com/search/repositories", params={"q": f"{theme} in:name,description,topics stars:>150 pushed:>{since} archived:false", "sort": "stars", "order": "desc", "per_page": 40},
                     headers={**UA, "Accept": "application/vnd.github+json"}, timeout=25); r.raise_for_status()
    repos = {x["full_name"]: {"url": x["html_url"], "desc": (x.get("description") or "")[:160]} for x in r.json().get("items", []) if x.get("description") and not x.get("archived")}
    pool_repos = {p["name"]: {"url": p["url"], "desc": p["desc"]} for p in st.get("repo_pool", []) if p.get("desc")}
    repos = {**pool_repos, **repos}
    if len(repos) < 8:
        if not quiet: tg(f"Couldn't find enough good repos for '{theme}'.", force=True)
        return
    avail = json.dumps([{"name": k, "desc": v["desc"]} for k, v in list(repos.items())[:40]])
    o = gemini(f"""{STYLE}\nBuild a GitHub repo roundup post on the theme '{theme}' from ONLY these real repos: {avail}
Pick the {n} most useful and varied. Return JSON {{"hook": "1-2 punchy lines that fit THIS theme, no income claims, no invented credentials. Do not reuse an opener from this list: {st.get('hooks', [])[-6:]}", "intro": ["2-3 very short lines"], "picks": [{{"name": "owner/repo", "line": "max 9 words describing what it does, based on its description"}}],
"flow": "a short arrow chain like Idea -> build -> test -> ship", "closing": "one short line asking people to bookmark it"}}""")
    lines, used = [], []
    for p in o.get("picks", []):
        if p.get("name") in repos and p["name"] not in used:
            used.append(p["name"]); lines.append(f"{len(used):02d} {p['name'].split('/')[1]} → {p.get('line', '')}\n{repos[p['name']]['url']}")
    if len(lines) < 5:
        if not quiet: tg("The roundup didn't come out right (too few valid repos). Try again.", force=True)
        return
    text = f"{o.get('hook', '')}\n\n" + "\n".join(o.get("intro", [])[:3]) + "\n\n" + "\n".join(lines) + f"\n\n{o.get('flow', '')}\n\n{o.get('closing', '')}"
    vtext = " ".join([str(o.get("hook", "")), " ".join(map(str, o.get("intro", []))), " ".join(str(p.get("line", "")) for p in o.get("picks", []) if p.get("name") in repos), str(o.get("flow", "")), str(o.get("closing", ""))])
    bad = verify([vtext], " ".join(v["desc"] + " " + k for k, v in repos.items()) + " " + avail)
    st["last_repo"] = day_key(st)
    st.setdefault("hooks", []).append(str(o.get("hook", ""))[:80]); del st["hooks"][:-10]
    head = hdr("repo", f"{theme} ({len(lines)} repos, all checked on GitHub)")
    if len(text) > 3500:
        half = len(lines) // 2; part1 = text[:text.index(lines[half])]; part2 = text[len(part1):]
        send_draft(st, head + " (part 1)", [part1], "", bad, avail, "Repo roundup", force=force)
        tg("Part 2:\n\n" + part2, force=force)
    else: send_draft(st, head, [text], "", bad, avail, "Repo roundup", force=force, kind="repo", queue=True, img=f"Concept collage of a modern creative workspace for {theme}: floating interface panels, tools and code windows, polished and colorful.")

def repo_weekly(st):
    n = now()
    if n.weekday() != 2 or n.hour < 10 or st.get("last_repo") == day_key(st): return
    try: repo_roundup(st)
    except Exception as e: st["web_note"] = st.get("web_note", "") + f" | repo roundup failed: {str(e)[:50]}"

# ---------------- monthly article ----------------
def article_draft(st, topic=None, force=False):
    use_style(st, "article")
    log = [x for x in st.get("month_log", [])][-120:]
    if not topic:
        if not log:
            if force: tg("I don't have enough collected news yet to pick an article topic. Give me one: ask in chat, e.g. 'draft an article about AI video tools'.", force=True)
            return
        t = gemini(f"""Pick the single best topic for a detailed, practical article for an AI audience from this month's verified news. Return JSON {{"topic": "", "angle": ""}}.\nNEWS: {json.dumps([{'t': x['title'], 'c': x['category']} for x in log])[:6000]}""", tier="fast")
        topic = f"{t.get('topic', '')}: {t.get('angle', '')}"
    key = (topic.split() or [""])[0].lower()
    urls = [x["url"] for x in log if key and key in (x["title"] + " " + " ".join(x["facts"])).lower()][-5:]
    texts = []
    for u in urls:
        try: texts.append(f"[{u}] " + page_text(u)[:4000])
        except Exception: pass
    try: texts.append("[web search] " + gemini_search(f"Key verified facts and current context for an article about: {topic}. Include source URLs.")[:5000])
    except Exception: pass
    source = " ".join(texts) + " " + json.dumps([x for x in log if key and key in x["title"].lower()])[:3000]
    outline = gemini(f"""{STYLE}\nOutline a detailed practical article on: {topic}. Audience: AI-curious builders. Use only the SOURCE for facts.
Return JSON {{"title": "", "subtitle": "", "hook": "2-3 short paragraphs with an opener that fits this topic and is NOT one of: {st.get('hooks', [])[-6:]}", "sections": [{{"heading": "", "points": ["..."]}}], "closing": "short practical takeaway + a rule to remember"}} with 5-7 sections.\nSOURCE: {source[:9000]}""")
    parts = [f"# {outline.get('title', topic)}\n\n*{outline.get('subtitle', '')}*\n\n{outline.get('hook', '')}"]; unverified = []
    for i, sec in enumerate(outline.get("sections", [])[:7], 1):
        body = gemini(f"""{STYLE}\nWrite section {i} of the article '{outline.get('title', '')}': '{sec.get('heading', '')}'. Points to cover: {sec.get('points')}.
150-250 words, practical, use short paragraphs and numbered steps or a small code/example block where it helps. Facts, numbers, prices and claims ONLY from SOURCE; general how-to advice is fine.
Never invent credentials, income or results.\nSOURCE: {source[:9000]}\nReturn JSON {{"text": ""}}""")
        txt = body.get("text", ""); bad = verify([txt], source)
        if bad: unverified.append(f"section {i}: {', '.join(bad)}")
        parts.append(f"## {i:02d} {sec.get('heading', '')}\n\n{txt}")
    parts.append(f"## Takeaway\n\n{outline.get('closing', '')}")
    path = "article.md"; open(path, "w").write("\n\n".join(parts))
    st["last_article"] = now().strftime("%Y-%m")
    st.setdefault("hooks", []).append(str(outline.get("hook", ""))[:80]); del st["hooks"][:-10]
    tg_doc(path, hdr("article", outline.get('title', topic)) + "\n" + NORMAL_POST + "\nReview every claim before posting. " + ("⚠️ Unverified numbers: " + "; ".join(unverified) if unverified else "Numbers checked against the sources."))
    count_post(st)
    try:
        cprompt = f"Editorial cover illustration for an article titled '{outline.get('title', topic)}'."
        cover = gen_image(st, cprompt, "cover.png")
        if cover: tg_photo(cover, hdr("article", "cover") + " AI-generated illustration. Label it as AI-generated if you post it.")
        else: no_image(st, cprompt)
    except Exception: pass

def article_monthly(st):
    n = now()
    if MUTE or (n + dt.timedelta(hours=cv("tz_offset", TZ_OFFSET))).day != 1 or n.hour < 10 or st.get("last_article") == n.strftime("%Y-%m"): return
    try: article_draft(st)
    except Exception as e: st["web_note"] = st.get("web_note", "") + f" | article failed: {str(e)[:50]}"

# ---------------- custom sections you define in chat ----------------
def run_sections(st):
    use_style(st, "general")
    if MUTE: return
    n = now()
    for sec in st.get("sections", []):
        if n.hour < int(sec.get("hour_utc", 9)): continue
        last = dt.datetime.fromisoformat(sec["last_iso"]) if sec.get("last_iso") else None
        gap = {"daily": 0.9, "weekly": 6.9, "monthly": 27.9}.get(sec.get("every", "weekly"), 6.9)
        if last and (n - last).total_seconds() < gap * 86400: continue
        if posts_left(st) <= 0: continue
        try:
            txt = agent_run(st, f"Scheduled section '{sec['name']}'. The user pre-approved drafting for this section, so write the draft now. Instructions: {sec['instructions']}. "
                                "Use tools for every fact, label leads as leads, keep it short for a phone, no invented numbers.")
            sec["last_iso"] = n.isoformat()
            did = str(int(time.time() * 1000))[-9:]; d = st.setdefault("drafts", {}); d[did] = {"tweets": [txt], "source": "", "category": sec["name"]}
            outmsg(st, f"{hdr('custom', sec['name'])}\n{NORMAL_POST}\n\n{txt}", [("✅ Used it", "ok:" + did), ("⏭ Skip", "sk:" + did)], "custom"); count_post(st)
        except Exception as e:
            st["web_note"] = st.get("web_note", "") + f" | section {sec['name']} failed: {str(e)[:50]}"

def t_add_section(st, name, instructions, every, hour_utc, user_said):
    if not _said(user_said): return NOT_SAID
    secs = st.setdefault("sections", [])
    name = (name or "").strip()[:40]; every = (every or "weekly").lower()
    if not name or not (instructions or "").strip(): return {"error": "need a name and instructions"}
    if every not in ("daily", "weekly", "monthly"): return {"error": "every must be daily, weekly or monthly"}
    if len(secs) >= 6 and name.lower() not in {s["name"].lower() for s in secs}: return {"error": "6 custom sections max. Remove one first."}
    hr = 9 if hour_utc in (None, "") else max(0, min(23, int(hour_utc)))
    st["sections"] = [s for s in secs if s["name"].lower() != name.lower()] + [{"name": name, "instructions": instructions.strip()[:600], "every": every, "hour_utc": hr}]
    return {"ok": f"added section '{name}' ({every}, about {hr}:00 UTC). It counts toward the daily post limit.", "sections": [s["name"] for s in st["sections"]]}

def t_remove_section(st, name, user_said):
    if not _said(user_said): return NOT_SAID
    st["sections"] = [s for s in st.get("sections", []) if s["name"].lower() != (name or "").lower()]
    return {"ok": "removed", "sections": [s["name"] for s in st["sections"]]}

def ensure_minimum(st):
    """Around the catch-up hour, if fewer than the minimum daily posts were drafted, pull in the best web leads."""
    d = _daily(st); need = int(cv("daily_min", DAILY_MIN)) - d["n"]
    if MUTE or now().hour < cv("catchup_hour_utc", 17) or d.get("min_done") or need <= 0: return
    d["min_done"] = True
    web_leads(st, force=True, limit=need, quiet=True)

# ---------------- posting windows (queue), security watch, current models ----------------
SLOTS_WEEKDAY = [7, 11, 14, 17, 20]     # UTC hours when queued drafts are delivered (08:00, 12:00, 15:00, 18:00, 21:00 Nigeria time)
SLOTS_WEEKEND = [9, 14, 18]
PRIO = {"deals": 0, "news": 0, "repo": 1, "freetools": 2, "web": 2, "rumor": 3, "custom": 4}
KIND_NAMES = {"news": "AI news post", "comparison": "model comparison post", "test": "hands-on test", "video": "AI video demo", "agents": "agents/tools post", "resource": "useful resource"}

def outmsg(st, text, buttons=None, kind="news", urgent=False, force=False, chart=None, queue=True, img=None):
    """Deliver now (urgent/manual) or queue until the next posting window. Returns True only when sent immediately."""
    if urgent or force or not queue or not cv("queue_on", 1):
        sent = tg(text, force=force, urgent=urgent, buttons=buttons)
        if sent and (chart or img): send_extras(st, chart, img)
        return sent
    ob = st.setdefault("outbox", []); ob.append({"t": now().isoformat(), "text": text, "buttons": buttons, "kind": kind, "chart": chart, "img": img}); del ob[:-40]
    return False

def slot_hours(st):
    wk = (now() + dt.timedelta(hours=cv("tz_offset", TZ_OFFSET))).weekday() >= 5
    return list(cv("slots_weekend", SLOTS_WEEKEND) if wk else cv("slots_weekday", SLOTS_WEEKDAY))

def release_outbox(st):
    """At each posting window, deliver the best queued drafts (priority order), a couple at a time, never everything at once."""
    if MUTE: return
    n = now(); d = _daily(st); done = d.setdefault("slots_done", [])
    hours = slot_hours(st); due = [h for h in hours if h <= n.hour and h not in done]
    if not due: return
    done.extend(due)
    cut = (n - dt.timedelta(hours=20)).isoformat()
    ob = sorted([x for x in st.get("outbox", []) if x["t"] >= cut], key=lambda x: (PRIO.get(x["kind"], 9), x["t"]))
    per = int(cv("per_slot", max(1, -(-int(cv("daily_max", DAILY_MAX)) // max(len(hours), 1)))))
    send, st["outbox"] = ob[:per], ob[per:]
    for it in send:
        tg("⏰ Posting window now\n" + it["text"], buttons=it.get("buttons"))
        if it.get("chart") or it.get("img"): send_extras(st, it.get("chart"), it.get("img"))
    if not send:
        ls = st.get("last_sent"); idle = (n - dt.datetime.fromisoformat(ls)).total_seconds() / 3600 if ls else 99
        if idle >= 5 and d.get("quiet_n", 0) < 2: d["quiet_n"] = d.get("quiet_n", 0) + 1; quiet_report(st)      # explain the silence instead of leaving you guessing

def local_hours(hours, st): return ", ".join(f"{(h + int(cv('tz_offset', TZ_OFFSET))) % 24:02d}:00" for h in hours)

def show_schedule(st):
    q = st.get("outbox", [])
    tg(f"⏰ Posting windows (your local time)\nWeekdays: {local_hours(cv('slots_weekday', SLOTS_WEEKDAY), st)}\nWeekends: {local_hours(cv('slots_weekend', SLOTS_WEEKEND), st)}\n"
       f"Drafts per window: {int(cv('per_slot', max(1, -(-int(cv('daily_max', DAILY_MAX)) // len(SLOTS_WEEKDAY)))))}\nWaiting in the queue: {len(q)}"
       + ("".join(f"\n- {x['kind']}: {x['text'][:70].splitlines()[0]}" for x in q[:6]) if q else "")
       + "\n\nMajor news, security alerts, release previews, evening roundups and quote leads are sent immediately. Change times in chat: 'send drafts at 9am, 1pm and 6pm'. "
         "These default times are a guess; say 'learn my best times from @yourhandle' and I'll use your own past posts.", force=True)

def t_set_post_slots(st, weekday_hours, weekend_hours, user_said):
    if not _said(user_said): return NOT_SAID
    tz = int(cv("tz_offset", TZ_OFFSET)); c = st.setdefault("cfg", {})
    for key, hrs in (("slots_weekday", weekday_hours), ("slots_weekend", weekend_hours)):
        if hrs:
            try: u = sorted({(int(h) - tz) % 24 for h in hrs if 0 <= int(h) <= 23})[:8]
            except Exception: return {"error": "hours must be whole numbers 0-23 in the user's local time"}
            if u: c[key] = u
    return {"ok": "updated", "weekday_local": local_hours(cv("slots_weekday", SLOTS_WEEKDAY), st), "weekend_local": local_hours(cv("slots_weekend", SLOTS_WEEKEND), st)}

def learn_best_times(st, handle):
    ps = weir_posts(weir(st, "/v1/x/search", {"fromUsers": [handle], "limit": 40}, cap=AGENT_CAP))
    if len(ps) < 15: return {"error": f"only {len(ps)} posts found for @{handle}; need at least 15"}
    by = {}
    for p in ps: by.setdefault(p["ts"].hour, []).append(p.get("likes") or 0)
    avg = {h: sum(v) / len(v) for h, v in by.items() if len(v) >= 2}
    if len(avg) < 3: return {"error": "not enough posts per hour to learn from yet"}
    hours = sorted(sorted(avg, key=lambda h: -avg[h])[:4])
    c = st.setdefault("cfg", {}); c["slots_weekday"] = hours; c["slots_weekend"] = hours[:3]; st["my_handle"] = handle
    return {"ok": f"posting windows set from @{handle}'s best-performing hours (by likes)", "local_hours": local_hours(hours, st)}

def t_learn_best_times(st, handle, user_said):
    if not _said(user_said): return NOT_SAID
    h = (handle or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", h): return {"error": "invalid X handle"}
    try: return learn_best_times(st, h)
    except Exception as e: return {"error": str(e)[:200]}

# ---------------- security watch: only MAJOR breaches, immediately, at any hour ----------------
SECURITY_FEEDS = [("BleepingComputer", "https://www.bleepingcomputer.com/feed/"), ("The Hacker News", "https://feeds.feedburner.com/TheHackersNews"),
                  ("Krebs on Security", "https://krebsonsecurity.com/feed/"), ("SecurityWeek", "https://www.securityweek.com/feed/"),
                  ("CISA advisories", "https://www.cisa.gov/cybersecurity-advisories/all.xml")]
SEC_WORDS = re.compile(r"breach|hacked|\bhack\b|ransomware|zero-day|0-day|compromis|data leak|supply.chain|backdoor|exploit|cyberattack|stolen|leak", re.I)

def security_items(st):
    items = []
    for name, url in SECURITY_FEEDS:
        try: items += [{"src": name, "url": u, "title": t} for u, t in feed_items(url) if u and SEC_WORDS.search(t or "")]
        except Exception as e: st["sec_note"] = f"{name} failed: {str(e)[:40]}"
    try:
        ts = int((now() - dt.timedelta(hours=12)).timestamp())
        for kw in ("breach", "hacked", "ransomware", "zero-day"):
            r = requests.get("https://hn.algolia.com/api/v1/search", params={"tags": "story", "query": kw, "numericFilters": f"created_at_i>{ts},points>150", "hitsPerPage": 5}, headers=UA, timeout=20)
            r.raise_for_status()
            items += [{"src": "Hacker News", "url": h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}", "title": h.get("title", "")} for h in r.json().get("hits", [])]
    except Exception as e: st["sec_note"] = f"HN failed: {str(e)[:40]}"
    return items

def security_watch(st, force=False):
    seen = set(st.setdefault("seen_sec", [])); items = security_items(st)
    new = [x for x in items if x["url"] not in seen]
    if not st.get("sec_init") and not force:        # first run: remember what exists, alert only on new things
        st["sec_init"] = True; st["seen_sec"] = [x["url"] for x in items][-600:]; return
    for x in new: st["seen_sec"].append(x["url"])
    st["seen_sec"] = st["seen_sec"][-600:]
    d = _daily(st)
    if not new or d.get("sec_calls", 0) >= 8:
        if force: tg("No new security items to judge right now.", force=True)
        return
    d["sec_calls"] = d.get("sec_calls", 0) + 1
    use_style(st, "general")
    judge = gemini(f"""Items from security news feeds. Group the ones about the same incident and decide which incidents are MAJOR.
MAJOR means: a breach or serious security incident (data breach, hack, supply-chain attack, critical zero-day being exploited) affecting a top tech company, AI lab, cloud provider, widely used software/library/OS, or millions of users, AND likely to trend widely.
NOT major: routine patches, small companies, minor vulnerabilities, opinion, vendor marketing, research with no real-world victims.
Return JSON {{"incidents": [{{"title": "", "company": "", "ids": [item numbers], "major": true}}]}}.
Items: {json.dumps([{'i': i, 'src': x['src'], 'title': x['title']} for i, x in enumerate(new[:40])])}""", tier="fast")
    sent_keys = st.setdefault("sec_sent", []); sent = 0
    for inc in judge.get("incidents", []):
        if not inc.get("major"): continue
        key = (str(inc.get("company", "")) + str(inc.get("title", "")))[:40].lower()
        if key in sent_keys: continue
        ids = [i for i in inc.get("ids", []) if isinstance(i, int) and 0 <= i < len(new)]
        if not ids: continue
        srcs = sorted({new[i]["src"] for i in ids}); url = new[ids[0]]["url"]
        try: body = page_text(url)
        except Exception: body = " ".join(new[i]["title"] for i in ids)
        source = body + " " + " ".join(new[i]["title"] for i in ids)
        corroborated = len(srcs) >= 2
        o = gemini(f"""{STYLE}\nWrite ONE short, factual alert post about this security incident. Use ONLY facts in SOURCE; no speculation about who is to blame or the impact.
{'Several outlets report it.' if corroborated else 'Only one outlet reports it so far: say "reportedly" and that it is developing.'}\nSOURCE: {source[:6000]}\nReturn JSON {{"tweets": [strings]}}""")
        bad = verify(o["tweets"], source); did = str(int(time.time() * 1000))[-9:]
        dd = st.setdefault("drafts", {}); dd[did] = {"tweets": o["tweets"], "source": source[:5000], "category": "Security"}
        for k in list(dd)[:-20]: dd.pop(k)
        urls_ = [new[i]["url"] for i in ids[:3]]
        tl_, tagged_ = tags_for(st, o["tweets"], source, urls_, deep=True) if time_left() > 60 else ("", [])
        if tagged_: dd[did]["tweets"] = tagged_
        tg(draft_message(hdr("security", inc.get("company", "")), o["tweets"], "\n".join(urls_), bad, IMG_NONE, source_line("Security", urls_, st), tl_, tagged_) +
           f"\n\n{'✅ Reported by ' + str(len(srcs)) + ' outlets: ' + ', '.join(srcs) if corroborated else '⚠️ Single report so far (' + srcs[0] + '): verify before posting'}",
           urgent=True, force=force, buttons=draft_buttons(did))
        sent_keys.append(key); del sent_keys[:-40]; st["stats"]["majors"] += 1; sent += 1
    if force and not sent: tg("No major security incident right now (checked the security news feeds).", force=True)

# ---------------- current model names (so ideas never use outdated models) ----------------
def current_models(st):
    c = st.get("models_cache", {})
    if c.get("names") and c.get("t") and now() - dt.datetime.fromisoformat(c["t"]) < dt.timedelta(days=3): return c["names"]
    names = list(c.get("names", []))
    try:
        txt = gemini_search("What are the current latest flagship AI models from OpenAI, Anthropic, Google, xAI, DeepSeek, Moonshot (Kimi), Alibaba (Qwen), Meta and Mistral as of today? Give exact current model names and versions.")
        o = gemini(f"""Extract JSON {{"models": [exact model names that appear in the text]}}.\nTEXT:\n{txt[:5000]}""", tier="fast")
        got = [m for m in o.get("models", []) if str(m).lower() in txt.lower()][:20]
        if got: names = got
    except Exception: pass
    names = list(dict.fromkeys(names + [r.get("topic", "") for r in st.get("releases", []) if r.get("topic")]))[:25]
    st["models_cache"] = {"t": now().isoformat(), "names": names}
    return names

# ---------------- image generation (Gemini image models) ----------------
IMAGE_MODELS = _models("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image,gemini-3-pro-image-preview")
NOIMGTXT = "Style: clean modern editorial illustration. Absolutely no text, letters, numbers, logos, watermarks or real people."

def gen_image(st, prompt, path="gen.png", strict=True):
    """Generate an image with a Gemini image model. Returns a file path or None. Limited per day; switches itself off for 12h when the account has no image quota."""
    d = _daily(st)
    if not cv("image_gen", 1) or d.get("img", 0) >= int(cv("image_gen_max", 3)):
        st["img_reason"] = "cap" if cv("image_gen", 1) else "off"; return None
    if st.get("img_off_until", "") > now().isoformat(): st["img_reason"] = "off"; return None
    body = {"contents": [{"parts": [{"text": prompt + (" " + NOIMGTXT if strict else "")}]}], "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    last = None
    for m in IMAGE_MODELS:
        for key in GKEYS:
            try: r = requests.post(f"{GBASE}/v1beta/models/{m}:generateContent", headers={"x-goog-api-key": key}, json=body, timeout=120)
            except Exception as e: last = str(e)[:60]; continue
            if r.status_code != 200: last = f"{m}: HTTP {r.status_code}"; continue
            try:
                for p in r.json()["candidates"][0]["content"]["parts"]:
                    inline = p.get("inlineData") or p.get("inline_data")
                    if inline and inline.get("data"):
                        open(path, "wb").write(base64.b64decode(inline["data"])); d["img"] = d.get("img", 0) + 1; return path
            except Exception as e: last = str(e)[:60]
    st["img_reason"] = "off"; st["img_off_until"] = (now() + dt.timedelta(hours=12)).isoformat()
    if st.get("img_warned") != day_key(st):
        st["img_warned"] = day_key(st)
        tg("🖼 Image generation isn't available on your Gemini account right now (" + str(last) + "). On the free tier image models usually have no quota; turning on billing in Google AI Studio unlocks them. "
           "Until then I keep drawing exact charts with code and send text-only drafts otherwise.")
    return None

def no_image(st, prompt, force=False, strict=True):
    """When the picture could not be generated, hand over a ready-to-paste prompt so the user can make it in any image tool."""
    why = "the daily image limit is reached" if st.get("img_reason") == "cap" else "image generation isn't available right now"
    full = prompt.strip() + " Landscape 16:9, high quality." + (" " + NOIMGTXT if strict else "")
    tg(f"🖼 I couldn't make this picture ({why}). Paste this prompt into any image tool (the Gemini app, ChatGPT, Copilot...) and attach the result to your post. Label it as AI-generated.\n\n⟦T⟧{full}⟦/T⟧", force=force)

def compose_over_bg(chart_path, bg_path, out="chart_art.png"):
    from PIL import Image
    bg = Image.open(bg_path).convert("RGB").resize((1600, 900)); ch = Image.open(chart_path).convert("RGB"); ch.thumbnail((1420, 780))
    bg.paste(ch, ((1600 - ch.width) // 2, (900 - ch.height) // 2)); bg.save(out); return out

def chart_with_art(st, comp, source, topic=None):
    """Exact chart drawn with code (numbers can never be garbled) in a brand-new design every time, placed over AI-generated background art when image generation is available."""
    p = make_chart(comp, source, style=random_chart_style(st), topic=topic)
    if not p: return None
    bg = gen_image(st, random.choice(["Abstract futuristic technology background with a soft glow, 16:9, calm empty center", "Minimal geometric pattern background in soft colors, 16:9, calm empty center",
                                      "Painterly gradient sky background, 16:9, calm empty center", "Dark moody circuit-board texture background, 16:9, calm empty center"]), "bg.png")
    try: return compose_over_bg(p, bg) if bg else p
    except Exception: return p

def send_extras(st, chart=None, img=None):
    if chart:
        p = chart_with_art(st, chart["comp"], chart["source"], chart.get("topic"))
        if p: tg_photo(p, "Chart for the post above (numbers checked against the sources)")
    if img:
        p = gen_image(st, img)
        if p: tg_photo(p, "🖼 AI-generated illustration, not data. Label it as AI-generated if you post it.")
        else: no_image(st, img)

def image_cmd(st, prompt):
    if not (prompt or "").strip(): tg("Tell me what to draw, for example: /image a neon fox typing on a laptop", force=True); return False
    p = gen_image(st, prompt.strip()[:500], "user.png", strict=False)
    if p: tg_photo(p, "🖼 AI-generated image. Label it as AI-generated when you post it.")
    else: no_image(st, prompt.strip()[:500], force=True, strict=False)
    return bool(p)

# ---------------- free deals and free tools (verified on official pages before drafting) ----------------
FREE_TOOL_THEMES = ["AI video generation", "AI image generation", "AI coding", "AI writing and research", "AI voice and audio", "AI design and presentations"]

def free_deals(st, force=False):
    """Free access / free trial / free credit offers. Only offers confirmed on the company's own page are drafted."""
    use_style(st, "deals")
    if not force and (MUTE or now().hour < cv("release_hour_utc", 6) + 2 or st.get("last_deals") == day_key(st) or posts_left(st) <= 0): return
    st["last_deals"] = day_key(st)
    txt = gemini_search("Using Google Search, find AI tool or AI plan promotions running right now that give free access, free credits, free trials or free months, announced by the company itself "
                        "(official site, blog or official account). For each give the company, the offer, who qualifies, conditions, the end date, the price after the free period, and the official URL.")
    o = gemini(f"""Extract JSON {{"offers": [{{"company": "", "offer": "", "ends": "", "price_after": "", "url": ""}}]}}. Only offers whose URL is present in the text.\nTEXT:\n{txt[:7000]}""", tier="fast")
    seen = set(st.setdefault("seen_deals", []))
    offers = [x for x in o.get("offers", []) if x.get("url") and x["url"] in txt and x["url"] not in seen][:4]
    ok, unverified = [], []
    for x in offers:
        st["seen_deals"].append(x["url"])
        try: page = page_text(x["url"])
        except Exception: page = ""
        if not page: unverified.append(x); continue
        j = gemini(f"""Does this official page confirm the offer? Return JSON {{"verified": true, "terms": "the key conditions, end date and price after the free period exactly as the page states them (empty if not stated)"}}.
verified must be false unless the page itself states the offer.\nOFFER: {json.dumps(x)}\nPAGE: {page[:6000]}""", tier="fast")
        if j.get("verified"): x["terms"] = j.get("terms", ""); x["page"] = page; ok.append(x)
        else: unverified.append(x)
    del st["seen_deals"][:-200]
    for x in ok[:2]:
        source = x["page"] + " " + x.get("terms", "")
        d = gemini(f"""{STYLE}\nWrite ONE post about this VERIFIED free offer: {x.get('company')} - {x.get('offer')}. Use an alert-style opener, say what you get, give 2-3 short steps, and add honest caveats:
end date, price after the free period, cancel before it renews if a card is needed, who qualifies. Link ONLY to {x['url']} (no referral links). Never exaggerate (no 'free forever'). Facts ONLY from SOURCE.\nSOURCE: {source[:6000]}\nReturn JSON {{"tweets": [strings]}}""")
        bad = verify(d["tweets"], source)
        send_draft(st, hdr("deals", x.get("company", "")), d["tweets"], x["url"], bad, source, "Free deal", force=force, kind="deals", queue=not force)
    if unverified and (force or not ok): tg(hdr("deals", "not drafted") + "\nFound but could NOT confirm on an official page, so I did not draft them: " + "; ".join(f"{u.get('company')}: {str(u.get('offer'))[:60]}" for u in unverified[:4]), force=force)
    if force and not ok and not unverified: tg("No new free offers found right now.", force=True)

def free_tools(st, theme=None, force=False):
    """Roundup of AI tools with a real free tier. Each tool's official page must load and mention 'free' before it is listed."""
    use_style(st, "freetools")
    if not force and (MUTE or posts_left(st) <= 0): return
    i = st.get("ft_i", 0); auto = theme is None; theme = theme or FREE_TOOL_THEMES[i % len(FREE_TOOL_THEMES)]
    if auto: st["ft_i"] = i + 1
    txt = gemini_search(f"Using Google Search, list AI tools for {theme} that have a genuinely free tier or free credits today. For each give the tool name, what it does, what the free tier includes (limits) and the official URL.")
    o = gemini(f"""Extract JSON {{"tools": [{{"name": "", "what": "", "free_limit": "", "url": ""}}]}}. Only tools whose URL is present in the text.\nTEXT:\n{txt[:7000]}""", tier="fast")
    good = []
    for t in o.get("tools", [])[:20]:
        if not t.get("url") or t["url"] not in txt: continue
        try:
            r = requests.get(t["url"], headers=UA, timeout=15); okp = r.status_code < 400 and "free" in r.text.lower()
        except Exception: okp = False
        if okp: good.append(t)
    good = good[:15]
    if len(good) < 6:
        if force: tg(f"Only {len(good)} tools for '{theme}' passed the check (page loads and mentions free), not enough for a roundup.", force=True)
        return
    source = json.dumps(good)
    d = gemini(f"""{STYLE}\nWrite ONE roundup post: '{len(good)} free AI tools for {theme}'. Hook line, then a numbered list '01 Name → what it does (free: limit)' each followed by its official URL,
a short note that free limits can change, and a closing line. Use ONLY these checked tools: {source}\nReturn JSON {{"text": ""}}""")
    bad = verify([d.get("text", "")], source + " " + txt[:3000])
    send_draft(st, hdr("freetools", f"{theme} ({len(good)} tools)"), [d.get("text", "")], "Check each tool's free limits before you post: they change.", bad, source, "Free tools",
               force=force, kind="freetools", queue=not force)

def free_tools_weekly(st):
    n = now()
    if n.weekday() != 3 or n.hour < 11 or st.get("last_ft") == day_key(st): return
    st["last_ft"] = day_key(st); free_tools(st)

# ---------------- model discovery (so retired or renamed models never cause 404s) ----------------
EXCL = ["image", "tts", "live", "audio", "embedding", "computer", "robotics", "native", "transcribe", "translate", "aqa", "imagen", "veo", "omni", "learnlm", "gemma",
        "research", "antigravity", "lyria", "genie", "nano", "decision"]

def refresh_models(st):
    """Ask Google which models this key can really use (once a day) and remember them."""
    c = st.get("avail", {})
    if c.get("names") and c.get("t") and now() - dt.datetime.fromisoformat(c["t"]) < dt.timedelta(days=1): return
    names, tok = [], None
    for _ in range(4):
        params = {"pageSize": 200}
        if tok: params["pageToken"] = tok
        r = requests.get(GBASE + "/v1beta/models", params=params, headers={"x-goog-api-key": GKEYS[0]}, timeout=30); r.raise_for_status(); j = r.json()
        names += [m["name"].split("/")[-1] for m in j.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
        tok = j.get("nextPageToken")
        if not tok: break
    if names: st["avail"] = {"t": now().isoformat(), "names": names}

def apply_models(st):
    global FAST, BEST, SEARCH_MODELS, IMAGE_MODELS, MODEL
    names = st.get("avail", {}).get("names", [])
    if not names: return
    have = set(names)
    def ver(n):
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", n); return float(m.group(1)) if m else 0.0
    text = [n for n in names if n.startswith("gemini-") and not any(x in n for x in EXCL)]
    lite = sorted([n for n in text if "lite" in n], key=ver, reverse=True)
    flash = sorted([n for n in text if "flash" in n and "lite" not in n], key=ver, reverse=True)
    img = sorted([n for n in names if n.startswith("gemini-") and "image" in n], key=ver, reverse=True)
    def pick(var, auto, current):
        if os.environ.get(var): return [m for m in current if m in have] or auto or current      # your own list wins, minus models that do not exist
        return auto or [m for m in current if m in have] or current
    FAST = pick("GEMINI_MODEL", lite[:4], FAST); BEST = pick("GEMINI_BEST_MODEL", flash[:4], BEST)
    SEARCH_MODELS = pick("GEMINI_SEARCH_MODEL", (flash + lite)[:6], SEARCH_MODELS); IMAGE_MODELS = pick("GEMINI_IMAGE_MODEL", img[:3], IMAGE_MODELS)
    MODEL = FAST[0]

def discover_models(st):
    try: refresh_models(st)
    finally: apply_models(st)

# ---------------- brand-new chart look every time ----------------
def _hsv(h, s, v):
    r, g, b = colorsys.hsv_to_rgb(h % 1, max(0, min(1, s)), max(0, min(1, v))); return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))

def _lum(hexc):
    r, g, b = [int(hexc[i:i + 2], 16) / 255 for i in (1, 3, 5)]; return 0.2126 * r + 0.7152 * g + 0.0722 * b

def random_chart_style(st=None):
    """Invents a new design for every chart: random palette, layout, font, grid, hatch and background shapes. Recent designs are never repeated."""
    seen = st.setdefault("chart_sigs", []) if st is not None else []
    S = None
    for _ in range(40):
        mode = random.choice(["dark", "light", "tinted", "dark", "light"]); h = random.random()
        off = {"analogous": .08, "complementary": .5, "triadic": .33, "mono": 0}[random.choice(["analogous", "complementary", "triadic", "mono"])]
        bg = _hsv(h, random.uniform(.2, .65), random.uniform(.07, .2)) if mode == "dark" else _hsv(h, random.uniform(.02, .14), random.uniform(.94, .99)) if mode == "light" else _hsv(h, random.uniform(.25, .5), random.uniform(.55, .85))
        fg = "#f4f4f5" if _lum(bg) < .5 else "#18181b"
        hi = _hsv(h + off, random.uniform(.55, .95), random.uniform(.75, 1) if mode != "light" else random.uniform(.45, .8))
        base = _hsv(h + off / 2, random.uniform(.25, .6), random.uniform(.6, .92) if mode != "light" else random.uniform(.5, .8))
        if abs(_lum(base) - _lum(bg)) < .22 or abs(_lum(hi) - _lum(bg)) < .25: continue
        S = {"kind": random.choice(["bar", "hbar", "lollipop", "dot", "bar", "hbar"]), "bg": bg, "fg": fg, "bar": base, "hi": hi,
             "font": random.choice(["DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono"]), "grid": random.choice([None, "-", "--", ":"]), "spines": random.choice([True, False]),
             "hatch": random.choice([None, None, None, "//", "..", "xx"]), "width": random.uniform(.5, .85), "title_loc": random.choice(["left", "center"]),
             "blobs": random.randint(0, 6), "labels": random.choice(["out", "in"]), "aspect": random.choice([(8, 4.5), (8, 5), (7, 5)])}
        sig = f"{S['kind']}|{S['bg']}|{S['bar']}|{S['font']}|{S['grid']}|{S['hatch']}"
        if sig not in seen: seen.append(sig); del seen[:-40]; return S
    return S or {"kind": "bar", "bg": "#0b1220", "fg": "#f4f4f5", "bar": "#60a5fa", "hi": "#f59e0b", "font": "DejaVu Sans", "grid": None, "spines": False, "hatch": None,
                 "width": .65, "title_loc": "left", "blobs": 0, "labels": "out", "aspect": (8, 4.5)}

def make_chart(comp, source, path="chart.png", style=None, topic=None):
    try:
        ent = [e for e in comp["entries"] if str(e.get("score", "")).replace(".", "", 1).isdigit()]
        if len(ent) < 3: return None
        blob = source.replace(",", "")
        if any(str(e["score"]) not in blob for e in ent): return None
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Circle
        S = style or random_chart_style(None)
        ent.sort(key=lambda e: -float(e["score"]))
        names = [str(e["name"]) for e in ent]; vals = [float(e["score"]) for e in ent]; labs = [str(e["score"]) for e in ent]; n = len(ent)
        key = (topic or "").split()[0].lower() if topic else ""
        cols = [S["hi"] if (key and key in nm.lower()) else S["bar"] for nm in names]
        if not key or S["hi"] not in cols: cols[0] = S["hi"]            # highlight the new model, or the leader
        plt.rcParams["font.family"] = S["font"]
        fig, ax = plt.subplots(figsize=S["aspect"], facecolor=S["bg"]); ax.set_facecolor(S["bg"])
        if S["blobs"]:
            bax = fig.add_axes([0, 0, 1, 1], zorder=-1); bax.axis("off"); bax.set_xlim(0, 1); bax.set_ylim(0, 1)
            for _ in range(S["blobs"]): bax.add_patch(Circle((random.random(), random.random()), random.uniform(.05, .3), color=S["hi"], alpha=random.uniform(.05, .14), lw=0))
        top = max(vals) * 1.18; k = S["kind"]
        if k == "bar":
            bars = ax.bar(names, vals, width=S["width"], color=cols, hatch=S["hatch"], edgecolor=S["bg"]); ax.set_ylim(0, top); ax.tick_params(axis="x", labelrotation=25)
            for b, lb in zip(bars, labs):
                inside = S["labels"] == "in"
                ax.text(b.get_x() + b.get_width() / 2, b.get_height() * (.97 if inside else 1.01), lb, ha="center", va="top" if inside else "bottom", color=S["bg"] if inside else S["fg"], fontsize=10, fontweight="bold")
        elif k == "hbar":
            bars = ax.barh(names[::-1], vals[::-1], height=S["width"], color=cols[::-1], hatch=S["hatch"], edgecolor=S["bg"]); ax.set_xlim(0, top)
            for b, lb in zip(bars, labs[::-1]): ax.text(b.get_width() * 1.01, b.get_y() + b.get_height() / 2, lb, va="center", color=S["fg"], fontsize=10, fontweight="bold")
        elif k == "lollipop":
            ax.vlines(range(n), 0, vals, color=cols, lw=3); ax.scatter(range(n), vals, s=260, color=cols, zorder=3); ax.set_xticks(range(n)); ax.set_xticklabels(names, rotation=25); ax.set_ylim(0, top)
            for i, (v, lb) in enumerate(zip(vals, labs)): ax.text(i, v + top * .055, lb, ha="center", color=S["fg"], fontsize=10, fontweight="bold")
        else:
            ys = list(range(n))[::-1]; ax.hlines(ys, 0, vals, color=cols, lw=3); ax.scatter(vals, ys, s=260, color=cols, zorder=3); ax.set_yticks(ys); ax.set_yticklabels(names); ax.set_xlim(0, top)
            for y, v, lb in zip(ys, vals, labs): ax.text(v + top * .02, y, lb, va="center", color=S["fg"], fontsize=10, fontweight="bold")
        ax.tick_params(colors=S["fg"])
        for sp in ax.spines.values(): sp.set_visible(S["spines"]); sp.set_color(S["fg"])
        if S["grid"]: ax.grid(True, linestyle=S["grid"], color=S["fg"], alpha=.18); ax.set_axisbelow(True)
        ax.set_title(comp.get("metric", ""), color=S["fg"], loc=S["title_loc"], fontweight="bold")
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore"); fig.tight_layout()
        fig.savefig(path, dpi=150, facecolor=S["bg"]); plt.close(fig); return path
    except Exception: return None

# ---------------- Telegram copy blocks ----------------
def _html_body(text):
    import html as _h
    if text.count("⟦T⟧") > text.count("⟦/T⟧"): text += "⟦/T⟧"
    parts = re.split(r"⟦T⟧(.*?)⟦/T⟧", text, flags=re.S)
    return "".join(f"<pre>{_h.escape(p.strip(), quote=False)}</pre>" if i % 2 else _h.escape(p, quote=False) for i, p in enumerate(parts))

# ---------------- picks you can reply to ("draft 1/2/3"), plain-text cleanup ----------------
def clean_md(text):
    """Telegram shows markdown stars literally, so remove them."""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "", flags=re.S)
    t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", t)
    t = re.sub(r"^\s*[*-]\s+", "• ", t, flags=re.M)
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.M)
    return t.replace("`", "")

def recommend(st, force=False):
    """Top 3 verified items of the last 12 hours, saved so that replying 'draft 1' really drafts that item."""
    items = t_get_recent_news(st, 12)
    if not items:
        if force: tg("No verified news in the last 12 hours yet.", force=True)
        return
    o = gemini(f"""Pick the 3 best items for the user's X account from this verified news. Return JSON {{"picks": [{{"i": item number, "why": "one line on why it will land", "angle": "a suggested angle"}}]}}.
ITEMS: {json.dumps([{'i': k, 'title': x['title'], 'category': x['category'], 'facts': x['facts'][:3]} for k, x in enumerate(items)])[:6000]}""", tier="fast")
    picks = []
    for p in o.get("picks", [])[:3]:
        try: x = items[int(p["i"])]; picks.append({"title": x["title"], "url": x["url"], "category": x["category"], "why": str(p.get("why", "")), "angle": str(p.get("angle", ""))})
        except Exception: continue
    if not picks:
        if force: tg("I couldn't pick anything worth drafting right now.", force=True)
        return
    st["picks"] = picks; st["picks_t"] = now().isoformat()
    tg(hdr("picks") + "\nVerified items from the last 12 hours. Reply 'draft 1', 'draft 2', 'draft 3' (or 'draft all'). Add an angle if you like, e.g. 'draft 2 funny'.\n\n" +
       "\n\n".join(f"{i+1}. {p['title']}\nWhy it lands: {p['why']}\nAngle: {p['angle']}\n🔗 {p['url']}" for i, p in enumerate(picks)), force=force)

PICK_RE = re.compile(r"^\s*(?:please\s+)?draft\s*(?:#|number\s*)?(all|[1-9](?:\s*[/,&]\s*[1-9])*)\b(.*)$", re.I | re.S)

def draft_pick(st, which, angle=""):
    picks = st.get("picks", [])
    if not picks: tg("I don't have picks to draft from yet. Tap 🧠 Top picks first.", force=True); return
    nums_ = list(range(1, len(picks) + 1)) if which.lower() == "all" else sorted({int(x) for x in re.findall(r"[1-9]", which)})
    for n in nums_:
        if not 1 <= n <= len(picks): tg(f"Pick a number from 1 to {len(picks)}.", force=True); continue
        p = picks[n - 1]; use_style(st, "news")
        try: text = page_text(p["url"])
        except Exception: text = ""
        facts = next((x["facts"] for x in st.get("month_log", []) if x["url"] == p["url"]), [])
        source = f"{p['title']} {' '.join(facts)} {text}"
        d = gemini(f"""{STYLE}\nWrite ONE X post (or a short thread) about this verified news. {('Angle requested by the user: ' + angle) if angle.strip() else ('Suggested angle: ' + p.get('angle', ''))}
Use ONLY facts in SOURCE; never add numbers, names or dates that are not there.\nSOURCE: {source[:7000]}\nReturn JSON {{"tweets": [strings]}}""")
        bad = verify(d["tweets"], source)
        send_draft(st, hdr("news", f"your pick {n} · {p['category']}"), d["tweets"], p["url"], bad, source, "News", force=True, kind="news", queue=False, count=False)

# ---------------- tags (verified official accounts) and source advice ----------------
HANDLE_RE = re.compile(r"(?:twitter|x)\.com/([A-Za-z0-9_]{1,15})(?=[/?\"'\s<>)]|$)", re.I)
SKIP_H = {"share", "intent", "home", "search", "hashtag", "i", "explore", "settings", "login", "compose", "messages", "notifications", "tos", "privacy", "about", "download", "status", "twitter", "x", "en"}
TAG_CATS = {"News", "Rumor watch", "Free deal", "Release preview", "Release roundup", "Security"}

def page_handles(url):
    try: r = requests.get(url, headers=UA, timeout=12)
    except Exception: return set()
    return {h for h in HANDLE_RE.findall(r.text[:300000]) if h.lower() not in SKIP_H}

def user_info(handle):
    try:
        u = (requests.get(f"https://api.fxtwitter.com/{handle}", headers=UA, timeout=12).json() or {}).get("user") or {}
        if not u: return None
        ver = u.get("verification") or {}
        return {"handle": u.get("screen_name") or handle, "name": u.get("name", ""), "bio": (u.get("description") or "")[:200],
                "followers": u.get("followers") or u.get("followers_count") or 0, "verified": bool(ver.get("verified") or u.get("verified"))}
    except Exception: return None

def verify_handle(entity, role, handle):
    info = user_info(handle)
    if not info: return None
    j = gemini(f"""Is this X account the OFFICIAL account of "{entity}" ({role})? Fan accounts, parody, news aggregators and impostors are NOT official. Return JSON {{"official": true}} or {{"official": false}}.
ACCOUNT: {json.dumps(info)}""", tier="fast")
    return info if j.get("official") else None

def find_tags(st, text, urls, deep=False):
    """Official accounts worth tagging (affected company, source agency or outlet, researcher). Every handle must really appear in a source page or search result and pass an official-account check."""
    if not cv("tags_on", 1): return []
    ents = gemini(f"""List organizations or people clearly named in this text that are worth tagging in an X post (the affected company, the source agency or outlet, the researcher who disclosed it). Max 3.
Return JSON {{"entities": [{{"name": "", "role": ""}}]}}.\nTEXT:\n{text[:3500]}""", tier="fast").get("entities", [])[:3]
    cache = st.setdefault("handles", {}); out = []; need = []
    pos_cut = (now() - dt.timedelta(days=45)).isoformat(); neg_cut = (now() - dt.timedelta(days=7)).isoformat()
    for e in ents:
        k = str(e.get("name", "")).lower().strip()
        if not k: continue
        c = cache.get(k)
        if c and c["t"] >= (pos_cut if c.get("handle") else neg_cut):
            if c.get("handle"): out.append({**c, "entity": e["name"], "role": e.get("role", "")})
        else: need.append(e)
    if need and time_left() > 50:
        cands = set()
        for u in urls[:2]: cands |= page_handles(u)
        txt = ""
        try: txt = gemini_search("What are the official X (Twitter) account handles of: " + ", ".join(e["name"] for e in need) + "? Give each as @handle.")
        except Exception: pass
        low = txt.lower()
        mp = gemini(f"""Match each entity to its OFFICIAL X handle using only handles that appear in HANDLES or in TEXT. Return JSON {{"matches": [{{"name": "", "handle": ""}}]}}; leave out entities you are not sure about.
ENTITIES: {json.dumps(need)}\nHANDLES: {sorted(cands)[:60]}\nTEXT:\n{txt[:3000]}""", tier="fast").get("matches", [])
        for m in mp:
            h = str(m.get("handle", "")).lstrip("@"); name = str(m.get("name", ""))
            if not h or not (h in cands or h.lower() in low): continue                 # the handle must really appear in the evidence
            role = next((e.get("role", "") for e in need if e.get("name") == name), "")
            info = verify_handle(name, role, h)
            if info:
                cache[name.lower().strip()] = {"handle": info["handle"], "followers": info["followers"], "verified": info["verified"], "t": now().isoformat()}
                out.append({**cache[name.lower().strip()], "entity": name, "role": role})
        for e in need: cache.setdefault(str(e.get("name", "")).lower().strip(), {"handle": "", "t": now().isoformat()})
    if deep and out and time_left() > 50:                                                # people already talking about it
        try:
            ps = weir_posts(weir(st, "/v1/x/search", {"query": out[0]["entity"], "minLikes": 50, "language": "en", "limit": 6}, cap=SCAN_CAP))
            for p in ps[:4]:
                h = p["text"].split(":")[0].lstrip("@"); info = user_info(h)
                if info and info["followers"] >= 5000 and h.lower() not in {o["handle"].lower() for o in out}:
                    out.append({"handle": info["handle"], "entity": info["name"], "role": "already posting about it", "followers": info["followers"]})
                    if len(out) >= 4: break
        except Exception: pass
    return out[:4]

def tag_text(t, tags, limit):
    """Fallback tagger: put '(@handle)' right after the first mention of the entity, otherwise 'cc @handle' at the end, if it still fits."""
    out = t
    for g in tags:
        h = "@" + g["handle"]
        if h.lower() in out.lower(): continue
        ent = str(g.get("entity", ""))
        if ent and ent.lower() in out.lower():
            i = out.lower().index(ent.lower()) + len(ent); cand = out[:i] + f" ({h})" + out[i:]
        else: cand = out + f" cc {h}"
        if len(cand) <= limit: out = cand
    return out

def tags_for(st, tweets, source, urls, deep=False):
    """Returns (tag line, tweets with the verified @mentions already written into them). The untagged text stays available as an alternative."""
    try: tags = find_tags(st, " ".join(tweets) + " " + source[:2500], urls, deep)
    except Exception: return "", []
    if not tags: return "🏷 TAGS: no verified official accounts found, so nobody is tagged", []
    handles = [t["handle"] for t in tags][:3]; tagged = []
    limits = [max(280, len(t) + 25) for t in tweets]
    try:
        o = gemini(f"""Rewrite each post so it tags these verified accounts naturally, as part of the sentence (for example "CISA (@CISAgov) says ..." or "via @handle"), not as a pile at the end: {handles}. Tag each account at most once, only where it is clearly relevant to that post.
Keep every fact, number and the meaning unchanged, keep a neutral tone (never blame anyone), add no new claims, and keep each post within its length limit: {limits}.
POSTS: {json.dumps(tweets)}\nReturn JSON {{"tweets": [strings]}}""", tier="fast")
        cand = o.get("tweets", [])
        if len(cand) == len(tweets) and not verify(cand, " ".join(tweets) + " " + " ".join("@" + h for h in handles)) and all(len(c) <= l for c, l in zip(cand, limits)): tagged = cand
    except Exception: pass
    if not tagged:                                                   # the AI rewrite failed or broke a rule: tag with simple rules instead
        tagged = [tag_text(t, [g for g in tags[:3]], limits[i]) if i == 0 else t for i, t in enumerate(tweets)]
    if tagged == tweets: return "🏷 TAGS: " + ", ".join(f"@{h}" for h in handles) + " are relevant, but the post has no room for them, so nobody is tagged in the text", []
    line = "🏷 TAGGED IN THE DRAFT (verified accounts, delete any you don't want): " + " · ".join(f"@{t['handle']} ({t.get('entity')}, {t.get('role')})" for t in tags[:3])
    return line, tagged

def source_line(category, urls, st):
    urls = [u.rstrip(".,)") for u in dict.fromkeys(urls or []) if u.startswith("http")]
    if category in ("Repo roundup", "Free tools"): return "🔗 SOURCES: not needed (the links are already in the post)"
    if category == "Free deal": return "🔗 SOURCES: INCLUDE the official offer link (it is in the post). Never use referral links."
    off = official_domains(st) | {"cisa.gov", "nvd.nist.gov"}
    primary = next((u for u in urls if urlparse(u).netloc.replace("www.", "") in off or urlparse(u).netloc.endswith(".gov")), urls[0] if urls else "")
    if not primary: return "🔗 SOURCES: none to add"
    if category == "Rumor watch": return f"🔗 SOURCES: INCLUDE who reported it and this link: {primary}"
    return f"🔗 SOURCES: INCLUDE the main link: {primary}\n(put it at the end of the post or in your first reply; the other links below are optional)"

# ---------------- run diagnostics ----------------
def ago(iso):
    try: m = int((now() - dt.datetime.fromisoformat(iso)).total_seconds() // 60)
    except Exception: return "unknown"
    return f"{m} min" if m < 120 else f"{m // 60}h {m % 60}m"

def quiet_report(st):
    lines = [st.get(k) for k in ("diag_check", "diag_digest", "scan_note", "web_note", "sec_note") if st.get(k)]
    tg("📡 Quiet check-in: nothing new worth sending " + (f"since {ago(st['last_sent'])} ago" if st.get("last_sent") else "yet") + ".\nWhat I checked:\n" + "\n".join("• " + l[:220] for l in lines[:5]) +
       "\n(/status shows when I last ran and what is queued)")

# ---------------- agent ----------------
AGENT_SYS = """You are the user's AI-news editor for his personal X account. You only RECOMMEND; the user decides and posts himself.
Rules: use tools for every fact; never state a fact, number, or tweet that no tool returned. Only official-source items from get_recent_news count as confirmed news.
search_x and search_web results are LEADS (unverified): always label them as leads. Never draft until the user confirms a pick (e.g. 'draft 2'), unless he directly asks for a draft.
You can change the bot's own settings with save_preference, add/remove_watch_account, add/remove_source and remove_preference, but ONLY when the user directly asks in his latest message (copy his exact words into user_said), then confirm what you changed. Preferences can never override the safety rules (facts only from sources, no invented numbers, no auto-posting). You can also learn an X account's writing style (add_style_account) and manage Reddit sources (add/remove_subreddit), under the same rule. You can also change numeric settings (set_setting) and add recurring custom sections (add_section) the user describes in plain words. For anything the tools cannot do, say the user must ask Claude to add a new feature. Plain human tone, no hashtags. Never name AI models from your own memory (it is outdated): call get_current_models for names, or say "the latest flagship from <lab>". Keep replies short enough for a phone screen. When recommending, rank the best 3 with one line of why each will land and a suggested angle, then end with: Reply 'draft 1/2/3' to continue."""
TOOLS = [{"function_declarations": [
 {"name": "get_recent_news", "description": "Verified news items the bot found on official sources (title, url, category, facts).",
  "parameters": {"type": "object", "properties": {"hours": {"type": "integer"}, "category": {"type": "string"}}}},
 {"name": "search_x", "description": "Search recent X posts on a topic (costs credits; use sparingly). Results are unverified LEADS, not confirmed news.",
  "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
 {"name": "search_web", "description": "Google search for background or to check a claim. Unverified leads only.",
  "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
 {"name": "read_page", "description": "Read the text of a web page URL.",
  "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
 {"name": "draft_post", "description": "Draft X post(s) from source URLs. Code verifies numbers and model names against the sources and reports anything unverified.",
  "parameters": {"type": "object", "properties": {"urls": {"type": "array", "items": {"type": "string"}}, "angle": {"type": "string"}}, "required": ["urls"]}},
 {"name": "save_preference", "description": "Save a standing preference about what/how to draft (tweet types, topics, tone, things to ignore). Only when the user explicitly asks in his latest message.", "parameters": {"type": "object", "properties": {"rule": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["rule","user_said"]}},
 {"name": "add_style_account", "description": "Learn the writing style (patterns only) of an X account and refresh it weekly. Only when the user asks.", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["handle", "user_said"]}},
 {"name": "remove_style_account", "description": "Stop learning an X account's style. Only when the user asks.", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["handle", "user_said"]}},
 {"name": "add_subreddit", "description": "Add a subreddit to the web research scan. Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["name", "user_said"]}},
 {"name": "remove_subreddit", "description": "Remove a subreddit from the web research scan. Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["name", "user_said"]}},
 {"name": "set_setting", "description": "Change a bot setting: daily_max, daily_min, digest_hours, scan_hours, web_hours, tz_offset, ideas_hour_utc, release_hour_utc, bundle_hour_utc, catchup_hour_utc, sleep_start_utc, sleep_end_utc. Only when the user asks.", "parameters": {"type": "object", "properties": {"key": {"type": "string"}, "value": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["key","value","user_said"]}},
 {"name": "add_section", "description": "Add a custom recurring content section the user describes (name, instructions, every daily/weekly/monthly, hour_utc). Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "instructions": {"type": "string"}, "every": {"type": "string"}, "hour_utc": {"type": "integer"}, "user_said": {"type": "string"}}, "required": ["name","instructions","every","user_said"]}},
 {"name": "remove_section", "description": "Remove a custom section by name. Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["name","user_said"]}},
 {"name": "draft_repo_roundup", "description": "Draft a GitHub repo roundup post (numbered list of real repos) on a theme and send it to the user. Use when the user asks for one.", "parameters": {"type": "object", "properties": {"theme": {"type": "string"}}, "required": []}},
 {"name": "draft_article", "description": "Draft a detailed article on a topic and send it as a file. Use when the user asks for one.", "parameters": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": []}},
 {"name": "set_style_sections", "description": "Tie a saved style (by number) to the sections it should be used for: news, web, quote, takes, repo, article, comparison, general. Empty list = all sections. Only when the user asks.", "parameters": {"type": "object", "properties": {"index": {"type": "integer"}, "sections": {"type": "array", "items": {"type": "string"}}, "user_said": {"type": "string"}}, "required": ["index", "sections", "user_said"]}},
 {"name": "set_post_slots", "description": "Set the daily posting windows (hours 0-23 in the USER'S LOCAL time) for weekdays and/or weekends. Only when the user asks.", "parameters": {"type": "object", "properties": {"weekday_hours": {"type": "array", "items": {"type": "integer"}}, "weekend_hours": {"type": "array", "items": {"type": "integer"}}, "user_said": {"type": "string"}}, "required": ["user_said"]}},
 {"name": "learn_best_times", "description": "Learn the best posting hours from the user's own recent X posts (needs his handle; costs Weir credits). Only when the user asks.", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["handle", "user_said"]}},
 {"name": "toggle_web_source", "description": "Turn a web research source on or off: Hacker News, Reddit, GitHub, Hugging Face, Web search. Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "enabled": {"type": "boolean"}, "user_said": {"type": "string"}}, "required": ["name", "enabled", "user_said"]}},
 {"name": "generate_image", "description": "Generate an image from a text prompt with a Gemini image model and send it to the user. Use when the user asks for an image.", "parameters": {"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]}},
 {"name": "get_current_models", "description": "The current latest AI model names (refreshed every few days). Use these instead of model names from memory.", "parameters": {"type": "object", "properties": {}}},
 {"name": "remove_style", "description": "Remove a saved writing style by number (1-based). Only when the user asks.", "parameters": {"type": "object", "properties": {"index": {"type": "integer"}, "user_said": {"type": "string"}}, "required": ["index", "user_said"]}},
 {"name": "list_settings", "description": "Show saved preferences, the X watchlist and the news sources.", "parameters": {"type": "object", "properties": {}, "required": []}},
 {"name": "remove_preference", "description": "Remove a saved preference by its number (1-based). Only when the user asks.", "parameters": {"type": "object", "properties": {"index": {"type": "integer"}, "user_said": {"type": "string"}}, "required": ["index","user_said"]}},
 {"name": "add_watch_account", "description": "Add an X account to the watchlist. Only when the user asks.", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["handle","user_said"]}},
 {"name": "remove_watch_account", "description": "Remove an X account from the watchlist. Only when the user asks.", "parameters": {"type": "object", "properties": {"handle": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["handle","user_said"]}},
 {"name": "add_source", "description": "Add an official news source by URL (RSS or blog/news page). Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "url": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["url","user_said"]}},
 {"name": "remove_source", "description": "Remove a news source by name. Only when the user asks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "user_said": {"type": "string"}}, "required": ["name","user_said"]}},
 {"name": "quote_options", "description": "4 quote-tweet options for a post's text.",
  "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]}]

def t_get_recent_news(st, hours=24, category=""):
    items = recent(st, int(hours or 24))
    if category: items = [x for x in items if category.lower() in x["category"].lower()]
    return items[-25:]

def t_search_x(st, query, limit=10):
    page = weir(st, "/v1/x/search", {"query": query, "language": "en", "limit": min(int(limit or 10), 15)}, cap=AGENT_CAP)
    return {"label": "LEADS: unverified X posts, not confirmed news",
            "posts": [{"text": p["text"], "likes": p["likes"], "url": p["url"]} for p in weir_posts(page)]}

def t_draft_post(urls, angle=""):
    texts = []
    for u in urls[:4]:
        try: texts.append((u, page_text(u)))
        except Exception as e: return {"error": f"could not read {u}: {e}"}
    source = " ".join(t for _, t in texts)
    srcs = "\n".join(f"- {u}\n  text: {t[:3500]}" for u, t in texts)
    prompt = f"{STYLE}\nAngle: {angle}\nWrite ONE X post (or short thread) from:\n{srcs}\nReturn JSON: {{\"tweets\": [strings]}}"
    tweets = gemini(prompt)["tweets"]; bad = verify(tweets, source)
    if bad:
        tweets = gemini(prompt + f"\nLast draft used values not in the source: {bad}. Rewrite without them.")["tweets"]; bad = verify(tweets, source)
    return {"tweets": tweets, "unverified": bad, "sources": urls}

def t_quote_options(text):
    return gemini(f"""Quote-tweet options in the user's voice for this X post: {text}
4 options: funny, informative add-on, context-first take then question, short reaction. No hashtags, <=280 chars, no invented facts.
Return JSON: {{"options": [{{"style": "", "text": ""}}]}}""")

CURRENT_MSG = ""
def _said(q): return bool(q) and q.strip().lower() in CURRENT_MSG.lower()
NOT_SAID = {"error": "Only change settings when the user explicitly asked in this message. Put his exact words in user_said."}

def t_save_pref(st, rule, user_said):
    if not _said(user_said): return NOT_SAID
    p = st.setdefault("prefs", []); rule = (rule or "").strip()[:300]
    if not rule: return {"error": "empty rule"}
    if rule in p: return {"ok": "already saved", "preferences": p}
    if len(p) >= 20: return {"error": "20 preferences max. Remove one first."}
    p.append(rule); return {"ok": "saved", "preferences": p}

def t_remove_style(st, index, user_said):
    if not _said(user_said): return NOT_SAID
    x = st.get("styles", [])
    if not 1 <= int(index) <= len(x): return {"error": "no such style number"}
    return {"ok": "removed", "removed": x.pop(int(index) - 1)["label"]}

def t_list_prefs(st):
    return {"styles": [a["label"] for a in st.get("styles", [])], "sections": [s["name"] for s in st.get("sections", [])], "settings": st.get("cfg", {}), "style_accounts": st.get("style_accounts", []), "subreddits": web_cfg(st)["subreddits"], "preferences": st.get("prefs", []), "watchlist": all_watch(st), "sources": [x["name"] for x in all_sources(st)]}

def t_remove_pref(st, index, user_said):
    if not _said(user_said): return NOT_SAID
    p = st.get("prefs", [])
    if not 1 <= int(index) <= len(p): return {"error": "no such preference number"}
    gone = p.pop(int(index) - 1); return {"ok": "removed", "removed": gone, "preferences": p}

def t_add_watch(st, handle, user_said):
    if not _said(user_said): return NOT_SAID
    h = (handle or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", h): return {"error": "invalid X handle"}
    st["watch_removed"] = [x for x in st.get("watch_removed", []) if x.lower() != h.lower()]
    if h.lower() not in {x.lower() for x in all_watch(st)}: st.setdefault("watch_extra", []).append(h)
    return {"ok": "watching", "watchlist": all_watch(st)}

def t_remove_watch(st, handle, user_said):
    if not _said(user_said): return NOT_SAID
    h = (handle or "").strip().lstrip("@")
    st["watch_extra"] = [x for x in st.get("watch_extra", []) if x.lower() != h.lower()]
    st.setdefault("watch_removed", []).append(h)
    return {"ok": "removed", "watchlist": all_watch(st)}

def t_add_source(st, name, url, user_said):
    if not _said(user_said): return NOT_SAID
    if not (url or "").startswith("https://"): return {"error": "URL must start with https://"}
    name = (name or urlparse(url).netloc).strip()[:40]; src = None
    try:
        if feed_items(url): src = {"name": name, "type": "rss", "url": url}
    except Exception: pass
    if not src:
        try:
            r = requests.get(url, headers=UA, timeout=25); r.raise_for_status()
            feed = discover_feed({"url": url}, r.text)
            if feed and feed_items(feed): src = {"name": name, "type": "rss", "url": feed}
            else:
                prefix = urlparse(url).path or "/"
                if scrape_links({"url": url, "link_prefix": prefix}, r.text): src = {"name": name, "type": "page", "url": url, "link_prefix": prefix}
        except Exception: pass
    if not src: return {"error": "couldn't find any posts at that URL. Try the site's blog/news page or its RSS link."}
    st["sources_removed"] = [x for x in st.get("sources_removed", []) if x.lower() != name.lower()]
    st["sources_extra"] = [x for x in st.get("sources_extra", []) if x["name"].lower() != name.lower()] + [src]
    return {"ok": "added (existing posts are skipped on its first run)", "source": src}

def t_remove_source(st, name, user_said):
    if not _said(user_said): return NOT_SAID
    st["sources_extra"] = [x for x in st.get("sources_extra", []) if x["name"].lower() != (name or "").lower()]
    st.setdefault("sources_removed", []).append(name)
    return {"ok": "removed", "sources": [x["name"] for x in all_sources(st)]}

def run_tool(st, name, a):
    if name == "save_preference": return t_save_pref(st, a.get("rule"), a.get("user_said"))
    if name == "generate_image": return {"ok": "image sent to the user"} if image_cmd(st, a.get("prompt")) else {"error": "image generation is not available right now"}
    if name == "toggle_web_source": return t_toggle_web_source(st, a.get("name"), bool(a.get("enabled")), a.get("user_said"))
    if name == "get_current_models": return {"models": current_models(st)}
    if name == "set_post_slots": return t_set_post_slots(st, a.get("weekday_hours"), a.get("weekend_hours"), a.get("user_said"))
    if name == "learn_best_times": return t_learn_best_times(st, a.get("handle"), a.get("user_said"))
    if name == "set_style_sections": return t_set_style_sections(st, a.get("index", 0), a.get("sections", []), a.get("user_said"))
    if name == "set_setting": return t_set_setting(st, a.get("key"), a.get("value"), a.get("user_said"))
    if name == "add_section": return t_add_section(st, a.get("name"), a.get("instructions"), a.get("every"), a.get("hour_utc"), a.get("user_said"))
    if name == "remove_section": return t_remove_section(st, a.get("name"), a.get("user_said"))
    if name == "draft_repo_roundup":
        repo_roundup(st, a.get("theme") or None, force=True); return {"ok": "roundup sent to the user"}
    if name == "draft_article":
        article_draft(st, a.get("topic") or None, force=True); return {"ok": "article sent to the user as a file"}
    if name == "add_style_account": return t_add_style_account(st, a.get("handle"), a.get("user_said"))
    if name == "remove_style_account": return t_remove_style_account(st, a.get("handle"), a.get("user_said"))
    if name == "add_subreddit": return t_subreddit(st, a.get("name"), a.get("user_said"), True)
    if name == "remove_subreddit": return t_subreddit(st, a.get("name"), a.get("user_said"), False)
    if name == "remove_style": return t_remove_style(st, a.get("index", 0), a.get("user_said"))
    if name == "list_settings": return t_list_prefs(st)
    if name == "remove_preference": return t_remove_pref(st, a.get("index", 0), a.get("user_said"))
    if name == "add_watch_account": return t_add_watch(st, a.get("handle"), a.get("user_said"))
    if name == "remove_watch_account": return t_remove_watch(st, a.get("handle"), a.get("user_said"))
    if name == "add_source": return t_add_source(st, a.get("name"), a.get("url"), a.get("user_said"))
    if name == "remove_source": return t_remove_source(st, a.get("name"), a.get("user_said"))
    if name == "get_recent_news": return t_get_recent_news(st, a.get("hours", 24), a.get("category", ""))
    if name == "search_x": return t_search_x(st, a["query"], a.get("limit", 10))
    if name == "search_web": return gemini_search(a["query"])[:5000]
    if name == "read_page": return page_text(a["url"])
    if name == "draft_post": return t_draft_post(a.get("urls", []), a.get("angle", ""))
    if name == "quote_options": return t_quote_options(a["text"])
    return {"error": "unknown tool"}

def trim(res):
    s = json.dumps(res, default=str)
    return json.loads(s) if len(s) <= 6000 else {"truncated": s[:6000]}

def agent_run(st, user_text):
    use_style(st, "general")
    global CURRENT_MSG
    CURRENT_MSG = user_text
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    contents = [{"role": h["role"], "parts": [{"text": h["text"]}]} for h in st.get("chat", [])[-10:]]
    contents.append({"role": "user", "parts": [{"text": user_text}]})
    final = ""
    for _ in range(6):
        body = {"system_instruction": {"parts": [{"text": AGENT_SYS + prefs_extra(st) + styles_extra(st) + approved_extra(st)}]}, "contents": contents, "tools": TOOLS}
        r = gpost(url, json=body, timeout=120); r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not calls: final = "".join(p.get("text", "") for p in parts).strip(); break
        contents.append({"role": "model", "parts": parts}); resp = []
        for c in calls:
            try: res = run_tool(st, c["name"], c.get("args", {}))
            except Exception as e: res = {"error": str(e)[:300]}
            resp.append({"functionResponse": {"name": c["name"], "response": {"result": trim(res)}}})
        contents.append({"role": "user", "parts": resp})
    if not final: final = "I couldn't finish that. Try asking again in a simpler way."
    final = clean_md(final)
    st["chat"] = (st.get("chat", []) + [{"role": "user", "text": user_text}, {"role": "model", "text": final}])[-12:]
    st["stats"]["chats"] += 1
    return final


# ---------------- ideas, weekly, health ----------------
def ideas(st, force=False):
    use_style(st, "takes")
    n = now()
    if not force and (MUTE or n.hour != cv("ideas_hour_utc", IDEAS_HOUR_UTC) or st.get("last_ideas") == n.date().isoformat()): return
    st["last_ideas"] = n.date().isoformat()
    log = recent(st, 24)
    if not log:
        if force: tg("No verified news in the last 24h yet, so no ideas right now.", force=True)
        return
    trend = ""
    try:   # one cheap Weir search for trending comparison formats (about 10 credits/day)
        page = weir(st, "/v1/x/search", {"query": "same prompt comparison AI model vs", "minLikes": 200, "limit": 8, "language": "en"}, cap=SCAN_CAP)
        trend = "\n".join(p["text"][:220] for p in weir_posts(page))
    except Exception: pass
    out = gemini(f"""From today's verified AI news below, give ideas for an AI-focused X account. Only use these facts, invent no numbers or capabilities.
News: {json.dumps(log)[:6000]}
Return JSON: {{"try_this": [3 short project/content ideas (3D/animation demos, free tool tests, first-test posts)],
"takes": [3 tweet drafts that could spark replies: start with 1-2 sentences of real context from the news, THEN a question or opinion. Plain human tone, no hashtags]}}""")
    tg(hdr("ideas") + "\n\nTRY THIS:\n" + "\n".join(f"{i+1}. {x}" for i, x in enumerate(out["try_this"])) +
       "\n\nTAKES TO POST:\n" + "\n\n".join(f"{i+1}) {x}" for i, x in enumerate(out["takes"])), force=force)

def health(st, reset=False, force=False):
    f = [k for k, v in st["fail"].items() if v >= 6]; c = st.get("credits", {}); q = st.get("outbox", []); d = _daily(st)
    nxt = [h for h in slot_hours(st) if h > now().hour]; late = ""
    try:
        mins = (now() - dt.datetime.fromisoformat(st["last_run"])).total_seconds() / 60
        late = " ⚠️ runs are late: GitHub may be delaying my schedule (check the Actions tab)" if mins > 20 else ""
    except Exception: pass
    lines = ["📊 Bot health",
             f"Last run: {ago(st['last_run']) + ' ago' if st.get('last_run') else 'unknown'} (took {st.get('last_dur', '?')}s){late}",
             f"Mode: {'paused' if st.get('paused') else 'running'} | sleep window now: {'yes' if in_sleep() else 'no'}",
             f"Drafted today: {d['n']} (limit {cv('daily_max', DAILY_MAX)}, minimum {cv('daily_min', DAILY_MIN)}) | waiting for a posting window: {len(q)} | next window: {local_hours(nxt[:1], st) if nxt else 'tomorrow'}"]
    for k, label in (("diag_check", "Official sources"), ("diag_digest", "Last batch"), ("scan_note", "X leads"), ("web_note", "Web leads"), ("sec_note", "Security feeds")):
        if st.get(k): lines.append(f"{label}: {str(st[k])[:240]}")
    s_ = st["stats"]
    lines += [f"Totals since the last weekly report: drafts {s_['drafts']} (major {s_['majors']}), quote options {s_['quotes']}, agent chats {s_['chats']}",
              f"Failing sources: {', '.join(f) or 'none'}",
              f"Weir credits this month: {', '.join(f'key {i+1}: {u}/{WEIR_FREE}' for i, u in enumerate(c.get('used') or [0]))}",
              f"Gemini models in use: best {BEST[:2]}, fast {FAST[:2]}, search {SEARCH_MODELS[:2]}"]
    if st.get("skipped_jobs"): lines.append("Jobs skipped last run because time ran out: " + ", ".join(st["skipped_jobs"]))
    tg("\n".join(lines), force=force)
    if reset: st["stats"] = {"drafts": 0, "majors": 0, "quotes": 0, "chats": 0}; st.pop("scan_note", None)

def weekly(st):
    use_style(st, "news")
    n = now(); last = st.get("last_weekly")
    if MUTE or n.weekday() != WEEKLY_DAY or n.hour < WEEKLY_HOUR: return
    if last and n - dt.datetime.fromisoformat(last) < dt.timedelta(days=6): return
    st["last_weekly"] = n.isoformat()
    log = recent(st, 24 * 7)
    if log:
        src = json.dumps(log)
        out = gemini(f"""{STYLE}\nWrite a 'this week in AI' recap thread (3-5 tweets) from ONLY this verified list of the week's news:\n{src[:9000]}
Return JSON: {{"tweets": [strings]}}""")
        bad = verify(out["tweets"], src)
        tg(hdr("weekly") + "\n\n" + "\n\n".join(out["tweets"]) + (f"\n⚠️ Could not verify: {', '.join(bad)}" if bad else ""))
    health(st, reset=True)

# ---------------- video understanding ----------------
GBASE = "https://generativelanguage.googleapis.com"

def _video_json(prompt, file_part, key=None):
    body = {"contents": [{"parts": [file_part, {"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    if key:      # uploaded file: must be read with the same key (project) that uploaded it
        r = None
        for m in dict.fromkeys(BEST + FAST):
            try: r = requests.post(f"{GBASE}/v1beta/models/{m}:generateContent", headers={"x-goog-api-key": key}, json=body, timeout=240)
            except requests.RequestException: r = None; continue
            if r.status_code not in (429, 404) and r.status_code < 500: break
        if r is None: raise RuntimeError("video analysis failed: Gemini did not respond")
    else:
        r = gpost(f"{GBASE}/v1beta/models/{MODEL}:generateContent", json=body, timeout=300)
    r.raise_for_status()
    return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])

def gemini_video(prompt, data=None, mime="video/mp4", url=None):
    """Analyse a video: either raw bytes (uploaded via the Gemini Files API) or a public YouTube URL."""
    if url: return _video_json(prompt, {"file_data": {"file_uri": url}})
    h = {"x-goog-api-key": GKEYS[GIDX]}   # uploaded files belong to this key's project, so use the same key to read them
    r = requests.post(GBASE + "/upload/v1beta/files", headers={**h, "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                      "X-Goog-Upload-Header-Content-Length": str(len(data)), "X-Goog-Upload-Header-Content-Type": mime,
                      "Content-Type": "application/json"}, json={"file": {"display_name": "tg-video"}}, timeout=60)
    r.raise_for_status()
    r = requests.post(r.headers["x-goog-upload-url"], headers={"Content-Length": str(len(data)), "X-Goog-Upload-Offset": "0",
                      "X-Goog-Upload-Command": "upload, finalize"}, data=data, timeout=600)
    r.raise_for_status(); f = r.json()["file"]
    try:
        for _ in range(60):
            if f.get("state") == "ACTIVE": break
            if f.get("state") == "FAILED": raise RuntimeError("Gemini could not process that video")
            time.sleep(5); f = requests.get(f"{GBASE}/v1beta/{f['name']}", headers=h, timeout=30).json()
        else: raise RuntimeError("video is still processing, try a shorter clip")
        return _video_json(prompt, {"file_data": {"mime_type": mime, "file_uri": f["uri"]}}, GKEYS[GIDX])
    finally:
        try: requests.delete(f"{GBASE}/v1beta/{f['name']}", headers=h, timeout=20)
        except Exception: pass

YT_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)[\w\-]+[^\s]*")
FILE_RE = re.compile(r"https?://[^\s]+\.(?:mp4|mov|webm)(?:\?[^\s]*)?", re.I)

def analyze_video(st, note, data=None, mime="video/mp4", url=None):
    out = gemini_video(f"""You are watching a screen recording of X (Twitter) posts and/or an AI-related video. The user's note: {note or 'none'}.
Describe patterns ONLY. Do not reproduce anyone's tweets word for word.
Return JSON: {{"summary": "2-3 sentences on what the video shows", "style": "how the posts are written (tone, length, openers, emoji use, structure) in 1-2 sentences",
"tweet_types": [up to 6 short labels, e.g. 'model showdown with side-by-side screenshots', 'hands-on test with usage stats'],
"topics": [up to 8 AI topics/models/tools shown],
"handles": [X usernames you can clearly read on screen, without @, max 8, empty if none or unsure],
"formats_to_try": [3 post formats the user could copy the approach of]}}""", data, mime, url)
    vid = str(int(time.time() * 1000))[-9:]; vn = st.setdefault("video_notes", {}); vn[vid] = out
    for k in list(vn)[:-10]: vn.pop(k)
    hs = [h for h in map(str, out.get("handles", [])) if re.fullmatch(r"[A-Za-z0-9_]{1,15}", h)][:8]; out["handles"] = hs
    rows = [[("💾 Save this style", "vs:" + vid), ("📝 Draft from it", "vd:" + vid)]]
    rows.append(([("👀 Watch these accounts", "vw:" + vid)] if hs else []) + [("🗑 Ignore", "vx:" + vid)])
    tg("🎬 What I saw\n\n" + str(out.get("summary", "")) + "\n\nStyle: " + str(out.get("style", "")) +
       "\n\nTweet types:\n- " + "\n- ".join(map(str, out.get("tweet_types", []))) + "\n\nTopics: " + ", ".join(map(str, out.get("topics", []))) +
       ("\n\nAccounts I could read: " + ", ".join("@" + h for h in hs) + " (check these, I can misread names)" if hs else "") +
       "\n\nWhat next?", force=True, buttons=rows)

def video_help(st, m):
    v = m.get("video") or m.get("video_note") or m.get("document") or {}
    if (v.get("file_size") or 0) > 20 * 1024 * 1024:
        tg("That video is over 20 MB and Telegram won't let me download it. Options: trim it to about 60-90 seconds, send it as a video (not as a file), "
           "upload it to YouTube (unlisted works) and send me the link, or send a direct link to an .mp4 file.", force=True); return
    tg("🎬 Got it. Watching the video now, this can take a minute or two.", force=True)
    fp = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getFile", params={"file_id": v["file_id"]}, timeout=30).json()["result"]["file_path"]
    data = requests.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{fp}", timeout=120).content
    analyze_video(st, (m.get("caption") or "").strip(), data, v.get("mime_type") or "video/mp4")

def video_link_help(st, txt):
    note = re.sub(r"https?://\S+", "", txt).strip()
    y = YT_RE.search(txt)
    if y:
        tg("🎬 Watching that YouTube video, this can take a minute or two.", force=True); analyze_video(st, note, url=y.group(0)); return
    f = FILE_RE.search(txt)
    tg("🎬 Downloading and watching that video, this can take a few minutes.", force=True)
    r = requests.get(f.group(0), headers=UA, stream=True, timeout=60); r.raise_for_status()
    size = int(r.headers.get("content-length") or 0)
    if size > 150 * 1024 * 1024: tg("That file is over 150 MB. Send a shorter clip or a YouTube link.", force=True); return
    data = r.content
    if len(data) > 150 * 1024 * 1024: tg("That file is over 150 MB. Send a shorter clip or a YouTube link.", force=True); return
    analyze_video(st, note, data, r.headers.get("content-type", "video/mp4").split(";")[0] or "video/mp4")

def video_button(st, act, vid):
    n = st.get("video_notes", {}).get(vid)
    if not n: tg("That video analysis expired. Send the video again.", force=True); return
    if act == "vx": st["video_notes"].pop(vid, None); tg("🗑 Ignored.", force=True)
    elif act == "vw":
        added = []
        for h in n.get("handles", [])[:8]:
            if h.lower() not in {x.lower() for x in all_watch(st)}: st.setdefault("watch_extra", []).append(h); added.append(h)
            st["watch_removed"] = [x for x in st.get("watch_removed", []) if x.lower() != h.lower()]
        tg("👀 Now watching: " + (", ".join("@" + h for h in added) or "nothing new (already on the watchlist)") + ". Their strong recent posts will show up as leads with quote options.", force=True)
    elif act == "vs":
        x = st.setdefault("styles", [])
        x.append({"label": str(n.get("summary", "style"))[:40], "notes": (str(n.get("style", "")) + " Types: " + "; ".join(map(str, n.get("tweet_types", []))))[:350]})
        del x[:-12]; tg("💾 Style saved for all sections. Tie it to one with: 'use style 5 for repo roundups' (sections: news, web, quote, takes, repo, article, comparison). Say 'remove style 1' to delete one.", force=True)
    elif act == "vd":
        msg = (f"The user sent a video showing this style: {n.get('style')}. Tweet types: {n.get('tweet_types')}. Topics: {n.get('topics')}. "
               "Use get_recent_news (and search_x or search_web if news is thin) to find fresh info on these topics, then write 3 draft posts in that style. "
               "Use only facts from tools, label leads as leads, never copy anyone's wording.")
        tg("📝 Drafts in that style\n\n" + agent_run(st, msg), force=True)


# ---------------- comparison ideas (its own section) ----------------
CMP_KINDS = ["a code animation in one HTML file (canvas or Three.js)", "a 3D scene", "a UI/UX landing page design", "a small playable game", "a physics simulation",
             "a data visualization", "a text-to-video clip (for AI video models)", "an image or SVG illustration", "a coding challenge with a visible result"]

def comparison_ideas(st, force=False, kind=None):
    use_style(st, "comparison")
    """Separate section: random same-prompt model showdown ideas the user can run, record side by side and post."""
    if not force and (MUTE or now().hour < cv("ideas_hour_utc", IDEAS_HOUR_UTC) or st.get("last_cmp") == day_key(st)): return
    st["last_cmp"] = day_key(st)
    models = current_models(st)
    titles = [x["title"] for x in st.get("month_log", [])][-40:]
    trend = ""
    try:
        page = weir(st, "/v1/x/search", {"query": "same prompt comparison AI models side by side", "minLikes": 150, "limit": 6, "language": "en"}, cap=SCAN_CAP)
        trend = "\n".join(p["text"][:200] for p in weir_posts(page))
    except Exception: pass
    used = st.setdefault("cmp_used", [])
    o = gemini(f"""Invent 4 DIFFERENT, fresh ideas for a 'same prompt, several AI models' comparison that the user can run himself, record side by side (for example a 2x2 grid video or screenshots) and post.
Vary the kinds across: {', '.join(CMP_KINDS)}.{(' Focus on: ' + kind + '.') if kind else ''} At least one idea should be visual and eye-catching (animals, nature, space, cities, weather, motion).
Today is {now().strftime("%B %d, %Y")}. Models: use ONLY models from this CURRENT list, never older ones such as GPT-4o, Claude 3.5, Gemini 1.5 or DeepSeek-V3: {models}. If the list is empty, do not name versions; say "the latest flagship from <lab>". Recent news titles: {titles}.
Examples of what already goes viral on X (inspiration only, do not copy): {trend[:1500] or 'none available'}
Do NOT repeat these earlier prompts: {used[-20:]}
Return JSON {{"ideas": [{{"title": "", "kind": "", "prompt": "the exact prompt to paste into every model", "models": ["..."],
"how": "how to run and record it in 1-2 sentences (e.g. ask each for one self-contained HTML file, open it full screen, screen-record, stitch into a grid)",
"why": "what difference people will notice / why it could spread", "caption": "a tweet caption template like: A vs B vs C.\\n\\n>[what surprised you]\\n>[who won on what]"}}]}}
Never claim what a model can or cannot do; the user will test it.""")
    ideas_ = o.get("ideas", [])[:4]
    if not ideas_:
        if force: tg("I couldn't come up with ideas right now, try again.", force=True)
        return
    for x in ideas_: used.append(str(x.get("prompt", ""))[:120])
    del used[:-40]
    tg(hdr("compare", "run them yourself, then post") + "\n➡️ WHAT TO DO: NORMAL POST with your own results (not a quote or reply)\n🖼 VIDEO/IMAGE: your own side-by-side grid video or screenshots of the results\n\n" + "\n\n".join(
        f"{i+1}) {x.get('title', '')} ({x.get('kind', '')})\nModels: {', '.join(map(str, x.get('models', [])))}\nPrompt: {x.get('prompt', '')}\nHow: {x.get('how', '')}\nWhy it could spread: {x.get('why', '')}\nCaption: {x.get('caption', '')}"
        for i, x in enumerate(ideas_)), force=force)

# ---------------- rumor watch (its own section, always labelled unverified) ----------------
def rumor_watch(st, force=False):
    use_style(st, "news")
    if not force and (MUTE or now().hour < cv("release_hour_utc", 6) + 1 or st.get("last_rumor") == day_key(st) or posts_left(st) <= 0): return
    st["last_rumor"] = day_key(st)
    try:
        txt = gemini_search("Using Google Search, find credible rumors or leaks (from reputable tech outlets or well-known leakers) about upcoming AI model releases or AI products expected in the next few weeks. "
                            "For each give what is rumored, who reported it and the source URL. These are rumors, say so.")
        out = gemini(f"""Extract JSON {{"rumors": [{{"what": "", "reported_by": "", "url": ""}}]}}. Only items whose URL is present in the text.\nTEXT:\n{txt[:6000]}""", tier="fast")
        seen = set(st.setdefault("seen_web", []))
        new = [r for r in out.get("rumors", []) if r.get("url") and r["url"] in txt and r["url"] not in seen][:3]
        if not new:
            if force: tg("No new credible rumors found right now.", force=True)
            return
        st["seen_web"].extend(r["url"] for r in new)
        d = gemini(f"""{STYLE}\nWrite ONE post about these RUMORS. Frame every rumor as unverified, e.g. 'Rumors say ..., though this is not verified or confirmed', credit who reported it, and never state a rumor as fact.
Use ONLY the information below.\nRUMORS: {json.dumps(new)}\nSOURCE: {txt[:5000]}\nReturn JSON {{"tweets": [strings]}}""")
        tw = [t if ("rumor" in t.lower() or "reportedly" in t.lower() or "unverified" in t.lower()) else "Unverified rumor: " + t for t in d["tweets"]]
        send_draft(st, hdr("rumor", "labelled in the post"), tw, "\n".join(r["url"] for r in new), verify(tw, txt), txt, "Rumor watch", force=force, kind="rumor", queue=True)
    except Exception as e:
        st["web_note"] = st.get("web_note", "") + f" | rumor watch failed: {str(e)[:50]}"
        if force: tg(f"Rumor watch failed: {str(e)[:120]}", force=True)

# ---------------- slash commands ----------------
BOT_COMMANDS = [("menu", "Open the menu"), ("news", "Latest verified AI news"), ("leads", "X leads with quote options"), ("web", "Web leads (HN, Reddit, GitHub...)"),
                ("compare", "Comparison ideas to run and post"), ("repo", "GitHub repo roundup post"), ("article", "Draft a detailed article"),
                ("releases", "Preview of officially announced launches"), ("rumors", "Rumor watch (labelled unverified)"), ("security", "Check for major security breaches"), ("why", "Why was it quiet? Last run, queue and checks"), ("image", "Generate an image from a prompt"), ("deals", "Verified free offers and free trials"), ("freetools", "Roundup of AI tools with a free tier"), ("schedule", "Posting times and queue"), ("evening", "Evening release roundup"),
                ("ideas", "Daily ideas and takes"), ("quote", "How to get quote-tweet options"), ("styles", "My saved writing styles"),
                ("settings", "My settings"), ("status", "Bot health, last run, what is queued and why"), ("pause", "Pause messages"), ("resume", "Resume messages")]
CMD_MAP = {"/security": "security", "/schedule": "schedule", "/news": "news", "/leads": "leads", "/web": "web", "/releases": "preview", "/rumors": "rumors", "/evening": "bundle", "/ideas": "ideas",
           "/quote": "quote", "/styles": "styles", "/learn": "learnhow"}

def register_commands(st):
    if st.get("cmds_v") == 6: return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/setMyCommands", json={"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]}, timeout=20)
        st["cmds_v"] = 6
    except Exception: pass

def command(st, txt):
    parts = txt.split(maxsplit=1); cmd = parts[0].lower().split("@")[0]; arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd == "/pause": st["paused"] = True; tg("⏸ Paused. I'll keep collecting news and hold messages. /resume to continue.", force=True)
    elif cmd == "/resume": st["paused"] = False; tg("▶️ Resumed. Held messages will arrive shortly.", force=True)
    elif cmd in ("/status", "/why"): health(st, force=True)
    elif cmd in ("/settings", "/prefs"): show_settings(st)
    elif cmd == "/repo": repo_roundup(st, arg or None, force=True)
    elif cmd == "/article": article_draft(st, arg or None, force=True)
    elif cmd == "/compare": comparison_ideas(st, force=True, kind=arg or None)
    elif cmd == "/image": image_cmd(st, arg)
    elif cmd == "/deals": free_deals(st, force=True)
    elif cmd == "/freetools": free_tools(st, arg or None, force=True)
    elif cmd in CMD_MAP: menu_action(st, CMD_MAP[cmd])
    else: show_menu()

# ---------------- Telegram inbox: commands, buttons, chat ----------------
def in_sleep():
    """Sleep window (UTC hours). Default 23-06 UTC = 12am-7am Nigeria time (UTC+1). Set SLEEP_START_UTC / SLEEP_END_UTC to change; both 'off' disables."""
    a, b = str(cv("sleep_start_utc", os.environ.get("SLEEP_START_UTC") or "23")), str(cv("sleep_end_utc", os.environ.get("SLEEP_END_UTC") or "6"))
    if not (a.isdigit() and b.isdigit()): return False
    h, s0, e = now().hour, int(a), int(b)
    return (s0 <= h < e) if s0 < e else (h >= s0 or h < e)

def mute_state(st):
    if st.get("paused"): return "pause"
    qs, qe = os.environ.get("QUIET_START_UTC", ""), os.environ.get("QUIET_END_UTC", "")
    if qs.isdigit() and qe.isdigit():
        h, s, e = now().hour, int(qs), int(qe)
        if (s <= h < e) if s < e else (h >= s or h < e): return "quiet"
    return ""

MENUS = {
 "home": [[("📰 News", "m:sub_news"), ("🔎 Leads", "m:sub_leads")],
          [("🆚 Comparison ideas", "m:compare"), ("📦 Repo roundup", "m:repo")],
          [("📝 Article", "m:article"), ("🗓 Releases & rumors", "m:sub_rel")],
          [("🎁 Free deals", "m:deals"), ("🧰 Free tools", "m:freetools")],
          [("💡 Daily ideas", "m:ideas"), ("🎬 Learn a style", "m:sub_learn")],
          [("⚙️ Settings & control", "m:sub_ctl")]],
 "sub_news": [[("📰 All latest", "m:news"), ("🧠 Top picks", "m:picks")],
              [("Claude/Opus", "m:cat0"), ("Creative AI", "m:cat1"), ("AI video", "m:cat2")],
              [("Industry", "m:cat3"), ("Resources", "m:cat4"), ("Agents", "m:cat5")],
              [("Models & benchmarks", "m:cat6"), ("⬅️ Back", "m:home")]],
 "sub_leads": [[("🔎 X leads now", "m:leads"), ("🌐 Web leads now", "m:web")], [("💬 Quote help", "m:quote"), ("⬅️ Back", "m:home")]],
 "sub_rel": [[("🗓 Preview now", "m:preview"), ("🕵️ Rumor watch", "m:rumors")], [("🌆 Evening roundup", "m:bundle"), ("🔐 Security check", "m:security")], [("⬅️ Back", "m:home")]],
 "sub_learn": [[("How to teach me", "m:learnhow"), ("My saved styles", "m:styles")], [("⬅️ Back", "m:home")]],
 "sub_ctl": [[("⚙️ My settings", "m:settings"), ("📊 Status", "m:status")], [("⏰ Posting times", "m:schedule")],
             [("⏸ Pause", "m:pause"), ("▶️ Resume", "m:resume")], [("⬅️ Back", "m:home")]]}

def show_settings(st):
    p = st.get("prefs", []); sy = st.get("styles", [])
    tg("⚙️ My settings\n\nPreferences:\n" + ("\n".join(f"{i+1}. {x}" for i, x in enumerate(p)) or "(none yet)") +
       "\n\nSaved styles (and where each is used):\n" + ("\n".join(f"{i+1}. {x['label']} → {', '.join(x.get('sections') or []) or 'all sections'}" for i, x in enumerate(sy)) or "(none yet)") +
       "\n\nLearning style from: " + (", ".join("@" + h for h in st.get("style_accounts", [])) or "(none)") +
       "\n\nWatching: " + ", ".join("@" + h for h in all_watch(st)) +
       "\n\nReddit: " + ", ".join("r/" + x for x in web_cfg(st)["subreddits"]) +
       "\n\nWeb sources turned off: " + (", ".join(web_cfg(st).get("off", [])) or "none") +
       "\n\nCustom sections: " + (", ".join(f"{x['name']} ({x['every']})" for x in st.get("sections", [])) or "(none)") +
       "\n\nSettings: daily posts " + str(cv("daily_min", DAILY_MIN)) + "-" + str(cv("daily_max", DAILY_MAX)) + ", changed: " + (str(st.get("cfg")) or "none") +
       "\n\nSources: " + ", ".join(x["name"] for x in all_sources(st)) +
       "\n\nTo change anything, just tell me. Examples: 'from now on write threads for AI video news', 'add @handle to my watchlist', 'remove preference 2', 'remove style 1'.", force=True)

def show_menu(name="home"):
    tg({"home": "What do you want to do? You can also just type to chat with me."}.get(name, "Choose:"), force=True, buttons=MENUS[name])

def menu_action(st, what):
    if what == "home" or what.startswith("sub_"): show_menu(what)
    elif what == "news": tg(agent_run(st, "Give me a short summary of the most important verified AI news from the last 12 hours, grouped by category."), force=True)
    elif what.startswith("cat"):
        cat = CATEGORIES[int(what[3:])]
        tg(hdr("news", cat) + "\n\n" + agent_run(st, f"Using get_recent_news, summarise the verified news in the category '{cat}' from the last 24 hours. If there is none, say so."), force=True)
    elif what == "picks": recommend(st, force=True)
    elif what == "ideas": ideas(st, force=True)
    elif what == "leads": scan_x(st, force=True)
    elif what == "web": web_leads(st, force=True)
    elif what == "repo": repo_roundup(st, force=True)
    elif what == "compare": comparison_ideas(st, force=True)
    elif what == "deals": free_deals(st, force=True)
    elif what == "freetools": free_tools(st, force=True)
    elif what == "security": security_watch(st, force=True)
    elif what == "schedule": show_schedule(st)
    elif what == "preview": release_watch(st, force=True)
    elif what == "rumors": rumor_watch(st, force=True)
    elif what == "bundle": release_bundle(st, force=True)
    elif what == "article": article_draft(st, force=True)
    elif what == "quote": tg("Send me a tweet link, the tweet text, or a screenshot (add your angle if you have one) and I'll write 4 quote-tweet options.", force=True)
    elif what == "learnhow": tg("Send me a screen recording (under 20 MB, about 60-90 seconds works best) of the tweets or videos you want me to learn from. Add a caption if you want, like 'this is how he tweets about model launches'. I'll describe the style and topics, then you can save the style or have me draft from it.", force=True)
    elif what == "styles":
        sy = st.get("styles", [])
        tg("💾 Saved styles and the sections they are used for\n\n" + ("\n\n".join(f"{i+1}. {x['label']} → {', '.join(x.get('sections') or []) or 'all sections'}\n{x['notes']}" for i, x in enumerate(sy)) or "(none yet, send me a video)"), force=True)
    elif what == "settings": show_settings(st)
    elif what == "status": health(st, force=True)
    elif what == "pause": st["paused"] = True; tg("⏸ Paused. /resume to continue.", force=True)
    elif what == "resume": st["paused"] = False; tg("▶️ Resumed.", force=True)

def on_button(st, q):
    requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/answerCallbackQuery", data={"callback_query_id": q["id"]}, timeout=15)
    act, _, did = (q.get("data") or "").partition(":"); d = st.get("drafts", {}).get(did)
    if act == "m": menu_action(st, did); return
    if act in ("vs", "vd", "vx", "vw"): video_button(st, act, did); return
    if act == "ok" and d:
        st.setdefault("approved", []).append("\n".join(d["tweets"])); st["approved"] = st["approved"][-8:]
        tg("✅ Saved as a tone example. Post it from X when ready.", force=True)
    elif act == "ed" and d:
        st["editing"] = did; st["editing_t"] = now().isoformat(); tg("What should I change? Reply with your instruction (this waits 20 minutes).", force=True)
    elif act == "im" and d:
        p = gen_image(st, f"Eye-catching illustration for an X post about: {d['tweets'][0][:250]}", "post.png")
        if p: tg_photo(p, "🖼 AI-generated picture for this draft. Label it as AI-generated when you post it.")
        else: no_image(st, f"Eye-catching illustration for an X post about: {d['tweets'][0][:250]}", force=True)
    elif act == "sk":
        st.get("drafts", {}).pop(did, None); tg("⏭ Skipped.", force=True)
    else: tg("That draft has expired.", force=True)

def inbox(st):
    r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", params={"offset": st.get("tg_offset", 0), "timeout": 0}, timeout=30).json()
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        q = u.get("callback_query"); m = u.get("message") or (q or {}).get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(TG_CHAT): continue
        if st.get("editing") and st.get("editing_t") and (now() - dt.datetime.fromisoformat(st["editing_t"])).total_seconds() > 1200: st.pop("editing", None)   # edit mode times out after 20 min
        try:
            if q: on_button(st, q); continue
            txt = (m.get("text") or m.get("caption") or "").strip()
            if txt.startswith("/"): command(st, txt)
            elif m.get("video") or m.get("video_note") or (m.get("document") or {}).get("mime_type", "").startswith("video/"): video_help(st, m)
            elif YT_RE.search(txt) or FILE_RE.search(txt): video_link_help(st, txt)
            elif m.get("photo") or "status/" in txt: quote_help(st, m)
            elif PICK_RE.match(txt or ""):
                st.pop("editing", None); mp_ = PICK_RE.match(txt); draft_pick(st, mp_.group(1), mp_.group(2).strip())
            elif st.get("editing") and txt: edit_draft(st, txt)
            elif txt: tg(agent_run(st, txt), force=True)
        except Exception as e: tg(f"⚠️ Couldn't handle that message: {str(e)[:200]}", force=True)

def safe(st, name, fn, *a):
    """Run one scheduled job; on failure note it and alert once per job per day instead of crashing the whole run."""
    if time_left() < 25:
        st["skipped_jobs"] = (st.get("skipped_jobs", []) + [name])[-6:]; return None      # out of time: this job runs on the next run
    try: return fn(*a)
    except Exception as e:
        st["web_note"] = st.get("web_note", "") + f" | {name} failed: {str(e)[:60]}"
        je = st.setdefault("job_err", {})
        if je.get(name) != day_key(st):
            je[name] = day_key(st); tg(f"⚠️ {name} failed today: {str(e)[:150]}")

def main():
    global MUTE, STYLE, HELD, COOL, CFGV, DEADLINE
    DEADLINE = time.time() + RUN_BUDGET_S; t0 = time.time()
    st = load()
    for k, v in {"seen": [], "init": [], "buffer": [], "week_log": [], "fail": {}, "feeds": {}, "drafts": {},
                 "approved": [], "held": [], "style_accounts": ["Octoberry", "e1genqq", "jony_palino", "iiamjeph"], "stats": {"drafts": 0, "majors": 0, "quotes": 0, "chats": 0}}.items(): st.setdefault(k, v)
    CFGV = st.setdefault("cfg", {})
    COOL.update({k: v for k, v in st.setdefault("cool", {}).items() if v > now().isoformat()}); st["cool"] = COOL
    register_commands(st)
    safe(st, "model discovery", discover_models, st)
    seed_styles(st); tag_auto_styles(st)
    sa = st.setdefault("style_accounts", [])
    for h in ("Octoberry", "e1genqq", "jony_palino", "iiamjeph"):
        if st.get("sa_v") != 3 and h.lower() not in {x.lower() for x in sa}: sa.append(h)
    st["sa_v"] = 3
    try:
        gap = (now() - dt.datetime.fromisoformat(st["last_run"])).total_seconds() / 60 if st.get("last_run") else 0
        if gap > 90: st["gap_pending"] = f"⚠️ I was not running for about {int(gap // 60)}h {int(gap % 60)}m before this run (GitHub delayed or skipped my scheduled runs). Messages you sent meanwhile are handled now."
    except Exception: pass
    HELD = st["held"]; STYLE = BASE_STYLE + prefs_extra(st) + styles_extra(st) + approved_extra(st); MUTE = mute_state(st)
    try:
        inbox(st); MUTE = mute_state(st)          # /resume or button presses may change state
        if st.get("gap_pending") and not in_sleep() and not MUTE: tg(st.pop("gap_pending"))
        if in_sleep():
            check(st)     # sleep window: only official-source checks and the security watch, so major news still comes through at any hour
            safe(st, "security watch", security_watch, st)
        else:
            check(st)
            safe(st, "security watch", security_watch, st)
            if digest(st): safe(st, "top picks", recommend, st)
            for name, fn in (("release preview", release_watch), ("rumor watch", rumor_watch), ("X leads", scan_x), ("web leads", web_leads), ("repo roundup", repo_weekly), ("free deals", free_deals), ("free tools", free_tools_weekly),
                             ("minimum posts", ensure_minimum), ("custom sections", run_sections), ("style learning", ensure_styles), ("daily ideas", ideas),
                             ("comparison ideas", comparison_ideas), ("weekly recap", weekly), ("monthly article", article_monthly), ("evening roundup", release_bundle), ("posting windows", release_outbox)):
                safe(st, name, fn, st)       # one failing job never stops the others
        if not MUTE and HELD:
            held = list(HELD); HELD.clear()
            for h in held[:15]: tg(h["text"], buttons=h.get("buttons"))
            if len(held) > 15: tg(f"…and {len(held) - 15} older held messages were dropped.")
    except Exception:
        tg("⚠️ Bot crashed:\n" + traceback.format_exc()[-600:], force=True)
    mcut = (now() - dt.timedelta(days=31)).isoformat(); st["month_log"] = [x for x in st.get("month_log", []) if x["t"] >= mcut]
    st["releases"] = st.get("releases", [])[-30:]
    st["last_run"] = now().isoformat(); st["last_dur"] = int(time.time() - t0)
    if SENT_N: st["last_sent"] = now().isoformat()
    cut = now() - dt.timedelta(days=8)
    st["week_log"] = [x for x in st["week_log"] if dt.datetime.fromisoformat(x["t"]) >= cut]
    st["seen"] = st["seen"][-3000:]
    save(st)

if __name__ == "__main__":
    main()
