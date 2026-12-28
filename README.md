# 硅基早报 (`silicon-daily`)

面向 **AI 应用开发者、技术决策者与独立创业者** 的零服务器高信号 AI 新闻日报系统。基于 Python 3.11+ 与 GitHub Actions 定时运行，自动完成多源采集、两级去重、AI 打分过滤、中文摘要归档与多通道推送。

## 核心特性

- **零服务器运行**：无需数据库、Docker 或云服务器，直接通过 GitHub Actions 每天北京时间约 `08:17` 自动运行并提交归档至 `data/`。
- **高信号分层信源**：内置 `sources.yaml` 分层配置（模型/API 官方源、工程博客、开源生态、产品与媒体），每源独立限流与容错。
- **两级去重**：
  1. 跨天去重：标准化 URL（剔除 `utm_*`、`ref`、`spm` 等追踪参数和末尾斜杠）后计算 SHA-256，与 `data/seen.json` 比对，自动清理 30 天前记录。
  2. 当天同题去重：使用 `difflib.SequenceMatcher` 对归一化标题做相似度合并（默认阈值 `0.78`），优先保留信息更完整的条目。
- **AI 编辑打分与容错降级**：兼容任意 OpenAI 格式接口（OpenAI、DeepSeek、Gemini OpenAI 兼容端点及中转站），自动剔除 1-2 分噪音，生成 **今日必看 Top 3** 与 4 大固定分类简报。未配置 Key、开启 `--dry-run` 或接口连续失败时自动降级为原始分层列表，确保日报仍可产出。
- **可选多通道推送**：支持飞书群机器人（支持加签）、Telegram Bot（HTML 安全转义 + 超长分段）、企业微信群机器人（严格按 4096 UTF-8 字节分段）。任意通道未配置则跳过，失败不阻断归档。

## 目录结构

```text
silicon-daily/
├── .github/workflows/daily.yml   # 定时采集、推送并自动提交 data/
├── data/
│   ├── seen.json                 # 跨天去重记录（自动清理 30 天前数据）
│   └── INDEX.md                  # 历史日报索引（自动在顶部倒序更新）
├── src/
│   ├── config.py                 # 环境变量、CLI 与 sources.yaml 加载
│   ├── fetcher.py                # RSS/Atom 抓取、重试、HTML 清洗与日期解析
│   ├── dedup.py                  # URL 标准化哈希 + 标题相似度两级去重
│   ├── summarizer.py             # OpenAI 兼容打分、中文摘要、JSON 容错与降级
│   ├── reporter.py               # 渲染每日 Markdown 日报与幂等更新 INDEX.md
│   └── notifiers/                # 飞书 / Telegram / 企业微信通知适配器
├── tests/
│   └── test_core.py              # 核心逻辑单元测试
├── main.py                       # CLI 入口
├── sources.yaml                  # 分层数据源配置
├── requirements.txt
├── .env.example
└── README.md
```

## 快速开始（本地运行）

### 1. 安装依赖

要求 Python 3.11+：

```bash
pip install -r requirements.txt
```

### 2. 配置 `.env`

```bash
cp .env.example .env
```

按需填入环境变量（**切勿提交 `.env` 到 Git**）：

