"""Offline parser tests: python3 -m unittest test_fetch.py"""

import json
import unittest
from unittest.mock import patch

import fetch_whitehouse_rss as collector

WHITEHOUSE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>President Trump Signs Executive Order on Tariffs</title>
  <link>https://www.whitehouse.gov/presidential-actions/2027/01/tariffs/</link>
  <guid>https://www.whitehouse.gov/?p=1</guid>
  <pubDate>Fri, 01 Jan 2027 17:47:47 +0000</pubDate>
  <description>New &lt;b&gt;tariffs&lt;/b&gt; on China take effect.</description>
</item>
</channel></rss>"""

TRUMPFM_X_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>We will tariff China...</title>
  <link>https://trump.fm/post/x_1234567890</link>
  <guid>https://trump.fm/post/x_1234567890</guid>
  <pubDate>Fri, 01 Jan 2027 12:00:00 GMT</pubDate>
  <description>We will tariff China like never before. Full text here.</description>
</item>
</channel></rss>"""

SYNDICATION_HTML = """<html><body>
<script id="__NEXT_DATA__" type="application/json">%s</script>
</body></html>""" % json.dumps({
    "props": {"pageProps": {"timeline": {"entries": [
        {"content": {"tweet": {
            "id_str": "999",
            "full_text": "Bitcoin is going to the moon!",
            "created_at": "Fri Jan 01 12:00:00 +0000 2027",
            "favorite_count": 12345,
            "retweet_count": 678,
            "user": {"screen_name": "realDonaldTrump"},
        }}},
        {"content": {"tweet": {
            "id_str": "888",
            "full_text": "someone else quoted",
            "created_at": "Fri Jan 01 11:00:00 +0000 2027",
            "user": {"screen_name": "someoneelse"},
        }}},
    ]}}}
})


class TestParsers(unittest.TestCase):
    def test_whitehouse(self):
        with patch.object(collector, "fetch", return_value=WHITEHOUSE_RSS):
            items = collector.collect_whitehouse()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["platform"], "whitehouse")
        self.assertEqual(item["category_zh"], "总统行政行动")
        self.assertEqual(item["published_at"], "2027-01-01T17:47:47+00:00")
        self.assertIn("关税", item["tags"])
        self.assertIn("中国", item["tags"])
        self.assertEqual(item["importance"], "high")
        self.assertNotIn("<b>", item["text"])

    def test_trumpfm_x(self):
        with patch.object(collector, "fetch", return_value=TRUMPFM_X_RSS):
            items = collector.collect_trumpfm(collector.TRUMPFM_X_RSS, "x")
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["id"], "x:1234567890")
        self.assertEqual(
            item["link"], "https://x.com/realDonaldTrump/status/1234567890")
        self.assertIn("Full text here", item["text"])

    def test_syndication_filters_other_authors(self):
        with patch.object(collector, "fetch",
                          return_value=SYNDICATION_HTML.encode()):
            items = collector.collect_x_syndication()
        self.assertEqual([i["id"] for i in items], ["x:999"])
        self.assertEqual(items[0]["metrics"]["likes"], 12345)
        self.assertIn("加密货币", items[0]["tags"])

    def test_merge_prefers_better_source_and_dedupes(self):
        archive = {"id": "x:1", "platform": "x", "text": "short...",
                    "via": "trumpfm-rss", "published_at": "2027-01-01T00:00:00+00:00"}
        embed = {"id": "x:1", "platform": "x", "text": "the full text",
                 "via": "x-embed", "published_at": "2027-01-01T00:00:00+00:00",
                 "archive_link": "https://trump.fm/post/x_1"}
        merged = collector.merge([archive], [embed], 10)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["text"], "the full text")

    def test_translate_google_parsing(self):
        payload = json.dumps([[["我们将对中国加征关税。", "We will tariff China."]]])
        with patch.object(collector, "fetch", return_value=payload.encode()):
            text, provider = collector.translate_text("We will tariff China.")
        self.assertEqual(text, "我们将对中国加征关税。")
        self.assertEqual(provider, "google")

    def test_translate_falls_back_to_mymemory(self):
        def fake_fetch(url, headers=None, timeout=25):
            if "googleapis" in url:
                raise OSError("blocked")
            return json.dumps({
                "responseStatus": "200",
                "responseData": {"translatedText": "你好世界"},
            }).encode()
        with patch.object(collector, "fetch", side_effect=fake_fetch):
            text, provider = collector.translate_text("Hello world")
        self.assertEqual((text, provider), ("你好世界", "mymemory"))

    def test_translate_items_caches_and_skips(self):
        items = [
            {"title": "Tariffs", "text": "Hello",
             "published_at": "2027-01-02T00:00:00+00:00"},
            {"title": "", "text": "Post from Truth Social",
             "published_at": "2027-01-01T00:00:00+00:00"},
            {"title": "Done", "title_zh": "已译", "text": "Done",
             "text_zh": "已译", "published_at": "2026-12-31T00:00:00+00:00"},
        ]
        with patch.object(collector, "translate_text",
                          side_effect=lambda t: ("译:" + t, "google")):
            status = collector.translate_items(items)
        self.assertEqual(items[0]["text_zh"], "译:Hello")
        self.assertEqual(items[0]["title_zh"], "译:Tariffs")
        self.assertEqual(status["pending"], 0)
        self.assertEqual(status["count"], 3)

    def test_chunks_respect_limit(self):
        text = " ".join(["word"] * 600)
        chunks = collector._chunks(text, limit=200)
        self.assertTrue(all(len(c) <= 200 for c in chunks))
        self.assertGreater(len(chunks), 1)

    def test_parse_dates(self):
        self.assertEqual(
            collector.parse_date("Fri, 01 Jan 2027 17:47:47 +0000"),
            "2027-01-01T17:47:47+00:00")
        self.assertEqual(
            collector.parse_date("Fri Jan 01 12:00:00 +0000 2027"),
            "2027-01-01T12:00:00+00:00")
        self.assertEqual(collector.parse_date("garbage"), "")


if __name__ == "__main__":
    unittest.main()
