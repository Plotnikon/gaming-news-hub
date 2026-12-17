#!/usr/bin/env python3
"""Збір ігрових новин: RSS/Atom -> inbox.jsonl (GitHub Actions). Лише стандартна бібліотека Python 3."""
import json, os, re, sys, time, hashlib, subprocess, urllib.parse, concurrent.futures as cf
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
STATE_F = os.path.join(BASE, "seen.json")
STATUS_F = os.path.join(BASE, "status.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
DRY = "--dry" in sys.argv
UA_REDDIT = "gaming-news-hub/1.0 (personal RSS reader)"

LOGLINES = []

def log(msg):
    line = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC {msg}"
    print(line)
    LOGLINES.append(line)

def load_feeds():
    out = []
    for ln in open(os.path.join(BASE, "feeds.txt"), encoding="utf-8"):
        ln = ln.strip()
        if not ln or ln.startswith("#") or "|" not in ln:
            continue
        n, u = [x.strip() for x in ln.split("|", 1)]
        out.append((n, u))
    return out

def strip(tag):
    return tag.split("}", 1)[-1]

def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d

def curl(url, data=None, timeout=20):
    ua = UA_REDDIT if "reddit.com" in url else UA
    cmd = ["curl", "-sSL", "--compressed", "-m", str(timeout), "-A", ua,
           "-H", "Accept: application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
           "-w", "\n%{http_code}"]
    if data is not None:
        cmd += ["--data", data]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.decode("utf-8", "ignore").strip() or f"curl {r.returncode}")[:80])
    body, _, code = r.stdout.rpartition(b"\n")
    if code.strip() != b"200" and not url.startswith("file:"):
        raise RuntimeError(f"HTTP {code.decode().strip()}")
    return body

def fetch(name, url):
    data = curl(url)
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        t = strip(el.tag)
        if t not in ("item", "entry"):
            continue
        title = link = date = desc = None
        for c in el:
            ct = strip(c.tag)
            if ct == "title":
                title = (c.text or "").strip()
            elif ct == "description" and name.startswith("Bsky "):
                desc = (c.text or "").strip()
            elif ct == "link":
                link = c.attrib.get("href") or (c.text or "").strip()
            elif ct in ("pubDate", "published", "updated", "date") and not date:
                date = c.text
        if not title and desc:
            title = re.sub(r"<[^>]+>", " ", desc)
            title = re.sub(r"\s+", " ", title).strip()[:200]
        if title and link:
            items.append({"src": name, "title": re.sub(r"\s+", " ", title), "link": link, "date": parse_date(date)})
    return items

def score(title, link=""):
    t = (title + " ").lower()
    for p in CFG.get("block_url_parts", []):
        if p in link.lower():
            return -1
    for w in CFG["block_words"]:
        if w in t:
            return -1
    return sum(1 for w in CFG["boost_words"] if w in t)

def norm(title):
    return re.sub(r"[^a-z0-9а-яі]+", " ", title.lower()).strip()


SKIP_TEXT_DOMAINS = ("polygon.com", "rockpapershotgun.com", "ign.com", "eurogamer.net", "pcgames.de", "hobbyconsolas.com",
                     "meristation", "digitalfoundry", "gamesindustry.biz", "ixbt", "tass.", "reddit.com", "bsky.", "youtube.com",
                     "gamespark.jp", "4gamer.net", "gry-online.pl")