| 变量名 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `LLM_API_KEY` | 否 | 空 | OpenAI 兼容 API Key；留空时自动进入降级模式 |
| `LLM_BASE_URL` | 否 | `https://api.openai.com/v1` | 接口地址（如 DeepSeek、Gemini OpenAI 兼容端点或中转站） |
| `LLM_MODEL` | 否 | `gpt-4o-mini` | 模型名称 |
| `HOURS_WINDOW` | 否 | `24` | 默认抓取过去 N 小时内的文章 |
| `MAX_ITEMS` | 否 | `45` | 整体送入 LLM 的最大条目数 |
| `DEDUP_TITLE_THRESHOLD` | 否 | `0.78` | 同题标题相似度去重阈值 |
| `SEEN_RETENTION_DAYS` | 否 | `30` | `seen.json` 去重记录保留天数 |
| `REQUEST_TIMEOUT` | 否 | `15` | 单个 RSS 源 HTTP 超时时间（秒） |
| `TIMEZONE` | 否 | `Asia/Shanghai` | 日报文件名与展示时区 |
| `FEISHU_WEBHOOK_URL` | 否 | 空 | 飞书群机器人 Webhook 地址 |
| `FEISHU_WEBHOOK_SECRET` | 否 | 空 | 飞书群机器人加签密钥（可选） |
| `TELEGRAM_BOT_TOKEN` | 否 | 空 | Telegram Bot Token |
| `TELEGRAM_CHAT_ID` | 否 | 空 | Telegram 目标 Chat ID |
| `WECOM_WEBHOOK_URL` | 否 | 空 | 企业微信群机器人 Webhook 地址 |

> **常用 `LLM_BASE_URL` 示例**：
> - OpenAI：`https://api.openai.com/v1`
> - DeepSeek：`https://api.deepseek.com/v1`
> - Gemini（OpenAI 兼容端点）：`https://generativelanguage.googleapis.com/v1beta/openai/`

### 3. CLI 运行方式

```bash
# 干跑测试：真实抓取并生成本地预览报告（跳过 LLM、seen.json、INDEX.md 与推送）
python main.py --dry-run --hours 48

# 正常运行但不推送消息（用于本地调试 LLM 摘要与报告排版）
python main.py --no-push

# 完整运行（抓取 -> 去重 -> AI 总结 -> 归档 -> 推送）
python main.py
```

### 4. 运行单元测试

```bash
python -m unittest discover -s tests -v
```

## GitHub Actions 自动部署

1. 将本仓库推送到你的 GitHub。
2. 打开仓库 **Settings → Secrets and variables → Actions → New repository secret**，按需添加以下 Secrets（未配置的推送通道会自动跳过）：
   - `LLM_API_KEY`（推荐填写，否则将以自动降级模式产出原文列表）
   - `LLM_BASE_URL`
   - `LLM_MODEL`
   - `FEISHU_WEBHOOK_URL`
   - `FEISHU_WEBHOOK_SECRET`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `WECOM_WEBHOOK_URL`
3. 确认 **Settings → Actions → General → Workflow permissions** 已允许 `Read and write permissions`（工作流中也已显式声明 `permissions: contents: write`）。
4. 工作流默认在 `cron: '17 0 * * *'`（北京时间约 `08:17`）自动执行；你也可在 **Actions → Silicon Daily → Run workflow** 中手动触发，并自定义 `hours` 与 `dry_run` 参数。
5. 当日若无新增文章，任务仅记录日志，不生成空日报也不推送打扰消息；仅有 `data/` 实际变更时才会提交 `[skip ci]` commit。

## 管理 `sources.yaml` 数据源

每条数据源配置如下：

```yaml
- name: Google AI Blog
  url: https://blog.google/innovation-and-ai/technology/ai/rss/
  tier: model_api
  lang: en
  max_items: 8
  enabled: false
  note: Google 官方 AI 产品动态（可按需开启）
```

- **开启预置扩展源**：将对应条目的 `enabled: false` 改为 `enabled: true` 即可（无需改代码）。
- **新增自定义源**：在 `sources:` 列表下追加相同字段项，建议先验证 URL 返回合法 RSS/Atom XML 且近 60 天有更新。
- **单源容错说明**：海外 GitHub Actions Runner 访问部分中文源可能偶尔超时或被拦截；单个源失败、403 或 XML 异常仅记录警告日志，不会影响其余源的采集与日报生成。
- **已自动停用记录**：`机器之心`（`https://www.jiqizhixin.com/rss`）在 2026-12-28 实测返回 HTML 商业引导页而非 RSS XML，已在 `sources.yaml` 中标记为 `enabled: false`。
