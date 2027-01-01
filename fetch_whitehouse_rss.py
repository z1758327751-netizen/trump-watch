#!/usr/bin/env python3
import json, urllib.request, xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from html import unescape
import re

FEED = "https://www.whitehouse.gov/feed/"
OUT = Path("whitehouse_news.json")
req = urllib.request.Request(FEED, headers={"User-Agent": "TrumpWatchRSS/1.0"})
with urllib.request.urlopen(req, timeout=30) as response:
    raw = response.read()
root = ET.fromstring(raw)
items = []
for node in root.findall(".//item"):
    def val(tag):
        e = node.find(tag)
        return (e.text or "").strip() if e is not None else ""
    title, link = val("title"), val("link")
    if not title or not link:
        continue
    summary = re.sub(r"<[^>]+>", " ", unescape(val("description")))
    summary = re.sub(r"\s+", " ", summary).strip()
    items.append({
        "title": title, "title_en": title, "title_zh": "中文翻译待接入",
        "link": link, "published": val("pubDate"), "summary": summary,
        "category": "白宫官方 RSS"
    })
    if len(items) >= 60:
        break
payload = {"source": FEED, "updated_at": datetime.now(timezone.utc).isoformat(), "items": items}
OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"Saved {len(items)} White House items")