def html_to_text(html):
    import html as H
    meta = ""
    m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if m:
        meta = H.unescape(m.group(1)).strip()
    body = ""
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            j = json.loads(m.group(1))
        except Exception:
            continue
        stack = [j]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if isinstance(x.get("articleBody"), str) and len(x["articleBody"]) > len(body):
                    body = x["articleBody"]
                stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    if len(body) < 400:
        h = re.sub(r"(?is)<(script|style|nav|footer|aside|form|noscript|svg|header)[^>]*>.*?</\1>", " ", html)
        a = re.search(r"(?is)<article[^>]*>(.*?)</article>", h)
        if a:
            h = a.group(1)
        parts = []
        for m in re.finditer(r"(?is)<(p|h2|h3|li)[^>]*>(.*?)</\1>", h):
            t = re.sub(r"(?s)<[^>]+>", " ", m.group(2))
            t = re.sub(r"\s+", " ", H.unescape(t)).strip()
            if len(t) > 25:
                parts.append(t)
        body = "\n".join(parts)
    body = H.unescape(body)
    body = re.sub(r"[ \t]+", " ", body).strip()
    img = ""
    m = re.search(r'<meta[^>]+(?:property|name)=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)', html, re.I) or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']', html, re.I)
    if m:
        img = H.unescape(m.group(1)).strip()
    return (("[img] " + img + "\n") if img else "") + (("[meta] " + meta + "\n") if meta else "") + body[:9000]

def fetch_text(link):
    try:
        data = curl(link, timeout=15)
        html = data.decode("utf-8", "ignore")
        return html_to_text(html)
    except Exception as e:
        return "ERR " + str(e)[:60]

def save_article_texts(items):
    """Тексти статей для Claude (без запитів дозволу): articles.jsonl, зберігаємо 48 год."""
    F = os.path.join(BASE, "articles.jsonl")
    keep_after = time.time() - 48 * 3600
    old = []
    if os.path.exists(F):
        for ln in open(F, encoding="utf-8"):
            try:
                if json.loads(ln).get("found", 0) > keep_after:
                    old.append(ln.rstrip("\n"))
            except Exception:
                pass
    todo = [it for it in items if not any(d in it["link"].lower() for d in SKIP_TEXT_DOMAINS)][:60]
    out = []
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_text, it["link"]): it for it in todo}
        for f in cf.as_completed(futs, timeout=200):
            it = futs[f]
            try:
                txt = f.result()
            except Exception as e:
                txt = "ERR " + str(e)[:60]
            out.append(json.dumps({"found": int(time.time()), "src": it["src"], "title": it["title"], "link": it["link"], "text": txt}, ensure_ascii=False))
    ok = sum(1 for o in out if '"text": "ERR' not in o and '"text": ""' not in o)
    log(f"Тексти статей: {ok}/{len(todo)} за {int(time.time()-t0)} с")
    with open(F, "w", encoding="utf-8") as f:
        f.write("\n".join(old + out) + ("\n" if old or out else ""))

def send(text):
    return

def _old_send(text):
    if DRY or not CFG.get("telegram_enabled", False) or "ВСТАВ" in CFG["telegram_token"]:
        print("[НЕ НАДІСЛАНО] " + text.replace("\n", " | "))
        return
    url = f"https://api.telegram.org/bot{CFG['telegram_token']}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": CFG["telegram_chat_id"], "text": text, "disable_web_page_preview": "true"})
    try:
        curl(url, data=body)
    except Exception as e:
        log(f"Telegram помилка: {e}")

