# trump-watch

Trump Watch — 特朗普发言追踪（中文界面 + 英文原文）。

静态网页 + GitHub Actions 定时采集，无后端、无数据库。页面在 iPhone Safari
打开后可通过「分享 → 添加到主屏幕」当作 Web App 使用。

## 数据来源

| 来源 | 方式 | 说明 |
| --- | --- | --- |
| 白宫官网 | 官方 RSS `whitehouse.gov/news/feed/` | 声明、讲话、行政行动、情况说明书 |
| X @realDonaldTrump | 见下 | 他在 X 上的发言 |
| Truth Social @realDonaldTrump | trump.fm 公开存档 RSS 镜像 | 他通常先在这里发布声明，X 上多为截图转发 |
| 历史记录 | `trump_watch_historical_seed.json` | 手工整理的历史索引，标注核验状态 |

### X 接入方式（分层，自动降级）

1. **官方 X API v2**（可选，最可靠）：在仓库
   Settings → Secrets and variables → Actions 里添加 `X_BEARER_TOKEN`，
   采集脚本会自动改用官方 API。X API 现在是按量付费（读一条帖子约
   $0.005，同一帖子同一 UTC 日内只计一次）；脚本用 `since_id` 游标只拉
   新帖，稳态成本约为每天新帖数 × $0.005。
2. **X 公开嵌入源**（默认，免费）：读取 X 官方嵌入时间线背后的公开数据，
   约最近 20 条，可能被限流。
3. **trump.fm 存档 RSS**（默认，免费兜底）：公开存档镜像，可能有延迟。

任一来源失败都不会清空已有数据，页面顶部会显示各来源状态。

## 采集与更新

- `.github/workflows/update-whitehouse-rss.yml` 每 15 分钟
  （7/22/37/52 分，避开整点高峰）运行 `fetch_whitehouse_rss.py`，
  结果合并去重后写入 `whitehouse_news.json` 并提交。
  文件名沿用 v1，是为了不改动已有 workflow；它现在采集全部三个来源。
- 内容没有变化时不重写数据文件，避免提交刷屏。
- 每条消息自动打中文主题标签（关税、中国、伊朗、加密货币、美联储等），
  涉及高影响主题或特朗普本人发言的标为「重要」。
- 标题和正文自动机器翻译成中文，页面默认显示中文、英文原文可展开。
  翻译分层：DeepL（配置 `DEEPL_API_KEY` secret 时）→ Google 免费端点
  → MyMemory 免费 API 兜底。每条只译一次并缓存，新消息优先，
  历史条目每轮补译一批（页面顶部显示翻译进度）。
- 页面支持分类筛选（全部 / X / Truth / 白宫 / 历史）、关键词搜索、
  只看重要，时间统一显示北京时间。

## 本地运行

```bash
python3 fetch_whitehouse_rss.py   # 采集一次，生成/更新 whitehouse_news.json
python3 -m http.server 8000       # 然后打开 http://localhost:8000
python3 -m unittest test_fetch.py # 解析逻辑测试（离线夹具）
```

## 已知局限

- GitHub Actions 定时任务可能延迟，不能保证分钟级提醒；本项目不提供
  系统级推送，需要提醒请配合外部监控。
- 免费 X / Truth 来源是公开镜像或嵌入数据，可能延迟、限流或变更格式；
  官方 X API 是最可靠的 X 来源。
- 中文是机器翻译，可能有误差，重要内容请核对英文原文；免费翻译端点
  可能限流，配置 `DEEPL_API_KEY` 可提高质量和稳定性。
- 不抓取需要登录的内容，不使用付费 X API，除非仓库所有者自行配置
  `X_BEARER_TOKEN`。
