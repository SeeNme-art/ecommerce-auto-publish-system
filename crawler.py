"""网商园列表或详情 → 校验后的单品资料。演示站点与真实站点共享解析代码。"""
import hashlib
import io
import os
import re
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urljoin, parse_qs

from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from playwright.sync_api import sync_playwright, Error as BrowserError
from samples import mock_site, LIST_URL

CARD = '.goods-box .goods-title a[href*="item.htm"], .goods-box a[href*="item.htm"], .item a[href*="item.htm"]'
MAX_PAGES_PER_BATCH = 50
SELECT = {
    "title": '.item-mb a, h1, .goods-title, .item-title, .product-title, meta[property="og:title"]',
    "price": 'span.p_price, span.J_p_price, [itemprop="price"], .pifa-price, .goods-price .price, .price, meta[property="product:price:amount"]',
    "stock": '.stock, .inventory, .goods-stock, [data-stock]',
    "desc": '.goods-desc, .item-desc, .description, .detail-content, .product-detail, .detail, meta[name="description"]',
    "main": '.wsy-booth img, .tb-main-pic img, .main-image img, img.main-image, .gallery img, .goods-img img, .swiper-slide img, meta[property="og:image"]',
    "detail": '#J_DivItemDesc img, .floor-loading img, .detail img, .product-detail img, .detail-content img, .item-desc img, .goods-detail img',
}


def allowed(url, demo=False, assets=False):
    u = urlsplit(url)
    host = u.hostname or ""
    if u.scheme != "https" or u.port not in (443, None) or u.username is not None:
        return False
    if demo:
        return host == "catalog.invalid"
    extra = {x.strip().lower() for x in os.getenv("WSY_CDN", "").split(",") if x.strip()}
    return host == "wsy.com" or host.endswith(".wsy.com") or (assets and host in extra)


def canonical(url):
    u = urlsplit(url)
    num = parse_qs(u.query).get("id", [""])[0]
    if u.path.endswith("/item.htm") and num.isdigit():
        return f"https://{u.hostname}/item.htm?id={num}"
    return url.split("#")[0]


def product_id(url):
    return hashlib.sha256(canonical(url).encode()).hexdigest()[:20]


def clean(text):
    return " ".join(str(text or "").split())


def selector(key, demo):
    return SELECT[key] if demo else os.getenv("WSY_"+key.upper()) or SELECT[key]


def normalize_keywords(keyword="", keywords=None):
    raw = keywords if keywords is not None else ([keyword] if keyword else [])
    out = []
    for item in raw:
        for part in re.split(r"[,，\n]+", str(item or "")):
            text = part.strip()
            if text and text not in out:
                out.append(text)
    return out


def match_keywords(text, keyword="", *, keywords=None, logic="and"):
    terms = normalize_keywords(keyword, keywords)
    if not terms:
        return True
    haystack = str(text or "").lower()
    if logic == "or":
        return any(term.lower() in haystack for term in terms)
    return all(term.lower() in haystack for term in terms)


def links(html, base, keyword="", demo=False, *, keywords=None, keyword_logic="and"):
    soup = BeautifulSoup(html, "html.parser")
    seen = set()
    for node in soup.select(CARD):
        href = canonical(urljoin(base, node["href"]))
        name = clean(node.get_text(" ", strip=True) or node.get("title"))
        if name and match_keywords(name, keyword, keywords=keywords, logic=keyword_logic) and allowed(href, demo) and href not in seen:
            seen.add(href)
            yield href