def main():
    seen = {}
    first_run = not os.path.exists(STATE_F)
    if not first_run:
        seen = json.load(open(STATE_F, encoding="utf-8"))
    now = datetime.now(timezone.utc)
    feeds = load_feeds()
    new, failed = [], []
    raw_titles0 = seen.get("_titles", [])
    last_reddit = seen.get("_reddit_ts", 0)
    seen.pop("_reddit_ts", None)
    do_reddit = DRY or first_run or (time.time() - last_reddit > CFG.get("reddit_every_sec", 600))
    def handle(n, res):
        for it in res:
            key = hashlib.md5(it["link"].encode()).hexdigest()
            if key in seen:
                continue
            seen[key] = int(time.time())
            d = it["date"]
            if d and (now - d).total_seconds() > CFG["max_age_hours"] * 3600:
                continue
            new.append(it)
    normal = [(n, u) for n, u in feeds if "reddit.com" not in u]
    reddit = [(n, u) for n, u in feeds if "reddit.com" in u]
    with cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(fetch, n, u): n for n, u in normal}
        for f in cf.as_completed(futs):
            n = futs[f]
            try:
                handle(n, f.result())
            except Exception as e:
                failed.append(f"{n}: {str(e)[:60]}")
    if do_reddit:
        seen["_reddit_ts"] = time.time()
        for n, u in reddit:
            try:
                handle(n, fetch(n, u))
            except Exception as e:
                failed.append(f"{n}: {str(e)[:60]}")
            time.sleep(4)
    else:
        seen["_reddit_ts"] = last_reddit
    # чистимо старе (14 днів)
    cutoff = time.time() - 14 * 86400
    raw_titles = seen.pop("_titles", [])
    reddit_ts = seen.pop("_reddit_ts", 0)
    titles_seen = [t for t in raw_titles if isinstance(t, list) and t[1] > time.time() - 86400]
    seen = {k: v for k, v in seen.items() if isinstance(v, (int, float)) and v > cutoff}
    log(f"Джерел: {len(feeds)}, помилок: {len(failed)}, нових: {len(new)}" + (" (перший запуск — базу заповнено без сповіщень)" if first_run and not DRY else ""))
    for x in failed:
        log("  ✗ " + x)
    # інбокс для Claude: усі нові не заблоковані статті (без дедупу — кластеризує Claude)
    INBOX = os.path.join(BASE, "inbox.jsonl")
    if not DRY:
        keep_after = time.time() - CFG.get("inbox_keep_hours", 48) * 3600
        old = []
        if os.path.exists(INBOX):
            for ln in open(INBOX, encoding="utf-8"):
                try:
                    o = json.loads(ln)
                    if o.get("found", 0) > keep_after:
                        old.append(ln.rstrip("\n"))
                except Exception:
                    pass
        add = []
        for it in new:
            sc = score(it["title"], it["link"])
            if sc < 0:
                continue
            add.append(json.dumps({"found": int(time.time()), "pub": it["date"].isoformat() if it["date"] else None,
                                   "src": it["src"], "title": it["title"], "link": it["link"], "score": sc}, ensure_ascii=False))
        with open(INBOX, "w", encoding="utf-8") as f:
            f.write("\n".join(old + add) + ("\n" if old or add else ""))
        log(f"У інбокс додано: {len(add)} (усього {len(old) + len(add)})")
        try:
            save_article_texts([it for it in new if score(it["title"], it["link"]) >= 0])
        except Exception as e:
            log(f"Тексти статей: помилка {str(e)[:80]}")
    if first_run and not DRY:
        seen["_reddit_ts"] = reddit_ts
        json.dump(seen, open(STATE_F, "w", encoding="utf-8"))
        return
    def toks(t):
        return set(w for w in norm(t).split() if len(w) > 3)
    known = [toks(t[0]) for t in titles_seen]
    picked = []
    for it in sorted(new, key=lambda i: i["date"] or now):
        sc = score(it["title"], it["link"])
        if sc < 0:
            continue
        tk = toks(it["title"])
        dup = False
        for k in known:
            if tk and k and len(tk & k) / max(1, min(len(tk), len(k))) >= CFG.get("similarity", 0.5):
                dup = True
                break
        if dup:
            continue
        known.append(tk)
        titles_seen.append([it["title"], time.time()])
        it["score"] = sc
        picked.append(it)
    picked.sort(key=lambda i: -i["score"])
    per = CFG.get("max_per_message", 12)
    for i in range(0, len(picked), per):
        chunk = picked[i:i + per]
        lines = []
        for it in chunk:
            mark = "🔥" if it["score"] >= 2 else "▪️"
            lines.append(f"{mark} {it['src']}: {it['title']}\n{it['link']}")
        send("\n\n".join(lines))
        time.sleep(0.5)
    if not DRY:
        seen["_titles"] = titles_seen
        seen["_reddit_ts"] = reddit_ts
        json.dump(seen, open(STATE_F, "w", encoding="utf-8"))

if __name__ == "__main__":
    try:
        main()
    finally:
        errs = [l for l in LOGLINES if "✗" in l]
        json.dump({"last_run_epoch": int(time.time()), "log": LOGLINES[:3], "errors": errs},
                  open(STATUS_F, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("\n".join(LOGLINES))
