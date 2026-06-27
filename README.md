# Price-Monitor

**京东商品价格监控**

[![License](https://img.shields.io/badge/license-GPLv3-yellowgreen.svg)]()
[![Poweredby](https://img.shields.io/badge/Powered%20by-playwright-green.svg)]()
[![Poweredby](https://img.shields.io/badge/Powered%20by-selenium-green.svg)]()

## 简介

该项目用于学习爬虫源于(https://github.com/qqxx6661/Price-monitor）用户自行设定指定商品的监控价格，运行脚本周期性爬取价格数据。当商品价格降至用户设定的目标价（或折扣力度超过阈值）时，自动发送邮件提醒。

## 原项目

本项目 fork 自 [qqxx6661/Price-monitor](https://github.com/qqxx6661/Price-monitor)，再次感谢原作者的开源贡献。

## 本仓库改动

| 类别 | 内容 |
| --- | --- |
| **新增** | `crawler_playwright.py` — Playwright 异步爬虫，替代 Selenium，支持 Edge 免下载、pageConfig 名称提取、route 拦截价格 API、反检测注入 |
| **新增** | `sql_operator.check_user_price_reasonable()` — 首次爬取时自动判断用户目标价是否合理（已低于目标 / 低于历史最低 / 疑似输入错误） |
| **新增** | `consumer_jd_crawl.mail_fill_reasonability()` — 目标价不合理时自动发送提醒邮件 |
| **重构** | `README.md` — 补充项目架构图、数据流、反反爬措施一览、快速开始指南 |
| **诊断** | 京东当前反爬体系完整诊断（TLS 指纹 + JS fetch 劫持 + DOM 剥离）并文档化 |

**声明：本脚本没有涉及京东账号登录，没有抓取任何京东敏感信息，仅在手动执行一次脚本时读取京东公开商品页面的商品名称和价格。如有任何敏感侵权问题，请联系我删除。**

---

## 项目架构

```
用户 (Web/CLI)
  │  添加监控商品: item_id + 期望价格
  │  写入 MySQL (pm_monitor_item 表)
  ▼
┌──────────────────────────────────────────────────────────┐
│  producer_jd_crawl.py                                     │
│  定时任务触发 → 推送爬取任务到 RabbitMQ 队列 "jd_crawl"       │
└────────────────────────┬─────────────────────────────────┘
                         │
                         ▼
┌──────────────────────────────────────────────────────────┐
│  consumer_jd_crawl.py  (常驻进程)                         │
│                                                          │
│  1. 从队列取任务                                          │
│  2. 调 Crawler 爬商品页 → {name, price, plus_price, subtitle} │
│  3. 写入 MySQL (价格变动时自动计算折扣)                     │
│  4. 首次爬取 → 检查目标价是否合理 → 不合理则发提醒邮件       │
│  5. 判断是否触发降价提醒 → 需要时推入 "mail" 队列            │
└────────────────────────┬─────────────────────────────────┘
                         │
                         ▼
┌──────────────────────────────────────────────────────────┐
│  consumer_mail.py  (常驻进程)                             │
│  从 "mail" 队列取消息 → SMTP_SSL 发送降价邮件 → 标记已通知   │
└──────────────────────────────────────────────────────────┘
```

### 数据流

```
用户设定: "iPhone 降到 5000 以下通知我"
  │
  ├── pm_monitor_item 表: user_price=5000, is_alert=1
  │
  ├── 定时任务 → producer → RabbitMQ
  │
  ├── consumer 爬取: price=4799
  │     │
  │     ├── 首次爬取? → 目标价合理性检查 (新增)
  │     │     不合理 → 发合理性提醒邮件
  │     │
  │     └── price(4799) < user_price(5000)
  │           → 触发降价提醒邮件
  │           → is_alert 改为 0
  │
  └── 下次定时任务再次触发...
```

---

## 核心模块

### Crawler 爬虫层 — 三种实现

| 文件 | 技术栈 | 状态 | 推荐 |
| --- | --- | --- | --- |
| `crawler_playwright.py` | Playwright + Edge/Chromium + pageConfig + route拦截 | **新建** | ✅ 推荐 |
| `crawler_selenium.py` | Selenium + ChromeDriver + XPath | 原版 | 可用 |
| `crawler_js.py` | requests 直连京东 API | 接口已失效 | 参考 |

两个类下方都有测试代码，可调试，支持 http/https 代理接入。

代码包含：商品名称、价格、副标题、PLUS 价格、历史最高最低价。

> 由于电商经常更新接口，Crawler 代码具有时效性，若发现代码报错可自行尝试修改。

### 目标价合理性检查 (新增)

首次爬取成功后，自动判断用户设定的目标价是否合理：

| 检查项 | 触发条件 | 通知场景 |
| --- | --- | --- |
| 已低于目标 | `当前售价 ≤ 目标价` | 当前已可入手，建议调整目标或直接购买 |
| 低于历史最低 | `目标价 < 历史最低价` | 短期内难以达到，建议参考历史价格调整 |
| 疑似输入错误 | `目标价 < 当前价 × 30%` | 差距过大，请确认是否输入有误 |

检查逻辑位于 `sql_operator.py → check_user_price_reasonable()`，通过后才会进入正常的降价提醒流程。

---

## 反反爬措施

| 层次 | 措施 | 文件 | 防御目标 |
| --- | --- | --- | --- |
| **网络** | IP 代理池轮换（Redis / 芝麻代理） | `proxy.py` | IP 封禁 |
| **网络** | UA 随机化（27 条，含搜索引擎 Bot） | `proxy.py` | UA 指纹 |
| **网络** | 失败重试 + 自动换代理 | `consumer_jd_crawl.py` | 单次封禁 |
| **浏览器** | 禁用图片/字体资源加载 | `crawler_selenium.py` / `crawler_playwright.py` | 请求量风控 |
| **浏览器** | Headless + no-sandbox | `crawler_selenium.py` | 环境检测 |
| **浏览器** | `navigator.webdriver` 抹除 + `--disable-blink-features` | `crawler_playwright.py` | 自动化标记检测 |
| **身份** | 全程不登录 | 全局 | 账号风控 |

> ⚠️ 京东已部署多层反爬：TLS 指纹检测、JS 风控拦截（`risk/handler.js` 劫持 `fetch`）、DOM 内容剥离。直接调用 `p.3.cn` 价格 API 会被 `ConnectionReset`。**使用住宅代理是当前环境获取价格的前提。**

---

## 快速开始

### 环境要求

- Python 3.10+
- RabbitMQ（消息队列）
- MySQL（数据存储）
- Edge 或 Chrome 浏览器（Playwright / Selenium 需要）

### 安装依赖

```bash
pip install -r requirements.txt

# Playwright 版推荐使用系统 Edge（免下载 Chromium）
# 如需使用 Playwright 自带 Chromium:
# playwright install chromium
```

### 配置

编辑 `PriceMonitor/CONFIG.py`：

```python
# 代理策略: 0=直连  1=Redis代理池  2=芝麻代理
PROXY_CRAWL = 0

# RabbitMQ 地址
RABBIT_MQ_HOST = 'localhost'

# MySQL 连接
MYSQL_HOST = 'localhost'
MYSQL_USER = 'root'
MYSQL_PASSWORD = 'root'

# 触发阈值: 折扣 ≤ 7折 时发提醒
DISCOUNT_LIMIT = 0.7
```

编辑 `PriceMonitor/mailbox.txt`（三行）：

```
your_email@qq.com        # 发件邮箱
your_smtp_password        # SMTP 密码/授权码
smtp.qq.com              # SMTP 服务器
```

### 运行

```bash
# 1. 启动爬取消费端（常驻）
python -m PriceMonitor.consumer_jd_crawl

# 2. 启动邮件消费端（常驻）
python -m PriceMonitor.consumer_mail

# 3. 推送爬取任务（定时执行）
python -m PriceMonitor.producer_jd_crawl
```

### 测试单个商品

```bash
# Selenium 版
python -m PriceMonitor.crawler_selenium

# Playwright 版
python -m PriceMonitor.crawler_playwright
```

### 对接代理

```python
from proxy import Proxy
from crawler_playwright import Crawler
import asyncio

async def main():
    p = Proxy()
    _, proxy_ip = p.get_proxy()          # 从 Redis 代理池取 IP
    async with Crawler(proxy={"server": proxy_ip["https"]}) as c:
        result = await c.get_jd_item("商品ID")
        print(f"{result['name']}: ¥{result['price']}")

asyncio.run(main())
```

---

## 文件结构

```
Price-monitor/
├── PriceMonitor/
│   ├── crawler_playwright.py    # 新建: Playwright 爬虫
│   ├── crawler_selenium.py      # 原版: Selenium 爬虫
│   ├── crawler_js.py            # 原版: requests API 爬虫
│   ├── proxy.py                 # 代理池模块 (Redis / 芝麻)
│   ├── CONFIG.py                # 全局配置
│   ├── mail.py                  # SMTP 邮件发送
│   ├── mailbox.txt              # 邮箱账号密码 (不入 git)
│   ├── producer_jd_crawl.py     # 爬取任务生产者
│   ├── producer_mail.py         # 邮件任务生产者
│   ├── consumer_jd_crawl.py     # 爬取消费端 (含合理性检查)
│   ├── consumer_mail.py         # 邮件消费端
│   └── database/
│       ├── sql_operator.py      # 数据库操作 (含合理性检查)
│       └── model/               # ORM 模型
│           ├── pm_user.py
│           ├── pm_monitor_item.py
│           └── pm_mail_record.py
├── docs/
├── requirements.txt
└── README.md
```

---

## 更新日志

| 日期 | 内容 |
| --- | --- |
| 2020.02 | 项目初始版本：Selenium 爬虫 + 代理池 + 邮件提醒 |
| 2025.06 | 新增 Playwright 爬虫 (`crawler_playwright.py`) — 异步架构、Edge 免下载、pageConfig 名称提取、反检测注入 |
| 2025.06 | 新增目标价合理性检查 — 首次爬取自动判断用户设定价格是否合理，不合理自动发送提醒邮件 |
| 2025.06 | 诊断京东当前反爬体系：TLS 指纹 + JS fetch 劫持 + DOM 剥离，文档化应对方案 |