def parse_detail(html, url, demo=False):
    soup = BeautifulSoup(html, "html.parser")

    def nodes(key):
        for css in selector(key, demo).split(","):
            yield from soup.select(css.strip())

    def field(key):
        for node in nodes(key):
            value = clean(node.get("content") or node.get("data-stock") or node.get_text(" ", strip=True))
            if value:
                return value
        return ""

    def picture(key, skip=None):
        for node in nodes(key):
            for attr in ("data-original", "data-src", "data-lazy", "src", "content"):
                if node.get(attr):
                    path = urljoin(url, node[attr].strip())
                    if path != skip and allowed(path, demo, assets=True):
                        return path
        raise ValueError("未识别到独立的主图和详情图，请核对选择器、登录状态和图片域名")

    def wsy_specs():
        parts = []
        for css in (".item-info", ".J_Prop_Color", ".item-main-c-l .li"):
            for node in soup.select(css):
                txt = clean(node.get_text(" ", strip=True))
                if txt and txt not in parts:
                    parts.append(txt)
                if len(parts) >= 12:
                    break
        return "；".join(parts)

    title, price, stock = (field(k) for k in ("title", "price", "stock"))
    specs = "" if (not demo and os.getenv("WSY_DESC")) else wsy_specs()
    desc = specs or field("desc")
    if not title or not desc:
        raise ValueError("标题或描述缺失，请检查详情页或登录状态")
    m = re.fullmatch(r"(?:批发价|售价|价格)?[\s:：￥¥]*([0-9]+(?:\.[0-9]{1,2})?)\s*元?", price)
    if not m or not 0 < Decimal(m[1]) <= 99999999:
        raise ValueError("价格缺失、为区间或有多种规格，请选择明确单价的商品")
    count = re.fullmatch(r"(?:库存|剩余)?[\s:：]*([0-9]+)\s*件?", stock)
    main = picture("main")
    return dict(id=product_id(url), url=url, demo=demo, source_title=title[:180],
                source_desc=desc[:1200], price=f"{Decimal(m[1]):.2f}",
                stock=int(count[1]) if count else None,
                photos=[main, picture("detail", main)])


def jpeg(raw, *, detail_crop=False):
    if not raw or len(raw) > 12_000_000:
        raise ValueError("图片为空或超过 12 MB")
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 32_000_000:
            raise ValueError("图片像素过多")
        image = ImageOps.exif_transpose(image).convert("RGB")
        if detail_crop:
            w, h = image.size
            dx, dy = max(1, w // 6), max(1, h // 6)
            image = image.crop((dx, dy, max(dx + 1, w - dx), max(dy + 1, h - dy)))
        image.thumbnail((1800, 1800))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=90)
        return output.getvalue()


@contextmanager
def browser(headless=True):
    with sync_playwright() as pw:
        channel = os.getenv("BROWSER_CHANNEL")
        for option in ([channel] if channel else ["chrome", "msedge", None]):
            try:
                instance = pw.chromium.launch(channel=option, headless=headless)
                break
            except BrowserError:
                continue
        else:
            raise RuntimeError("无法启动浏览器，检查 Chrome/Edge 或运行 python -m playwright install chromium")
        try:
            yield instance
        finally:
            instance.close()


STATE = Path(__file__).resolve().parent / "data" / "wsy-session.json"


def login_wsy():
    """只保存用户在专用窗口中手动登录的网商园状态。"""
    with sync_playwright() as pw:
        channel = os.getenv("BROWSER_CHANNEL") or ("chrome" if os.name == "nt" else None)
        instance = pw.chromium.launch(channel=channel, headless=False)
        try:
            ctx = instance.new_context()
            page = ctx.new_page()
            page.goto("https://cs.wsy.com/", wait_until="domcontentloaded")
            if input("在浏览器完成网商园登录后，输入 保存 并回车，其他输入取消：") == "保存":
                raw_state = ctx.storage_state()
                filtered = {
                    "cookies": [
                        c for c in raw_state.get("cookies", [])
                        if allowed("https://" + c.get("domain", "").lstrip("."))
                    ],
                    "origins": [
                        a for a in raw_state.get("origins", [])
                        if allowed(a.get("origin", ""))
                    ],
                }
                STATE.parent.mkdir(exist_ok=True)
                import json
                STATE.write_text(json.dumps(filtered), encoding="utf-8")
        finally:
            instance.close()


