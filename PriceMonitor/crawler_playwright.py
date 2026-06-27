#!/usr/bin/env python3
# coding=utf-8
"""
京东商品价格爬虫 — Playwright 版
沿用原项目 crawler_selenium.py 的思路，升级为 Playwright 异步驱动。

核心改进：
  1. 商品名称 → 直接从 pageConfig 内嵌 JSON 提取（绕过 DOM 反爬）
  2. 价格       → 浏览器原生 route 拦截 p.3.cn API 响应（绕过 JS 层 fetch 劫持）
  3. 代理       → 无缝对接原项目 proxy.py 的 Redis/芝麻代理池
  4. 反检测     → navigator.webdriver 抹除 + Chrome 标记伪装 + 图片拦截加速
"""
import asyncio
import json
import logging
import re
import time
from json import decoder

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout


class Crawler(object):
    """京东商品信息爬虫，使用 Playwright 驱动 Chromium / Edge"""

    def __init__(self, proxy=None):
        """
        :param proxy: Playwright 代理格式 {'server': 'http://user:pass@host:port'}
                      留空则直连。支持对接原项目 proxy.py 的 Proxy 类：
                      >>> from proxy import Proxy
                      >>> p = Proxy()
                      >>> header, proxy_ip = p.get_proxy()
                      >>> proxy_cfg = {'server': proxy_ip['https']}
        """
        self.proxy = proxy
        self._playwright = None
        self.browser = None
        self.context = None
        self._price_cache = {}  # 一次浏览器会话内的价格缓存

    # ── 上下文管理器：自动管理浏览器生命周期 ──────────────────────

    async def __aenter__(self):
        self._playwright = await async_playwright().start()

        launch_args = {
            "headless": True,
            "args": [
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--ignore-certificate-errors",
                "--disable-blink-features=AutomationControlled",
            ],
        }
        if self.proxy:
            launch_args["proxy"] = self.proxy
            logging.info("Playwright using proxy: %s", self.proxy.get("server"))

        # 优先使用系统 Edge（免下载 182MB Chromium）
        try:
            self.browser = await self._playwright.chromium.launch(
                channel="msedge", **launch_args
            )
            logging.info("Using system Edge browser")
        except Exception:
            self.browser = await self._playwright.chromium.launch(**launch_args)
            logging.info("Using Playwright bundled Chromium")

        self.context = await self.browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )

        # 注入反检测脚本
        await self.context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
            window.chrome = { runtime: {} };
        """)

        # 屏蔽图片/字体等静态资源，大幅提速
        await self.context.route(
            lambda url: any(
                url.endswith(ext) for ext in
                (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".woff", ".woff2")
            ),
            lambda route: route.abort(),
        )
        return self

    async def __aexit__(self, *args):
        if self.browser:
            await self.browser.close()
        if self._playwright:
            await self._playwright.stop()

    # ── 商品信息爬取（主方法）──────────────────────────────────

    async def get_jd_item(self, item_id):
        """
        爬取京东商品页。
        返回: {"name", "price", "plus_price", "subtitle"}

        数据来源:
          - name:       pageConfig.product.name（页面内嵌 JS 配置）
          - price:      route 拦截 p.3.cn/prices/mgets 的 JSON 响应
          - plus_price: DOM XPath 或 pageConfig
          - subtitle:   DOM XPath 或 pageConfig
        """
        item_info_dict = {"name": None, "price": None, "plus_price": None, "subtitle": None}
        url = f"https://item.jd.com/{item_id}.html"

        # 每个 item_id 一个独立 page
        page = await self.context.new_page()

        # ── 注册价格 API 拦截（在 goto 之前） ──
        price_raw = {}

        async def intercept_price(route):
            if "p.3.cn/prices" in route.request.url:
                logging.debug("拦截到价格请求: %s", route.request.url)
                try:
                    response = await route.fetch()
                    body = await response.text()
                    body_clean = body.strip()
                    if body_clean.startswith("["):
                        price_raw["data"] = json.loads(body_clean)
                    else:
                        inner = re.sub(r"^[^(]*\(", "", body_clean)
                        inner = re.sub(r"\)$", "", inner)
                        price_raw["data"] = json.loads(inner)
                    logging.info("价格 API 响应: %s", price_raw["data"])
                    await route.fulfill(response=response)
                except Exception as e:
                    logging.warning("价格 API 解析失败: %s", e)
                    price_raw["error"] = str(e)
                    await route.continue_()
            else:
                await route.continue_()

        await page.route("**/p.3.cn/**", intercept_price)

        # ── 访问页面 ──
        try:
            logging.info("Crawl: %s", url)
            await page.goto(url, wait_until="networkidle", timeout=60000)
        except PlaywrightTimeout:
            logging.warning("页面加载超时，尝试用已有内容提取...")
        await asyncio.sleep(2)  # 额外等待 JS 渲染

        # ── 1. 提取商品名称（pageConfig 方案，已验证可行） ──
        try:
            name = await page.evaluate("() => window.pageConfig?.product?.name")
            if name:
                item_info_dict["name"] = name.strip()
                logging.info("名称(pageConfig): %s", item_info_dict["name"])
        except Exception as e:
            logging.warning("pageConfig 提取名称失败: %s", e)

        # 如果 pageConfig 失败，回退到 XPath
        if not item_info_dict["name"]:
            try:
                name = await page.text_content("//*[@class='sku-name']", timeout=3000)
                item_info_dict["name"] = name.strip() if name else None
                logging.info("名称(XPath sku-name): %s", item_info_dict["name"])
            except PlaywrightTimeout:
                pass

        # ── 2. 提取价格（route 拦截的 p.3.cn 响应） ──
        if price_raw.get("data"):
            price_list = price_raw["data"]
            if isinstance(price_list, list) and len(price_list) > 0:
                item_info_dict["price"] = price_list[0].get("p")
                # 部分响应包含 op (原价) 和 p (现价)
                if price_list[0].get("op"):
                    item_info_dict["plus_price"] = price_list[0].get("op")
                logging.info("价格(API): %s", item_info_dict["price"])

        # ── 3. 如果 API 没拦截到，尝试 DOM XPath ──
        if not item_info_dict["price"]:
            price_selectors = [
                ("//*[@class='p-price']/span[2]", "p-price/span[2]"),
                ("//span[contains(@class,'price')]", "class~=price"),
                ("//div[contains(@class,'price')]//span[contains(text(),'¥')]", "div.price>span"),
            ]
            for sel, label in price_selectors:
                try:
                    text = await page.text_content(sel, timeout=2000)
                    if text and text.strip():
                        nums = re.findall(r"\d+\.?\d*", text)
                        if nums:
                            item_info_dict["price"] = nums[0]
                            logging.info("价格(DOM %s): %s", label, nums[0])
                            break
                except PlaywrightTimeout:
                    continue

        # ── 4. 提取 PLUS 价格 ──
        if not item_info_dict.get("plus_price"):
            try:
                plus = await page.text_content("//*[@class='p-price-plus']", timeout=2000)
                if plus:
                    nums = re.findall(r"\d+\.?\d*", plus)
                    item_info_dict["plus_price"] = nums[0] if nums else None
            except PlaywrightTimeout:
                pass

        # ── 5. 提取副标题 ──
        for sel in ["//*[@id='p-ad']", "//*[@class='name-s']"]:
            try:
                sub = await page.text_content(sel, timeout=2000)
                if sub and sub.strip():
                    item_info_dict["subtitle"] = sub.strip()
                    break
            except PlaywrightTimeout:
                continue

        logging.info("Crawl 结果: %s", item_info_dict)
        await page.close()
        return item_info_dict

    # ── 惠惠历史价格（与 Selenium 原版一致） ──────────────────

    async def get_huihui_item(self, item_id):
        """
        从惠惠助手获取历史最高/最低价。
        注意：该接口可能因域名/证书变更而失效，返回 None 时请忽略。
        """
        huihui_info_dict = {"max_price": None, "min_price": None}
        url = f"https://zhushou.huihui.cn/productSense?phu=https://item.jd.com/{item_id}.html"
        page = await self.context.new_page()

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            for _ in range(10):
                try:
                    body_text = await page.text_content("body", timeout=2000)
                    if body_text and body_text.strip() and body_text.strip() != "{}":
                        break
                except PlaywrightTimeout:
                    pass
                await asyncio.sleep(1)

            body_text = await page.text_content("body")
            info = json.loads(body_text)
            huihui_info_dict = {"max_price": info.get("max"), "min_price": info.get("min")}
            logging.info("惠惠历史价: %s", huihui_info_dict)

        except decoder.JSONDecodeError:
            logging.warning("惠惠接口返回非 JSON")
        except PlaywrightTimeout:
            logging.warning("惠惠接口超时")
        except Exception as e:
            logging.warning("惠惠接口异常: %s", e)
        finally:
            await page.close()

        return huihui_info_dict


# ── 测试入口 ──────────────────────────────────────────────────

async def main():
    logging.basicConfig(
        format="%(asctime)s | %(levelname)s | %(filename)s:%(lineno)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging.INFO,
    )
    start = time.time()

    # ---- 方式1: 直连（当前环境受京东风控限制，价格可能为 None） ----
    async with Crawler() as c:
        item_id = "100026959194"
        result = await c.get_jd_item(item_id)
        print("\n" + "=" * 40)
        print(f"  商品ID:   {item_id}")
        print(f"  名称:     {result['name']}")
        print(f"  价格:     ¥{result['price']}" if result["price"] else "  价格:     获取失败（需代理）")
        print(f"  PLUS价:   ¥{result['plus_price']}" if result["plus_price"] else "  PLUS价:   -")
        print(f"  副标题:   {result['subtitle']}")
        print("=" * 40)

        huihui = await c.get_huihui_item(item_id)
        if huihui["max_price"]:
            print(f"  历史最高: ¥{huihui['max_price']}")
            print(f"  历史最低: ¥{huihui['min_price']}")

    # ---- 方式2: 对接原项目代理池（示例，需实际代理服务） ----
    # from proxy import Proxy
    # p = Proxy()
    # header, proxy_ip = p.get_proxy()
    # async with Crawler(proxy={"server": proxy_ip["https"]}) as c:
    #     result = await c.get_jd_item("100026959194")

    end = time.time()
    print(f"\n执行时间: {end - start:.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
