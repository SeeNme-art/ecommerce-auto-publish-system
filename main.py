"""橙架 · 网商园到闲鱼智能上架工作台。无参数启动本机工作台，--plan 只列出工具链。"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
load_dotenv(ENV_FILE)
PRODUCTS_DIR = ROOT / "data" / "products"
DEFAULT_TASK = "上架一件网商园男装到咸鱼"
WSY_LIST_URL = os.getenv("WSY_LIST_URL", "https://cs.wsy.com/new/todaynew")
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL") or ("chrome" if os.name == "nt" else None)
BUSY = Lock()
FINAL = {"published", "publishing", "publish_unknown", "simulated"}


# 按任务意图决定调用顺序，返回工具函数名。
def decide_tools(task):
    platforms = decide_platforms(task)
    if not platforms or not re.search(r"上架|发布|发到|挂到|刊登|(?:发|挂)\s*(?:咸鱼|闲鱼|淘宝|抖音)", task):
        return []
    return [
        "crawl_products",
        "download_images",
        "generate_description",
        "save_product_info",
        *(f"upload_to_{platform}" for platform in platforms),
    ]


# 识别中文和英文平台名，按出现顺序去重。
def decide_platforms(task):
    aliases = {
        "咸鱼": "xianyu", "闲鱼": "xianyu", "xianyu": "xianyu",
        "淘宝": "taobao", "taobao": "taobao",
        "抖音小店": "douyin", "抖音": "douyin", "douyin": "douyin", "抖店": "douyin"
    }
    exclusion = r"(?P<excluded>(?:无需|不要|不用|别|不)\s*(?:上架|发布|发|挂)?\s*(?:到|在|去)?\s*)?"
    platforms = r"(?P<platform>抖音小店|抖音|抖店|咸鱼|闲鱼|淘宝|(?<![a-z])(?:xianyu|taobao|douyin)(?![a-z]))"
    matches = list(re.finditer(exclusion + platforms, task.lower()))
    excluded = {aliases[match["platform"]] for match in matches if match["excluded"]}
    found = (aliases[match["platform"]] for match in matches)
    return list(dict.fromkeys(platform for platform in found if platform not in excluded))



def products_root(demo=False):
    return PRODUCTS_DIR / ("demo" if demo else "online")


def folder_for(key, demo=None):
    if not re.fullmatch("[a-f0-9]{20}", key):
        raise ValueError("无效商品编号")
    if demo is not None:
        return products_root(demo) / key
    for candidate in (PRODUCTS_DIR / "online" / key, PRODUCTS_DIR / "demo" / key, PRODUCTS_DIR / key):
        if candidate.exists():
            return candidate
    return PRODUCTS_DIR / "online" / key


def list_product_files():
    """返回所有已保存商品的 info.json（支持 online / demo 分类目录及旧版平铺目录）。"""
    seen = {}
    for pattern in ("online/*/info.json", "demo/*/info.json", "*/info.json"):
        for path in PRODUCTS_DIR.glob(pattern):
            key = path.parent.name
            if re.fullmatch("[a-f0-9]{20}", key) and key not in seen:
                seen[key] = path
    return sorted(seen.values(), key=lambda p: p.stat().st_mtime_ns, reverse=True)


def migrate_product_folders():
    """将旧版平铺在 data/products/<id> 下的商品自动归类到 online/ 或 demo/。"""
    moved = 0
    if not PRODUCTS_DIR.is_dir():
        return 0
    for child in list(PRODUCTS_DIR.iterdir()):
        if not child.is_dir() or not re.fullmatch("[a-f0-9]{20}", child.name):
            continue
        info_path = child / "info.json"
        if not info_path.is_file():
            continue
        try:
            data = json.loads(info_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        target_parent = products_root(bool(data.get("demo")))
        target_parent.mkdir(parents=True, exist_ok=True)
        dest = target_parent / child.name
        if not dest.exists():
            shutil.move(str(child), str(dest))
            moved += 1
    return moved


def read_product(key):
    return json.loads((folder_for(key) / "info.json").read_text(encoding="utf-8"))


def save_product_info(product, status, message):
    folder = folder_for(product["id"], bool(product.get("demo")))
    folder.mkdir(parents=True, exist_ok=True)
    product["status"] = status
    product.setdefault("history", []).append({"time":datetime.now().isoformat(timespec="seconds"),
                                              "status":status, "message":message})
    tmp = folder / "info.tmp"
    tmp.write_text(json.dumps(product, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(folder / "info.json")


def download_images(product, blobs):
    folder = folder_for(product["id"], bool(product.get("demo")))
    folder.mkdir(parents=True, exist_ok=True)
    for name, raw in zip(("main.jpg", "detail.jpg"), blobs, strict=True):
        (folder / name).write_bytes(raw)


def generate_description(product, feedback=""):
    from content_ai import generate
    product.update(generate(product, feedback))
    tip = f"已按意见「{feedback[:40]}」重写标题与描述，等待审核" if feedback else "已生成标题与描述，等待审核"
    save_product_info(product, "draft", f'{product["engine"]} {tip}')


def explain(exc):
    if isinstance(exc, (ValueError, RuntimeError)):
        return str(exc)[:240]
    if hasattr(exc, "response"):
        return f"上游 HTTP {exc.response.status_code}，请核对授权、额度与接口"
    if type(exc).__module__.startswith("playwright"):
        return "页面未能正常加载，请检查浏览器、网络、登录状态和 CSS 选择器"
    return f"{type(exc).__name__}，请检查连接与商品资料"


def safe_call(tool, *args) -> dict[str, Any]:
    # 逐件隔离错误。网页预览未提交任何商品，失败最多重试一次。
    retries = 1 if tool is webpage else 0
    while True:
        try:
            result = tool(*args)
        except Exception as exc:
            if retries == 0:
                return {"status": "failed", "error": explain(exc)}
            retries -= 1
            continue
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            return {"status": "failed", "error": "工具未返回有效的状态字典"}
        return result


def crawl_products(catalog, urls, keyword, *, keywords=None, keyword_logic="and", start_page=1, max_pages=1):
    from crawler import LIST_URL
    seen = set()
    for url in ([LIST_URL] if catalog.demo else urls):
        try:
            for link in catalog.collect(
                url, keyword, keywords=keywords, keyword_logic=keyword_logic,
                start_page=start_page, max_pages=max_pages,
            ):
                if link not in seen:
                    seen.add(link)
                    yield link, None
        except Exception as exc:
            yield url, explain(exc)


def scan_source_pages(urls, *, demo=False):
    from crawler import Catalog, LIST_URL, browser
    target = LIST_URL if demo else (urls[0] if urls else "")
    if not target:
        raise ValueError("请先填写网商园列表网址再扫描页数")
    with browser(headless=demo) as instance:
        catalog = Catalog(instance, demo)
        return catalog.scan_pages(target)


def prepare_one(catalog, link, keyword, *, keywords=None, keyword_logic="and"):
    from crawler import match_keywords, product_id
    key = product_id(link)
    if (folder_for(key, catalog.demo) / "info.json").exists():
        old = read_product(key)
        return {"id":key, "status":"skipped", "message":"已保存，跳过重复采集：" + old["source_title"]}
    product, blobs = catalog.fetch(link)
    if not match_keywords(product["source_title"], keyword, keywords=keywords, logic=keyword_logic):
        return {"status":"filtered"}
    download_images(product, blobs)
    product["source_price"] = product["price"]
    product["original_price"] = product["price"]
    product["quantity"] = 0 if product["stock"] == 0 else 1
    save_product_info(product, "collected", "完成详情解析，主图和详情图已保存")
    if product["stock"] == 0:
        save_product_info(product, "sold_out", "来源库存为零，停止生成与发布")
    elif catalog.demo or os.getenv("DEEPSEEK_API_KEY"):
        try:
            generate_description(product)
        except Exception as exc:
            save_product_info(product, "collected", explain(exc))
    return {"id":key, "status":product["status"], "message":product["history"][-1]["message"]}


def agent_run(products=None, *, task=DEFAULT_TASK, keyword="男", keywords=None, keyword_logic="and", limit=3, start_page=1, max_pages=1, demo=False, publish=False):
    from crawler import Catalog, MAX_PAGES_PER_BATCH, browser
    if "upload_to_xianyu" not in decide_tools(task):
        raise ValueError("目前只实现了闲鱼，请在任务中明确平台和上架动作")
    if not 1 <= limit <= 30:
        raise ValueError("单批数量须为 1 至 30")
    if not 1 <= start_page <= 1000:
        raise ValueError("起始页码须为 1 至 1000")
    if not 1 <= max_pages <= MAX_PAGES_PER_BATCH:
        raise ValueError(f"单批翻页上限为 {MAX_PAGES_PER_BATCH} 页，如需扫描更多页请使用分批采集")
    if keyword_logic not in ("and", "or"):
        raise ValueError("关键词匹配逻辑仅支持 and 或 or")
    results = []
    urls = [p["url"] if isinstance(p, dict) else p for p in (products or [WSY_LIST_URL])]
    selected = 0
    with browser(headless=demo) as instance:
        catalog = Catalog(instance, demo)
        for url, error in crawl_products(
            catalog, urls, keyword, keywords=keywords, keyword_logic=keyword_logic,
            start_page=start_page, max_pages=max_pages,
        ):
            if error:
                result = {"status":"failed", "error":error}
            else:
                result = safe_call(lambda: prepare_one(
                    catalog, url, keyword, keywords=keywords, keyword_logic=keyword_logic))
                if result["status"] == "filtered":
                    continue
                selected += 1
            result["url"] = url
            results.append(result)
            if selected >= limit:
                break
    if publish:
        for result in results:
            if result["status"] == "draft" and not demo:
                item = read_product(result["id"])
                print(item["title"], item["description"], "¥" + item["price"], "数量", item["quantity"])
                if input("输入 确认发布 提交此件，其他输入跳过：") != "确认发布":
                    continue
            if result["status"] == "draft":
                result["submission"] = safe_call(upload_to_xianyu, result["id"], demo)
    return results or [{"status":"empty", "message":"没有匹配商品，请检查关键词与链接"}]


def review(key, title, description, price, quantity, original_price=""):
    from content_ai import validate
    from decimal import Decimal
    product = read_product(key)
    if product["status"] in FINAL or product["status"] == "sold_out":
        raise ValueError("该状态禁止修改")
    validated = validate({"title":title,"description":description}, product)
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", price) or not 0 < Decimal(price) <= 99999999:
        raise ValueError("请输入合法的两位小数价格")
    new_price = f"{Decimal(price):.2f}"
    orig = str(original_price or "").strip()
    if orig:
        if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", orig) or not 0 < Decimal(orig) <= 99999999:
            raise ValueError("请输入合法的两位小数原价（或不填留空）")
        orig = f"{Decimal(orig):.2f}"
    if not 1 <= quantity <= (product["stock"] if product["stock"] is not None else 9999):
        raise ValueError("请核实库存，填写可售数量，不能超过已知库存")

    old_title = str(product.get("title") or "")
    old_desc = str(product.get("description") or "")
    old_price = str(product.get("price") or "")
    old_orig = str(product.get("original_price") if "original_price" in product else (product.get("source_price") or ""))
    old_qty = product.get("quantity")

    changes = []
    if validated["title"] != old_title:
        changes.append(f"更改商品标题（{old_title or '空'} → {validated['title']}）")
    if validated["description"] != old_desc:
        changes.append("更改商品描述")
    if new_price != old_price:
        changes.append(f"更改售价（{old_price or '空'} → {new_price}）")
    if orig != old_orig:
        changes.append(f"更改原价（{old_orig or '空'} → {orig or '空'}）")
    if quantity != old_qty:
        changes.append(f"更改可售数量（{old_qty} → {quantity}）")

    msg = "人工审核通过：" + "、".join(changes) if changes else "人工核对无改动，确认通过审核"
    product.update(validated)
    product.update(price=new_price, original_price=orig, quantity=quantity)
    save_product_info(product, "reviewed", msg)
    return product


def open_storage_folder(key="", demo=False):
    """在系统文件资源管理器中打开在线/离线分类储存目录或单个商品目录。"""
    migrate_product_folders()
    target = folder_for(key) if key else products_root(demo)
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return {"status": "opened", "path": str(target), "message": f"已打开目录：{target}"}


def regenerate(key, feedback):
    product = read_product(key)
    if product["status"] in FINAL or product["status"] == "sold_out":
        raise ValueError("该状态禁止重写")
    generate_description(product, feedback)
    return product


ALLOWED_ENV_KEYS = {
    "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "WSY_CDN", "XIANYU_PUBLISH_URL",
    "TOP_APP_KEY", "TOP_APP_SECRET", "TOP_SESSION", "XY_SP_BIZ_TYPE",
    "XY_CATEGORY_ID", "XY_CHANNEL_CAT_ID", "XY_DIVISION_ID", "XY_PV_LIST",
    "ENABLE_LIVE_PUBLISH",
}
SECRET_ENV_KEYS = {"DEEPSEEK_API_KEY", "TOP_APP_SECRET", "TOP_SESSION"}


def public_config():
    return {
        "deepseek_model": os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
        "wsy_cdn": os.getenv("WSY_CDN", ""),
        "publish_url": XIAN_YU_URL,
        "top_app_key": os.getenv("TOP_APP_KEY", ""),
        "has_top_app_secret": bool(os.getenv("TOP_APP_SECRET", "").strip()),
        "has_top_session": bool(os.getenv("TOP_SESSION", "").strip()),
        "sp_biz_type": os.getenv("XY_SP_BIZ_TYPE", ""),
        "category": os.getenv("XY_CATEGORY_ID", ""),
        "channel_cat": os.getenv("XY_CHANNEL_CAT_ID", ""),
        "division": os.getenv("XY_DIVISION_ID", ""),
        "pv_list": os.getenv("XY_PV_LIST") or "[]",
        "enable_live": os.getenv("ENABLE_LIVE_PUBLISH") == "1",
    }


def save_env_config(updates: dict[str, Any]):
    """安全更新本机 .env 并即时同步到当前进程环境变量，不回传任何密钥。"""
    global XIAN_YU_URL
    cleaned = {}
    for k, raw_v in updates.items():
        if k not in ALLOWED_ENV_KEYS:
            continue
        if raw_v is None:
            continue
        val = str(raw_v).strip()
        if "\n" in val or "\r" in val:
            raise ValueError(f"配置项 {k} 不能包含换行符")
        if k in SECRET_ENV_KEYS and not val:
            # 密钥输入框留空表示保留原值，避免误清空
            continue
        if k == "XY_PV_LIST" and val:
            try:
                pv = json.loads(val)
            except ValueError as exc:
                raise ValueError("类目属性 XY_PV_LIST 必须是合法 JSON 数组") from exc
            if not isinstance(pv, list) or not all(isinstance(x, dict) for x in pv):
                raise ValueError("类目属性 XY_PV_LIST 应为对象数组，例如 []")
        if k in ("XY_CATEGORY_ID", "XY_DIVISION_ID") and val and not val.isdigit():
            raise ValueError(f"{k} 必须为数字")
        if k == "ENABLE_LIVE_PUBLISH":
            val = "1" if val in ("1", "true", "True") else "0"
        cleaned[k] = val

    if not cleaned:
        return {"status": "saved", "message": "未检测到需要更新的配置项"}

    existing_lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.is_file() else []
    out_lines = []
    seen = set()
    for line in existing_lines:
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
        if m and m.group(1) in cleaned:
            key = m.group(1)
            out_lines.append(f"{key}={cleaned[key]}")
            seen.add(key)
        else:
            out_lines.append(line)
    for key, val in cleaned.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    tmp = ENV_FILE.with_suffix(".env.tmp")
    tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    tmp.replace(ENV_FILE)

    for key, val in cleaned.items():
        if val:
            os.environ[key] = val
        else:
            os.environ.pop(key, None)
    if "XIANYU_PUBLISH_URL" in cleaned:
        XIAN_YU_URL = cleaned["XIANYU_PUBLISH_URL"] or "https://seller.goofish.com/?site=COMMONPRO#/seller-item/publish"

    return {"status": "saved", "updated": sorted(cleaned.keys()), "message": "配置已保存到本机 .env 并即时生效"}


def delete_products(keys, demo):
    unique = list(dict.fromkeys(keys))
    if not unique:
        raise ValueError("请先选择要删除的商品")
    targets = []
    for key in unique:
        folder = folder_for(key)
        if not (folder / "info.json").exists():
            continue
        product = read_product(key)
        if product["demo"] != demo:
            raise ValueError("不能跨模式删除商品")
        if product["status"] == "publishing":
            raise ValueError("正在提交中的商品禁止删除")
        targets.append(folder)
    for folder in targets:
        shutil.rmtree(folder, ignore_errors=False)
    return {"status": "deleted", "deleted": len(targets), "message": f"已删除 {len(targets)} 件商品"}


def upload_to_xianyu(key, demo):
    from xianyu import Xianyu, Rejected, Unknown
    product = read_product(key)
    if product["demo"] != demo or product["status"] not in ("draft","reviewed","rejected"):
        raise ValueError("模式不符或商品状态不允许发布")
    if product["quantity"] <= 0:
        raise ValueError("请核实实际库存并保存可售数量")
    client = Xianyu(demo)
    if not demo:
        try:
            (folder_for(key) / "publish.lock").touch(exist_ok=False)
        except FileExistsError as exc:
            raise ValueError("已有发布记录，请先核对闲鱼后台") from exc
    # 即使程序在请求后突然退出，重新打开时也不会自动重发。
    save_product_info(product, "publishing", "开始模拟提交" if demo else "正在向闲鱼提交")
    try:
        receipt = client.send(product, folder_for(key))
    except Unknown as exc:
        save_product_info(product, "publish_unknown", str(exc))
    except Rejected as exc:
        save_product_info(product, "rejected", str(exc))
    except Exception as exc:
        save_product_info(product, "rejected", "发布前准备失败：" + explain(exc))
    else:
        product["receipt"] = receipt
        save_product_info(product, "simulated" if demo else "published",
                          ("模拟完成，未联网 " if demo else "闲鱼返回商品 ID ") + str(receipt["item_id"]))
    if not demo and product["status"] == "rejected":
        (folder_for(key) / "publish.lock").unlink(missing_ok=True)
    return {"id":key, "status":product["status"], "message":product["history"][-1]["message"]}


# 闲鱼卖家工作台 Playwright 通道（保留与开放平台 API 互不干扰，绝不自动点击发布）。
XIAN_YU_URL = os.getenv("XIANYU_PUBLISH_URL", "https://seller.goofish.com/?site=COMMONPRO#/seller-item/publish")
XY_PROFILE_DIR = ROOT / "data" / "profile"
XY_LOGIN_MARK = ROOT / "data" / "xianyu-login.json"
XY_EDITOR = (
    '.ant-form-item:has(.ant-form-item-label:has-text("宝贝描述")) [contenteditable="true"], '
    '[contenteditable="true"][data-placeholder*="描述一下宝贝"], '
    '[contenteditable="true"][placeholder*="描述一下宝贝"], '
    '[contenteditable="true"]'
)
XY_IMAGE_INPUT = (
    '.ant-form-item:has(.ant-form-item-label:has-text("宝贝图片")) input[type="file"], '
    'input[type="file"][accept*="image"]'
)
XY_PRICE_INPUT = (
    '.ant-form-item:has(label[title="价格"]) input, '
    '.ant-form-item:has(.ant-form-item-label:has-text("价格")) input'
)
XY_ORIG_PRICE_INPUT = (
    '.ant-form-item:has(label[title="原价"]) input, '
    '.ant-form-item:has(.ant-form-item-label:has-text("原价")) input'
)
XY_STOCK_INPUT = (
    '.ant-form-item:has(label[title="库存"]) input, '
    '.ant-form-item:has(.ant-form-item-label:has-text("库存")) input'
)


def xianyu_login_ready():
    if XY_LOGIN_MARK.is_file():
        return True
    return (XY_PROFILE_DIR / "Default" / "Network" / "Cookies").is_file() or (XY_PROFILE_DIR / "Default" / "Cookies").is_file()


def wsy_login_ready():
    from crawler import STATE
    return STATE.is_file()


def _mark_xianyu_login():
    XY_LOGIN_MARK.parent.mkdir(parents=True, exist_ok=True)
    XY_LOGIN_MARK.write_text(json.dumps({
        "logged_in": True,
        "url": XIAN_YU_URL,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _launch_visible_profile(pw):
    from playwright.sync_api import Error as BrowserError
    XY_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    options = [BROWSER_CHANNEL] if os.getenv("BROWSER_CHANNEL") else (["chrome", "msedge", None] if os.name == "nt" else [None])
    for opt in options:
        try:
            return pw.chromium.launch_persistent_context(
                str(XY_PROFILE_DIR), channel=opt, headless=False,
                viewport={"width": 1360, "height": 900},
            )
        except BrowserError:
            continue
    raise RuntimeError("无法启动浏览器，请检查 Chrome/Edge 或运行 python -m playwright install chromium")


def _sleep_or_closed(page, ms):
    """安全等待页面；若用户主动关闭窗口则返回 False，不向外抛 Playwright 错误。"""
    from playwright.sync_api import Error as BrowserError
    if page.is_closed():
        return False
    try:
        page.wait_for_timeout(ms)
        return not page.is_closed()
    except BrowserError:
        return False


def _is_seller_publish_ready(page):
    from playwright.sync_api import Error as BrowserError
    if page.is_closed():
        return False
    try:
        url = (page.url or "").lower()
        if "goofish.com" not in url or "login" in url or "passport" in url:
            return False
        return page.locator(XY_EDITOR).count() > 0 or page.locator(XY_IMAGE_INPUT).count() > 0
    except BrowserError:
        return False


def _wait_seller_publish_ready(page, timeout=180):
    from playwright.sync_api import Error as BrowserError
    deadline = time.time() + timeout
    while time.time() < deadline:
        if page.is_closed():
            return False
        try:
            url = page.url or ""
            low = url.lower()
            if "seller.goofish.com" in low and "login" not in low and "seller-item/publish" not in low:
                page.goto(XIAN_YU_URL, wait_until="domcontentloaded", timeout=30000)
                if not _sleep_or_closed(page, 1500):
                    return False
            if _is_seller_publish_ready(page):
                return _sleep_or_closed(page, 1000)
        except BrowserError:
            if page.is_closed():
                return False
        if not _sleep_or_closed(page, 1000):
            return False
    raise ValueError("等待登录或进入咸鱼发布页超时，请重试")


def _upload_images(page, paths):
    filenames = [str(path.resolve(strict=True)) for path in paths]
    file_input = page.locator(XY_IMAGE_INPUT).first
    if not file_input.count():
        file_input = page.locator('input[type="file"]:not([accept*="video"])').first
    if file_input.count():
        if file_input.get_attribute("multiple") is not None:
            file_input.set_input_files(filenames)
        else:
            for filename in filenames:
                file_input.set_input_files(filename)
        return

    with page.expect_file_chooser() as chooser:
        page.get_by_text("添加首图", exact=True).click()
    if chooser.value.is_multiple():
        chooser.value.set_files(filenames)
    else:
        chooser.value.set_files(filenames[0])
        for filename in filenames[1:]:
            with page.expect_file_chooser() as more:
                page.get_by_text("添加首图", exact=True).click()
            more.value.set_files(filename)


def _fill_seller_form(page, product, image_paths):
    _upload_images(page, image_paths)
    title_input = page.locator('input[placeholder*="标题"]:visible').first
    title_text = (product.get("title") or product.get("source_title") or "").strip()
    desc_text = (product.get("description") or product.get("source_desc") or "").strip()
    if title_input.count():
        title_input.fill(title_text)
        body_text = desc_text
    else:
        body_text = f"{title_text}\n\n{desc_text}" if title_text else desc_text

    editor = page.locator(XY_EDITOR).first
    editor.wait_for(state="visible", timeout=15000)
    editor.click()
    editor.fill(body_text)
    if not (editor.inner_text() or "").strip() and body_text:
        page.keyboard.insert_text(body_text)

    price_input = page.locator(XY_PRICE_INPUT).first
    price_input.wait_for(state="visible", timeout=15000)
    price_input.fill(str(product["price"]))

    orig_raw = product["original_price"] if "original_price" in product else product.get("source_price", "")
    orig_val = str(orig_raw or "").strip()
    if orig_val:
        orig_input = page.locator(XY_ORIG_PRICE_INPUT).first
        if orig_input.count():
            orig_input.fill(orig_val)

    stock_input = page.locator(XY_STOCK_INPUT).first
    if stock_input.count():
        stock_input.fill(str(max(1, int(product.get("quantity") or 1))))


def open_xianyu_login(timeout=180):
    """前端可视化按钮调用：打开咸鱼卖家后台登录页并持久化保存登录态。"""
    from playwright.sync_api import sync_playwright, Error as BrowserError
    with sync_playwright() as pw:
        context = _launch_visible_profile(pw)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(XIAN_YU_URL, wait_until="domcontentloaded", timeout=30000)
            except BrowserError:
                if page.is_closed():
                    return {"status": "cancelled", "message": "已关闭咸鱼登录窗口，未更新登录态"}
                raise
            if not _wait_seller_publish_ready(page, timeout=timeout):
                return {"status": "cancelled", "message": "已关闭咸鱼登录窗口，未更新登录态"}
            _mark_xianyu_login()
            return {"status": "logged_in", "message": "咸鱼卖家工作台登录成功，登录态已保存，可直接一键自动填表"}
        finally:
            try:
                context.close()
            except BrowserError:
                pass


def open_wsy_login(timeout=180):
    """前端可视化按钮调用：打开网商园登录页，登录成功后自动保存专用会话。"""
    from playwright.sync_api import sync_playwright, Error as BrowserError
    from crawler import STATE, allowed
    with sync_playwright() as pw:
        options = [BROWSER_CHANNEL] if os.getenv("BROWSER_CHANNEL") else (["chrome", "msedge", None] if os.name == "nt" else [None])
        for opt in options:
            try:
                instance = pw.chromium.launch(channel=opt, headless=False)
                break
            except BrowserError:
                continue
        else:
            raise RuntimeError("无法启动浏览器，请检查 Chrome/Edge 或 Playwright Chromium")
        try:
            ctx = instance.new_context(viewport={"width": 1280, "height": 860})
            page = ctx.new_page()
            try:
                page.goto("https://www.wsy.com/member/login.htm", wait_until="domcontentloaded", timeout=30000)
            except BrowserError:
                if page.is_closed():
                    return {"status": "cancelled", "message": "已关闭网商园登录窗口，未更新登录态"}
                raise
            deadline = time.time() + timeout
            while time.time() < deadline:
                if page.is_closed():
                    return {"status": "cancelled", "message": "已关闭网商园登录窗口，未更新登录态"}
                url = (page.url or "").lower()
                if "wsy.com" in url and "login" not in url:
                    try:
                        info = page.evaluate(
                            "fetch('/jsondata/home/user-orders.json').then(r=>r.json()).catch(()=>null)"
                        )
                    except Exception:
                        info = None
                    if isinstance(info, dict) and not info.get("guest"):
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
                        STATE.parent.mkdir(parents=True, exist_ok=True)
                        STATE.write_text(json.dumps(filtered), encoding="utf-8")
                        return {"status": "logged_in", "message": "网商园登录成功，会话已保存到 data/wsy-session.json"}
                if not _sleep_or_closed(page, 1200):
                    return {"status": "cancelled", "message": "已关闭网商园登录窗口，未更新登录态"}
            raise ValueError("等待网商园登录超时，请重试")
        finally:
            try:
                instance.close()
            except BrowserError:
                pass


def webpage(key, *, wait_console=True, allow_demo=False):
    from playwright.sync_api import sync_playwright, Error as BrowserError
    product = read_product(key)
    if (product["demo"] and not allow_demo) or product["status"] not in ("collected", "draft", "reviewed", "rejected"):
        raise ValueError("当前状态不支持自动填表（已发布或已售罄商品请勿重复填写）")
    with sync_playwright() as pw:
        context = _launch_visible_profile(pw)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(XIAN_YU_URL, wait_until="domcontentloaded", timeout=30000)
            except BrowserError:
                if page.is_closed():
                    return {"id": key, "status": "cancelled", "message": "已关闭咸鱼窗口，未执行填表"}
                raise
            if wait_console:
                input("请确认登录并进入咸鱼卖家发布页，按回车自动填表。")
            else:
                if not _wait_seller_publish_ready(page, timeout=180):
                    return {"id": key, "status": "cancelled", "message": "已关闭咸鱼窗口，未执行填表"}
            _mark_xianyu_login()
            _fill_seller_form(page, product, [folder_for(key) / name for name in ("main.jpg", "detail.jpg")])
            save_product_info(
                product,
                product["status"],
                "已通过 Playwright 自动填表到咸鱼卖家发布页（未自动点击发布，请人工核对）",
            )
            if wait_console:
                input("已自动填表（图片/描述/价格/库存）。请人工核实类目与所在地，程序不会点击发布。按回车关闭。")
            else:
                # 保持浏览器窗口打开，供用户人工核对类目/运费后手动点击「发布」，关闭窗口后安静返回。
                while _sleep_or_closed(page, 500):
                    pass
            return {
                "id": key,
                "status": "form_filled",
                "message": "已在咸鱼卖家发布页完成自动填表（程序未自动点击发布）",
            }
        finally:
            try:
                context.close()
            except BrowserError:
                pass


def batch_webpage(keys, *, allow_demo=False):
    """在同一个 Chrome 窗口内为多件商品依次打开咸鱼发布页标签并自动填表，绝不自动点击发布。"""
    from playwright.sync_api import sync_playwright, Error as BrowserError
    unique = list(dict.fromkeys(keys))
    if not unique:
        raise ValueError("请先选择要填表的商品")
    if len(unique) > 10:
        raise ValueError("单次批量填表最多支持 10 件商品，以免打开过多标签页")
    items = []
    for key in unique:
        product = read_product(key)
        if (product["demo"] and not allow_demo) or product["status"] not in ("collected", "draft", "reviewed", "rejected"):
            raise ValueError(f"商品「{product.get('title') or product.get('source_title')}」当前状态不支持自动填表")
        items.append((key, product))

    with sync_playwright() as pw:
        context = _launch_visible_profile(pw)
        try:
            filled = []
            for idx, (key, product) in enumerate(items):
                page = context.pages[0] if idx == 0 and context.pages else context.new_page()
                try:
                    page.goto(XIAN_YU_URL, wait_until="domcontentloaded", timeout=30000)
                except BrowserError:
                    if page.is_closed():
                        break
                    raise
                if not _wait_seller_publish_ready(page, timeout=180):
                    break
                if idx == 0:
                    _mark_xianyu_login()
                _fill_seller_form(page, product, [folder_for(key) / name for name in ("main.jpg", "detail.jpg")])
                save_product_info(
                    product,
                    product["status"],
                    f"已通过 Playwright 批量自动填表到咸鱼卖家发布页（第 {idx + 1}/{len(items)} 件，未自动点击发布）",
                )
                filled.append(key)
            if not filled:
                return {"status": "cancelled", "message": "已关闭咸鱼窗口，未执行批量填表"}
            while any(not p.is_closed() for p in list(context.pages)):
                open_pages = [p for p in list(context.pages) if not p.is_closed()]
                if not open_pages or not _sleep_or_closed(open_pages[0], 500):
                    if not any(not p.is_closed() for p in list(context.pages)):
                        break
            return {
                "status": "form_filled",
                "filled": len(filled),
                "message": f"已完成 {len(filled)} 件商品的咸鱼卖家发布页自动填表（程序未自动点击发布）",
            }
        finally:
            try:
                context.close()
            except BrowserError:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="橙架 · 货源到闲鱼智能上架工作台")
    parser.add_argument("--task", default=DEFAULT_TASK)
    parser.add_argument("--keyword", default="男")
    parser.add_argument("--keyword-logic", choices=("and", "or"), default="and")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--start-page", type=int, default=1)
    parser.add_argument("--max-pages", type=int, default=1)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--url", action="append")
    parser.add_argument("--preview", metavar="ID")
    parser.add_argument("--login-wsy", action="store_true", help="手动登录网商园，保存专用会话")
    parser.add_argument("--login-xianyu", action="store_true", help="手动登录闲鱼卖家工作台，保存专用会话")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    if args.plan:
        output = decide_tools(args.task)
    elif args.login_wsy:
        from crawler import login_wsy
        login_wsy()
        raise SystemExit
    elif args.login_xianyu:
        output = open_xianyu_login()
    elif args.preview:
        output = safe_call(webpage, args.preview)
    elif args.url or args.demo or args.publish or len(sys.argv) > 1:
        if args.publish and not args.demo and not args.url:
            parser.error("真实发布需要指定 --url 并明确确认")
        output = agent_run(args.url, task=args.task, keyword=args.keyword,
                           keyword_logic=args.keyword_logic, limit=args.limit,
                           start_page=args.start_page, max_pages=args.max_pages,
                           demo=args.demo, publish=args.publish)
    else:
        # 与 python -m server 共用同一个启动入口，服务端复用当前 Agent 实例。
        import runpy
        sys.modules["main"] = sys.modules[__name__]
        runpy.run_module("server", run_name="__main__")
        raise SystemExit
    print(json.dumps(output, ensure_ascii=False, indent=2))