def parse_total_pages(html):
    """从网商园分页栏解析总页数（支持 div.beo-pagination 的“共X页”及页码按钮）。"""
    soup = BeautifulSoup(html, "html.parser")
    pager = soup.select_one(".beo-pagination")
    text = clean(pager.get_text(" ", strip=True)) if pager else ""
    if text:
        m = re.search(r"共\s*(\d+)\s*页", text)
        if m:
            return max(1, int(m.group(1)))
        nums = [int(x) for x in re.findall(r"\b\d+\b", text)]
        if nums:
            return max(nums)
    full_text = clean(soup.get_text(" ", strip=True))
    m2 = re.search(r"共\s*(\d+)\s*页", full_text)
    if m2:
        return max(1, int(m2.group(1)))
    return 1


def extract_public_cards(html, base):
    """提取网商园公开列表页卡片（标题/档口、单价、商品图），用于未登录时的兼容回退。"""
    soup = BeautifulSoup(html, "html.parser")
    cards = {}
    for box in soup.select(".goods-box, .item"):
        a = box.select_one('a[href*="item.htm"]')
        if not a or not a.get("href"):
            continue
        href = canonical(urljoin(base, a["href"]))
        if not allowed(href, demo=False):
            continue
        text = clean(box.get_text(" ", strip=True))
        m_price = re.search(r"[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)", text)
        if not m_price:
            continue
        img = box.select_one("img")
        img_url = ""
        if img:
            for attr in ("data-original", "data-src", "data-lazy", "src"):
                val = (img.get(attr) or "").strip()
                if val and not val.startswith("data:"):
                    cand = urljoin(base, val)
                    if allowed(cand, demo=False, assets=True):
                        img_url = cand
                        break
        if not img_url:
            continue
        raw_title = clean(a.get("title") or a.get_text(" ", strip=True))
        shop = re.sub(r"[￥¥]\s*[0-9]+(?:\.[0-9]{1,2})?.*$", "", text).strip(" |\ue6a5")
        item_num = parse_qs(urlsplit(href).query).get("id", [""])[0]
        title = raw_title or (f"网商园男装新款 {shop}".strip() if shop else f"网商园男装商品 {item_num}")
        cards[href] = {
            "id": product_id(href),
            "url": href,
            "demo": False,
            "source_title": title[:180],
            "source_desc": (
                f"来源档口：{shop or '网商园货源'}，货号 ID：{item_num}，参考批发价 ￥{Decimal(m_price[1]):.2f}。"
                "（当前为网商园未登录公开列表模式采集；点击右上角「登录网商园」后可抓取完整详情文案、多图与库存。）"
            ),
            "price": f"{Decimal(m_price[1]):.2f}",
            "stock": None,
            "photos": [img_url],
            "public_fallback": True,
        }
    return cards


