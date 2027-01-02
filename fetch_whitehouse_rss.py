#!/usr/bin/env python3
"""Trump Watch unified collector.

The filename is kept from v1 so the existing GitHub Actions workflow
(which runs this script and commits whitehouse_news.json) keeps working
without a workflow edit. It now collects three sources into that one
data file:

  1. White House official RSS   https://www.whitehouse.gov/news/feed/
     (v1 used /feed/ which is 404, so nothing was ever collected.)
  2. Donald Trump on X (@realDonaldTrump), layered:
       a. Official X API v2, only if the X_BEARER_TOKEN secret is set.
          Pay-per-use (~$0.005/post read, deduped per UTC day); the
          since_id cursor in the data file means steady-state runs
          only pay for genuinely new posts.
       b. X's public embed (syndication) timeline, no auth needed.
          Returns roughly the 20 most recent posts; may throttle.
       c. trump.fm public archive RSS as a fallback/supplement.
  3. Truth Social (@realDonaldTrump) via the trump.fm archive RSS.
     His statements usually appear there first and are only reposted
     to X as screenshots, so X alone would miss/delay them.

Design rules:
  * Titles and bodies are machine-translated to Chinese once and
    cached in the data file (title_zh / text_zh): DeepL if a
    DEEPL_API_KEY secret is set, else Google's keyless translate
    endpoint, else the documented free MyMemory API. Newest items
    are translated first; the backfill progresses every run.
  * A failing source never wipes previously collected data.
  * Items are merged/deduped and accumulated (caps below), so the
    page keeps history even when a feed only exposes recent items.
  * The data file is only rewritten when content actually changes,
    so the 15-minute schedule does not spam commits.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

OUT = Path(__file__).with_name("whitehouse_news.json")
HANDLE = "realDonaldTrump"

WHITEHOUSE_FEED = "https://www.whitehouse.gov/news/feed/"
X_SYNDICATION = (
    "https://syndication.twitter.com/srv/timeline-profile/screen-name/" + HANDLE
)
TRUMPFM_X_RSS = "https://trump.fm/rss/twitter.xml"
TRUMPFM_TRUTH_RSS = "https://trump.fm/rss/truth.xml"
X_API = "https://api.x.com/2"

MAX_WHITEHOUSE = 120
MAX_POSTS = 250
USER_AGENT = (
    "Mozilla/5.0 (compatible; TrumpWatch/2.0; "
    "+https://github.com/z1758327751-netizen/trump-watch)"
)

# keyword -> (Chinese tag, high importance?)
KEYWORDS = [
    (("tariff", "tariffs"), "关税", True),
    (("china", "chinese", "beijing"), "中国", True),
    (("taiwan",), "台湾", True),
    (("iran", "tehran"), "伊朗", True),
    (("israel", "gaza", "hamas"), "以色列/中东", True),
    (("russia", "ukraine", "putin", "zelensky"), "俄乌", True),
    (("north korea", "kim jong"), "朝鲜", True),
    (("cuba", "venezuela"), "古巴/委内瑞拉", True),
    (("nuclear",), "核", True),
    (("strike", "strikes", "bomb", "missile", "military"), "军事行动", True),
    (("bitcoin", "crypto", "cryptocurrency"), "加密货币", True),
    (("federal reserve", "interest rate", "powell"), "美联储/利率", True),
    (("oil", "energy", "gasoline"), "石油能源", False),
    (("trade", "deal"), "贸易", False),
    (("tax", "taxes"), "税务", False),
    (("immigration", "border", "deport"), "移民边境", False),
    (("election", "vote", "voting"), "选举", False),
    (("semiconductor", "chip", "chips"), "芯片", False),
    (("dollar", "stock market", "dow", "nasdaq"), "美元/股市", False),
    (("executive order", "proclamation", "memorandum"), "行政命令", False),
]

WHITEHOUSE_CATEGORIES = [
    ("/remarks/", "总统讲话"),
    ("/presidential-actions/", "总统行政行动"),
    ("/fact-sheets/", "情况说明书"),
    ("/briefings-statements/", "简报与声明"),
    ("/releases/", "白宫声明"),
    ("/articles/", "白宫文章"),
]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch(url, headers=None, timeout=25):
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def clean_text(raw):
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_date(raw):
    if not raw:
        return ""
    raw = raw.strip()
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return ""


def tag_item(item):
    haystack = (item.get("title", "") + " " + item.get("text", "")).lower()
    tags, high = [], False
    for words, label, is_high in KEYWORDS:
        if any(re.search(r"\b" + re.escape(w) + r"\b", haystack) for w in words):
            tags.append(label)
            high = high or is_high
    item["tags"] = tags[:6]
    if item.get("platform") in ("x", "truth") or high:
        item["importance"] = "high"
    elif item.get("category_zh") in ("总统讲话", "总统行政行动"):
        item["importance"] = "high"
    else:
        item["importance"] = "normal"
    return item


# ---------------------------------------------------------------- RSS

def rss_items(raw):
    root = ET.fromstring(raw)
    content_ns = "{http://purl.org/rss/1.0/modules/content/}encoded"
    items = []
    for node in root.findall(".//item"):
        def val(tag):
            el = node.find(tag)
            return (el.text or "").strip() if el is not None else ""

        items.append({
            "title": clean_text(val("title")),
            "link": val("link"),
            "guid": val("guid"),
            "published": val("pubDate"),
            "description": clean_text(val("description")),
            "content": clean_text(val(content_ns)),
            "categories": [
                (c.text or "").strip() for c in node.findall("category")
            ],
        })
    return items


def collect_whitehouse():
    items = []
    for entry in rss_items(fetch(WHITEHOUSE_FEED)):
        if not entry["title"] or not entry["link"]:
            continue
        category = next(
            (zh for seg, zh in WHITEHOUSE_CATEGORIES if seg in entry["link"]),
            "白宫官方消息",
        )
        summary = entry["description"] or entry["content"]
        items.append(tag_item({
            "id": entry["guid"] or entry["link"],
            "platform": "whitehouse",
            "source_label": "白宫官网",
            "author": "The White House",
            "title": entry["title"],
            "text": summary[:1200],
            "link": entry["link"],
            "published_at": parse_date(entry["published"]),
            "category_zh": category,
            "via": "whitehouse-rss",
        }))
    return items


def collect_trumpfm(feed_url, platform):
    """trump.fm archive RSS for X / Truth Social posts."""
    items = []
    for entry in rss_items(fetch(feed_url)):
        link = entry["link"] or entry["guid"]
        match = re.search(r"/post/(?:x|truth)_(\d+)", link)
        post_id = match.group(1) if match else (entry["guid"] or link)
        # Description usually carries the full text; the title is truncated.
        text = entry["content"] or entry["description"] or entry["title"]
        if len(entry["title"]) > len(text):
            text = entry["title"]
        if not text:
            continue
        if platform == "x":
            original = f"https://x.com/{HANDLE}/status/{post_id}"
            label, category = "X · @realDonaldTrump", "X 发言"
        else:
            original = link  # archive page; Truth permalink id is not exposed
            label, category = "Truth Social · @realDonaldTrump", "Truth 发言"
        items.append(tag_item({
            "id": f"{platform}:{post_id}",
            "platform": platform,
            "source_label": label,
            "author": "Donald J. Trump",
            "title": "",
            "text": text[:4000],
            "link": original,
            "archive_link": link,
            "published_at": parse_date(entry["published"]),
            "category_zh": category,
            "is_repost": text.startswith("RT @"),
            "via": "trumpfm-rss",
        }))
    return items


# ------------------------------------------------------------------ X

def _syndication_tweets(node, found):
    if isinstance(node, dict):
        if node.get("id_str") and (node.get("full_text") or node.get("text")) \
                and node.get("created_at"):
            found[node["id_str"]] = node
        for value in node.values():
            _syndication_tweets(value, found)
    elif isinstance(node, list):
        for value in node:
            _syndication_tweets(value, found)


def collect_x_syndication():
    html = fetch(X_SYNDICATION).decode("utf-8", "replace")
    match = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S
    )
    if not match:
        raise ValueError("embed timeline JSON not found (layout changed?)")
    found = {}
    _syndication_tweets(json.loads(match.group(1)), found)

    items = []
    for tweet in found.values():
        user = tweet.get("user") or {}
        if (user.get("screen_name") or "").lower() != HANDLE.lower():
            continue  # quoted/other authors embedded in the payload
        retweeted = tweet.get("retweeted_status") or {}
        is_repost = bool(retweeted)
        source = retweeted if is_repost else tweet
        text = clean_text(source.get("full_text") or source.get("text") or "")
        if is_repost:
            author = (retweeted.get("user") or {}).get("screen_name", "")
            text = f"RT @{author}: {text}" if author else "RT: " + text
        if not text:
            continue
        media = []
        entities = source.get("extended_entities") or source.get("entities") or {}
        for m in entities.get("media") or []:
            if m.get("media_url_https"):
                media.append(m["media_url_https"])
        items.append(tag_item({
            "id": f"x:{tweet['id_str']}",
            "platform": "x",
            "source_label": "X · @realDonaldTrump",
            "author": "Donald J. Trump",
            "title": "",
            "text": text[:4000],
            "link": f"https://x.com/{HANDLE}/status/{tweet['id_str']}",
            "published_at": parse_date(tweet["created_at"]),
            "category_zh": "X 发言",
            "is_repost": is_repost,
            "metrics": {
                "likes": tweet.get("favorite_count"),
                "reposts": tweet.get("retweet_count"),
                "replies": tweet.get("reply_count"),
            },
            "media": media[:4],
            "via": "x-embed",
        }))
    if not items:
        raise ValueError("embed timeline returned no posts for @" + HANDLE)
    return items


def collect_x_official(token, state):
    """Official X API v2. Returns (items, new_state)."""
    headers = {"Authorization": f"Bearer {token}"}
    user_id = state.get("x_user_id")
    if not user_id:
        data = json.loads(fetch(
            f"{X_API}/users/by/username/{HANDLE}", headers))
        user_id = data["data"]["id"]
        state["x_user_id"] = user_id

    params = {
        "max_results": "20",
        "exclude": "replies",
        "tweet.fields": "created_at,public_metrics,referenced_tweets,note_tweet",
    }
    if state.get("x_since_id"):
        params["since_id"] = state["x_since_id"]
    url = f"{X_API}/users/{user_id}/tweets?" + urllib.parse.urlencode(params)
    data = json.loads(fetch(url, headers))

    items = []
    for tweet in data.get("data") or []:
        note = (tweet.get("note_tweet") or {}).get("text")
        text = clean_text(note or tweet.get("text") or "")
        if not text:
            continue
        refs = tweet.get("referenced_tweets") or []
        metrics = tweet.get("public_metrics") or {}
        items.append(tag_item({
            "id": f"x:{tweet['id']}",
            "platform": "x",
            "source_label": "X · @realDonaldTrump",
            "author": "Donald J. Trump",
            "title": "",
            "text": text[:8000],
            "link": f"https://x.com/{HANDLE}/status/{tweet['id']}",
            "published_at": parse_date(tweet.get("created_at", "")),
            "category_zh": "X 发言",
            "is_repost": any(r.get("type") == "retweeted" for r in refs),
            "metrics": {
                "likes": metrics.get("like_count"),
                "reposts": metrics.get("retweet_count"),
                "replies": metrics.get("reply_count"),
                "views": metrics.get("impression_count"),
            },
            "via": "x-api",
        }))
    if items:
        newest = max(int(i["id"].split(":")[1]) for i in items)
        state["x_since_id"] = str(newest)
    return items


def collect_x(state):
    """Layered X collection. Returns (items, mode, errors)."""
    items, errors, modes = [], [], []
    token = os.environ.get("X_BEARER_TOKEN", "").strip()
    if token:
        try:
            items += collect_x_official(token, state)
            modes.append("official-api")
        except Exception as exc:  # fall through to free sources
            errors.append(f"x-api: {type(exc).__name__}: {exc}"[:200])
    if not modes:  # no token, or official API failed
        try:
            items += collect_x_syndication()
            modes.append("embed")
        except Exception as exc:
            errors.append(f"x-embed: {type(exc).__name__}: {exc}"[:200])
        try:
            items += collect_trumpfm(TRUMPFM_X_RSS, "x")
            modes.append("archive-rss")
        except Exception as exc:
            errors.append(f"trumpfm-x: {type(exc).__name__}: {exc}"[:200])
    if not items and errors:
        raise RuntimeError("; ".join(errors))
    return items, "+".join(modes), errors


# ----------------------------------------------------------- translation

MAX_TRANSLATE_ITEMS_PER_RUN = 80
MAX_TRANSLATE_CHARS_PER_RUN = 40000


def _chunks(text, limit=1200):
    """Split text into <=limit-char chunks on paragraph/sentence bounds."""
    chunks, current = [], ""
    for paragraph in text.split("\n"):
        pieces = re.split(r"(?<=[.!?])\s+", paragraph) if paragraph else [""]
        for piece in pieces:
            while len(piece) > limit:
                cut = piece.rfind(" ", 0, limit) or limit
                chunks.append(piece[:cut])
                piece = piece[cut:].strip()
            candidate = (current + "\n" + piece).strip("\n") if current else piece
            if len(candidate) > limit and current:
                chunks.append(current)
                current = piece
            else:
                current = candidate
    if current.strip():
        chunks.append(current)
    return [c for c in chunks if c.strip()]


def _translate_google(chunk):
    url = "https://translate.googleapis.com/translate_a/single?" + \
        urllib.parse.urlencode({
            "client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": chunk,
        })
    data = json.loads(fetch(url).decode("utf-8", "replace"))
    return "".join(part[0] for part in data[0] if part and part[0])


def _translate_mymemory(chunk):
    # Documented free API; ~500 bytes per lookup, daily quota per IP.
    out = []
    for piece in _chunks(chunk, limit=420):
        url = "https://api.mymemory.translated.net/get?" + \
            urllib.parse.urlencode({"q": piece, "langpair": "en|zh-CN"})
        data = json.loads(fetch(url).decode("utf-8", "replace"))
        translated = (data.get("responseData") or {}).get("translatedText", "")
        if str(data.get("responseStatus")) != "200" or \
                "QUERY LENGTH LIMIT" in translated or \
                "YOU USED ALL AVAILABLE FREE TRANSLATIONS" in translated:
            raise RuntimeError("MyMemory quota/limit: " + translated[:120])
        out.append(translated)
    return " ".join(out)


def _translate_deepl(chunk, key):
    host = "api-free.deepl.com" if key.endswith(":fx") else "api.deepl.com"
    body = urllib.parse.urlencode({
        "text": chunk, "source_lang": "EN", "target_lang": "ZH",
    }).encode()
    req = urllib.request.Request(
        f"https://{host}/v2/translate", data=body,
        headers={"User-Agent": USER_AGENT,
                 "Authorization": f"DeepL-Auth-Key {key}"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return data["translations"][0]["text"]


def translate_text(text):
    """Returns (chinese_text, provider). Raises if every provider fails."""
    text = text.strip()
    if not text:
        return "", ""
    if text == "Post from Truth Social":
        return "（无文字内容，可能是图片或视频帖）", "placeholder"
    if re.fullmatch(r"(https?://\S+|pic\.twitter\.com/\S+)", text):
        return text, "placeholder"
    cjk = len(re.findall(r"[一-鿿]", text))
    if cjk > len(text) * 0.3:
        return text, "already-zh"

    deepl_key = os.environ.get("DEEPL_API_KEY", "").strip()
    providers = []
    if deepl_key:
        providers.append(("deepl", lambda c: _translate_deepl(c, deepl_key)))
    providers.append(("google", _translate_google))
    providers.append(("mymemory", _translate_mymemory))

    errors = []
    for name, provider in providers:
        try:
            translated = "\n".join(
                provider(chunk) for chunk in _chunks(text))
            if translated.strip():
                return translated.strip(), name
            errors.append(f"{name}: empty result")
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}"[:160])
    raise RuntimeError("; ".join(errors))


def translate_items(items):
    """Translate untranslated items, newest first. Returns status dict."""
    pending = [
        item for item in items
        if (item.get("title") and not item.get("title_zh"))
        or (item.get("text") and not item.get("text_zh"))
    ]
    pending.sort(key=lambda i: i.get("published_at") or "", reverse=True)

    done, chars, failures, providers, last_error = 0, 0, 0, set(), ""
    for item in pending:
        if done >= MAX_TRANSLATE_ITEMS_PER_RUN or \
                chars >= MAX_TRANSLATE_CHARS_PER_RUN:
            break
        try:
            item_providers = set()
            if item.get("title") and not item.get("title_zh"):
                item["title_zh"], provider = translate_text(item["title"])
                item_providers.add(provider)
                chars += len(item["title"])
            if item.get("text") and not item.get("text_zh"):
                item["text_zh"], provider = translate_text(item["text"])
                item_providers.add(provider)
                chars += len(item["text"])
            providers |= item_providers
            if item_providers:
                item["translated_via"] = "+".join(sorted(item_providers))
            done += 1
            failures = 0
            time.sleep(0.15)  # be gentle with the free endpoints
        except Exception as exc:
            failures += 1
            last_error = str(exc)[:300]
            if failures >= 3:
                break

    remaining = sum(
        1 for item in items
        if (item.get("title") and not item.get("title_zh"))
        or (item.get("text") and not item.get("text_zh"))
    )
    return {
        "ok": failures == 0 or done > 0,
        "mode": "+".join(sorted(providers)) or "none",
        "count": len(items) - remaining,
        "pending": remaining,
        "latest_published_at": "",
        "error": last_error if remaining else "",
    }


# -------------------------------------------------------------- merging

VIA_RANK = {"x-api": 3, "x-embed": 2, "trumpfm-rss": 1, "whitehouse-rss": 2}


def merge(old_items, new_items, cap):
    merged = {}
    for item in list(old_items) + list(new_items):
        key = item.get("id") or item.get("link")
        if not key:
            continue
        current = merged.get(key)
        if current is None:
            merged[key] = item
            continue
        new_rank = VIA_RANK.get(item.get("via"), 0)
        old_rank = VIA_RANK.get(current.get("via"), 0)
        if new_rank > old_rank or (
            new_rank == old_rank
            and len(item.get("text", "")) > len(current.get("text", ""))
        ):
            # Keep any fields the better copy lacks (e.g. archive link,
            # cached translation). If the text materially changed, drop
            # the stale translation so it gets retranslated.
            combined = {**current, **item}
            old_text, new_text = current.get("text", ""), item.get("text", "")
            if old_text and new_text and old_text != new_text and \
                    abs(len(new_text) - len(old_text)) > 0.2 * len(old_text):
                combined.pop("text_zh", None)
            merged[key] = combined
    ordered = sorted(
        merged.values(),
        key=lambda i: i.get("published_at") or "",
        reverse=True,
    )
    return ordered[:cap]


def load_previous():
    try:
        data = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, [], [], {}
    # v1 schema: items were White House entries with title_en/summary.
    whitehouse = []
    for item in data.get("items") or []:
        if item.get("platform") == "whitehouse" or "title_en" in item:
            if "title_en" in item and "title" not in item:
                item = {
                    "id": item.get("link", ""),
                    "platform": "whitehouse",
                    "source_label": "白宫官网",
                    "author": "The White House",
                    "title": item.get("title_en", ""),
                    "text": item.get("summary", ""),
                    "link": item.get("link", ""),
                    "published_at": parse_date(item.get("published", "")),
                    "category_zh": item.get("category", "白宫官方消息"),
                    "via": "whitehouse-rss",
                }
                tag_item(item)
            whitehouse.append(item)
    return data, whitehouse, data.get("posts") or [], data.get("state") or {}


def source_status(ok, mode, items, error=""):
    latest = max((i.get("published_at") or "" for i in items), default="")
    return {
        "ok": ok,
        "mode": mode,
        "count": len(items),
        "latest_published_at": latest,
        "error": error,
    }


def main():
    previous, old_whitehouse, old_posts, state = load_previous()
    old_x = [p for p in old_posts if p.get("platform") == "x"]
    old_truth = [p for p in old_posts if p.get("platform") == "truth"]
    sources = {}

    try:
        whitehouse = merge(old_whitehouse, collect_whitehouse(), MAX_WHITEHOUSE)
        sources["whitehouse"] = source_status(True, "official-rss", whitehouse)
    except Exception as exc:
        whitehouse = old_whitehouse
        sources["whitehouse"] = source_status(
            False, "official-rss", whitehouse,
            f"{type(exc).__name__}: {exc}"[:200])

    try:
        new_x, mode, errors = collect_x(state)
        x_posts = merge(old_x, new_x, MAX_POSTS)
        sources["x"] = source_status(True, mode, x_posts, "; ".join(errors))
    except Exception as exc:
        x_posts = old_x
        sources["x"] = source_status(
            False, "unavailable", x_posts, str(exc)[:300])

    try:
        truth_posts = merge(
            old_truth, collect_trumpfm(TRUMPFM_TRUTH_RSS, "truth"), MAX_POSTS)
        sources["truth"] = source_status(True, "archive-rss", truth_posts)
    except Exception as exc:
        truth_posts = old_truth
        sources["truth"] = source_status(
            False, "archive-rss", truth_posts,
            f"{type(exc).__name__}: {exc}"[:200])

    posts = merge([], x_posts + truth_posts, MAX_POSTS)
    sources["translation"] = translate_items(whitehouse + posts)
    payload = {
        "source": "whitehouse.gov/news/feed + X @realDonaldTrump "
                  "+ Truth Social @realDonaldTrump (archive mirror)",
        "updated_at": previous.get("updated_at"),
        "sources": sources,
        "state": state,
        "items": whitehouse,
        "posts": posts,
    }

    def canonical(data):
        clone = {k: v for k, v in data.items() if k != "updated_at"}
        return json.dumps(clone, ensure_ascii=False, sort_keys=True)

    if canonical(payload) == canonical(previous) and OUT.exists():
        print("No content change; data file left untouched.")
    else:
        payload["updated_at"] = now_iso()
        OUT.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Wrote {OUT.name}: {len(whitehouse)} White House items, "
              f"{len(posts)} X/Truth posts.")

    for name, status in sources.items():
        print(f"  {name}: ok={status['ok']} mode={status['mode']} "
              f"count={status['count']} latest={status['latest_published_at']}"
              + (f" error={status['error']}" if status["error"] else ""))
    # Fail the job only if every source failed AND we have no data at all,
    # so a single flaky source does not turn the workflow red.
    collectors_ok = any(
        sources[name]["ok"] for name in ("whitehouse", "x", "truth"))
    if not collectors_ok and not (whitehouse or posts):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