class Catalog:
    def __init__(self, instance, demo):
        self.demo = demo
        self.public_cards = {}
        state = STATE if not demo and STATE.is_file() else None
        self.ctx = instance.new_context(service_workers="block", storage_state=state)
        self.ctx.set_default_timeout(15000)
        if demo:
            self.pictures = mock_site(self.ctx)
        else:
            def restrict(route):
                req = route.request
                if allowed(req.url, assets=not req.is_navigation_request()):
                    route.continue_()
                else:
                    route.abort()
            self.ctx.route("**/*", restrict)
        self.page = self.ctx.new_page()
        self.list_error = ""
        if not demo:
            self.page.on("response", self.notice)

    def notice(self, response):
        if urlsplit(response.url).path not in ("/jsondata/todaynew/goods-all.json", "/jsondata/search/goods.json"):
            return
        try:
            body = response.json()
        except (ValueError, BrowserError):
            return
        if isinstance(body, dict) and str(body.get("status")) in {"401", "403", "500"}:
            self.list_error = f"网商园返回业务状态 {body['status']}，{str(body.get('message') or '无法加载')[:70]}。可改试 https://www.wsy.com/ 或点击「登录网商园」后重试。"

    def _visit_on(self, page, url):
        if not allowed(url, self.demo):
            raise ValueError("仅接受 HTTPS 网商园链接")
        result = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if not result or result.status >= 400 or not allowed(page.url, self.demo):
            raise ValueError("网页无法访问，请核对链接、权限或网络")

    def visit(self, url):
        self._visit_on(self.page, url)

    def _collect_page_links(self, html, page_url, keyword, keywords, keyword_logic):
        if not self.demo:
            self.public_cards.update(extract_public_cards(html, page_url))
        found = list(links(html, page_url, keyword, self.demo, keywords=keywords, keyword_logic=keyword_logic))
        if not found and not self.demo and self.public_cards:
            # 公开首页卡片常仅展示档口名和价格；若列表标题未命中，尝试匹配公开卡片标题或交给详情页二次校验。
            return [
                href for href, card in self.public_cards.items()
                if match_keywords(card["source_title"], keyword, keywords=keywords, logic=keyword_logic)
            ] or list(self.public_cards.keys())
        return found

    def _turn_next_page(self, list_page, prev_sig):
        nxt = list_page.locator('.beo-pagination a.a-jump:text-is("下一页"), a.a-jump:text-is("下一页"), a:text-is("下一页"), button:text-is("下一页")').first
        if not nxt.count():
            return False
        cls = (nxt.get_attribute("class") or "").lower()
        parent_cls = ""
        try:
            parent_cls = (nxt.locator("xpath=..").get_attribute("class") or "").lower()
        except BrowserError:
            pass
        if "disabled" in cls or "disabled" in parent_cls or nxt.get_attribute("disabled") is not None:
            return False
        try:
            nxt.scroll_into_view_if_needed(timeout=3000)
            nxt.click(timeout=5000)
        except BrowserError:
            return False
        # 等待新页面商品链接刷新（支持无刷新 AJAX 翻页和 URL 跳转翻页）
        for _ in range(16):
            list_page.wait_for_timeout(350)
            try:
                cur_links = list(links(list_page.content(), list_page.url, "", self.demo))
            except BrowserError:
                return False
            cur_sig = tuple(cur_links[:5])
            if cur_sig and cur_sig != prev_sig:
                return True
        return False

    def _jump_to_page(self, list_page, target_page, prev_sig):
        if target_page <= 1:
            return True
        inp = list_page.locator('.beo-pagination input, input[class*="jump"], input[class*="page"]').first
        if not inp.count():
            inp = list_page.locator('xpath=//*[contains(text(),"跳转到")]/following::input[1]').first
        btn = list_page.locator('.beo-pagination a:text-is("确定"), .beo-pagination button:text-is("确定"), a:text-is("确定"), button:text-is("确定")').first
        if not inp.count() or not btn.count():
            raise ValueError("当前页面未检测到跳页控件，暂不支持直接跳到指定页码")
        inp.scroll_into_view_if_needed(timeout=3000)
        inp.fill(str(target_page))
        btn.click(timeout=5000)
        for _ in range(20):
            list_page.wait_for_timeout(350)
            try:
                cur_marker = list_page.locator(".beo-pagination li.cur").first
                if cur_marker.count() and clean(cur_marker.inner_text()) == str(target_page):
                    list_page.wait_for_timeout(300)
                    return True
                cur_links = list(links(list_page.content(), list_page.url, "", self.demo))
                if cur_links and tuple(cur_links[:5]) != prev_sig:
                    return True
            except BrowserError:
                return False
        raise ValueError(f"未能跳转到第 {target_page} 页，请确认目标页码未超过总页数")

    def scan_pages(self, url):
        if urlsplit(url).path.endswith("/item.htm"):
            return {
                "status": "scanned",
                "url": canonical(url),
                "total_pages": 1,
                "paginated": False,
                "max_pages_limit": MAX_PAGES_PER_BATCH,
                "message": "这是单个商品详情页（共 1 页，无需分批翻页）",
            }
        self.list_error = ""
        list_page = self.ctx.new_page()
        if not self.demo:
            list_page.on("response", self.notice)
        try:
            self._visit_on(list_page, url)
            try:
                list_page.locator(CARD).first.wait_for(state="attached")
            except BrowserError as exc:
                raise ValueError(self.list_error or "未加载商品列表，请确认链接与网商园登录状态") from exc
            list_page.wait_for_timeout(800)
            total = parse_total_pages(list_page.content())
            return {
                "status": "scanned",
                "url": url,
                "total_pages": total,
                "paginated": total > 1,
                "max_pages_limit": MAX_PAGES_PER_BATCH,
                "message": (
                    f"扫描完成：识别到该列表共 {total} 页（后端单批上限 {MAX_PAGES_PER_BATCH} 页）"
                    if total > 1
                    else "扫描完成：当前页面未检测到分页栏（共 1 页）"
                ),
            }
        finally:
            try:
                list_page.close()
            except BrowserError:
                pass

    def collect(self, url, keyword="", *, keywords=None, keyword_logic="and", start_page=1, max_pages=1):
        if urlsplit(url).path.endswith("/item.htm"):
            yield canonical(url)
            return
        self.list_error = ""
        list_page = self.ctx.new_page()
        if not self.demo:
            list_page.on("response", self.notice)
        try:
            self._visit_on(list_page, url)
            try:
                list_page.locator(CARD).first.wait_for(state="attached")
            except BrowserError as exc:
                raise ValueError(self.list_error or "未加载商品列表，请确认页面、登录状态和权限，或使用商品详情链接") from exc
            start_page = max(1, int(start_page))
            max_pages = max(1, int(max_pages))
            if start_page > 1:
                init_links = list(links(list_page.content(), list_page.url, "", self.demo))
                self._jump_to_page(list_page, start_page, tuple(init_links[:5]))
            emitted = set()
            for page_idx in range(max_pages):
                html = list_page.content()
                all_page_links = list(links(html, list_page.url, "", self.demo))
                page_sig = tuple(all_page_links[:5])
                for href in self._collect_page_links(html, list_page.url, keyword, keywords, keyword_logic):
                    if href not in emitted:
                        emitted.add(href)
                        yield href
                if page_idx + 1 >= max_pages:
                    break
                if not self._turn_next_page(list_page, page_sig):
                    break
        finally:
            try:
                list_page.close()
            except BrowserError:
                pass

    def _download_one(self, path, referer):
        if self.demo:
            return self.pictures[urlsplit(path).path]
        response = self.ctx.request.get(path, headers={"Referer": referer}, max_redirects=0)
        try:
            if not response.ok:
                raise ValueError(f"图片下载失败，HTTP {response.status}")
            return response.body()
        finally:
            response.dispose()

    def fetch(self, url):
        self.visit(url)
        cur_low = self.page.url.lower()
        if not self.demo and ("member/login" in cur_low or "sd_logout" in cur_low or "/item.htm" not in cur_low):
            card = self.public_cards.get(canonical(url))
            if card:
                raw = self._download_one(card["photos"][0], "https://www.wsy.com/")
                item = {k: v for k, v in card.items() if k != "public_fallback"}
                item["photos"] = [card["photos"][0], card["photos"][0]]
                return item, [jpeg(raw), jpeg(raw, detail_crop=True)]
            raise ValueError("该网商园详情页需要有效登录后访问，请先点击工作台右上角「登录网商园」按钮重新登录")
        self.page.evaluate("window.scrollTo(0,document.body.scrollHeight)")
        for k in ("price", "detail"):
            self.page.locator(selector(k, self.demo)).first.wait_for(state="attached")
        item = parse_detail(self.page.content(), url, self.demo)
        blobs = [jpeg(self._download_one(path, url)) for path in item["photos"]]
        if blobs[0] == blobs[1]:
            raise ValueError("主图与详情图内容重复")
        return item, blobs
