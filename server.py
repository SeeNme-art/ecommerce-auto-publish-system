"""本机单用户工作台。读接口不返回任何密钥，写操作只从本机页面触发。"""
import os
import socket
import threading
import webbrowser
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import main as agent
import crawler
import xianyu

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1","localhost","testserver"])


class Job(BaseModel):
    demo: bool = True
    urls: list[str] = Field(default_factory=list, max_length=30)
    keyword: str = Field("男", max_length=80)
    keywords: list[str] | None = Field(default=None, max_length=20)
    keyword_logic: Literal["and", "or"] = "and"
    limit: int = Field(3, ge=1, le=30)
    start_page: int = Field(1, ge=1, le=1000)
    max_pages: int = Field(1, ge=1, le=crawler.MAX_PAGES_PER_BATCH)
    keys: list[str] = Field(default_factory=list, max_length=30)
    confirm: str = ""
    title: str = ""
    description: str = ""
    price: str = ""
    original_price: str = ""
    quantity: int = 0
    feedback: str = Field("", max_length=300)


class ConfigUpdate(BaseModel):
    DEEPSEEK_API_KEY: str | None = Field(default=None, max_length=300)
    DEEPSEEK_MODEL: str | None = Field(default=None, max_length=80)
    WSY_CDN: str | None = Field(default=None, max_length=300)
    XIANYU_PUBLISH_URL: str | None = Field(default=None, max_length=300)
    TOP_APP_KEY: str | None = Field(default=None, max_length=120)
    TOP_APP_SECRET: str | None = Field(default=None, max_length=300)
    TOP_SESSION: str | None = Field(default=None, max_length=300)
    XY_SP_BIZ_TYPE: str | None = Field(default=None, max_length=80)
    XY_CATEGORY_ID: str | None = Field(default=None, max_length=80)
    XY_CHANNEL_CAT_ID: str | None = Field(default=None, max_length=80)
    XY_DIVISION_ID: str | None = Field(default=None, max_length=80)
    XY_PV_LIST: str | None = Field(default=None, max_length=2000)
    ENABLE_LIVE_PUBLISH: str | None = Field(default=None, max_length=10)


@app.middleware("http")
async def local_only(request: Request, call_next):
    if request.method != "GET":
        if request.headers.get("x-local-action") != "1" or request.headers.get("origin") != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail":"请在本机工作台操作"}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    return response


@app.get("/")
def home():
    return FileResponse(agent.ROOT / "index.html")


@app.get("/api/items")
def items():
    agent.migrate_product_folders()
    files = agent.list_product_files()
    pub = agent.public_config()
    return {"items":[agent.read_product(p.parent.name) for p in files],
            "key":bool(os.getenv("DEEPSEEK_API_KEY")), "missing":xianyu.missing(),
            "live":os.getenv("ENABLE_LIVE_PUBLISH")=="1" and not xianyu.missing(),
            "category":pub["category"], "division":pub["division"],
            "xianyu_login":agent.xianyu_login_ready(),
            "wsy_login":agent.wsy_login_ready(),
            "publish_url":pub["publish_url"],
            "max_pages_limit":crawler.MAX_PAGES_PER_BATCH,
            "settings":pub,
            "busy":agent.BUSY.locked()}


@app.post("/api/config")
def save_config(cfg: ConfigUpdate):
    if not agent.BUSY.acquire(False):
        raise HTTPException(409, "当前有任务在运行，请稍后再保存配置")
    try:
        return agent.save_env_config(cfg.model_dump(exclude_none=True))
    except Exception as exc:
        raise HTTPException(400, agent.explain(exc)) from exc
    finally:
        agent.BUSY.release()


@app.get("/images/{key}/{kind}")
def image(key: str, kind: Literal["main","detail"]):
    path = agent.folder_for(key) / (kind+".jpg")
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


@app.post("/api/{action}")
def run(action: Literal["collect","rewrite","review","submit","reset","login_xianyu","login_wsy","prefill","delete","open_folder","scan_pages"], job: Job):
    if not agent.BUSY.acquire(False):
        raise HTTPException(409,"上一批仍在运行，请稍后再试")
    try:
        if action == "open_folder":
            return agent.open_storage_folder(job.keys[0] if job.keys else "", demo=job.demo)
        if action == "scan_pages":
            return agent.scan_source_pages(job.urls, demo=job.demo)
        if action == "login_xianyu":
            return agent.open_xianyu_login()
        if action == "login_wsy":
            return agent.open_wsy_login()
        if action == "collect":
            if not job.demo and not job.urls:
                raise ValueError("请提供网商园链接")
            return agent.agent_run(
                job.urls,
                keyword=job.keyword.strip(),
                keywords=job.keywords,
                keyword_logic=job.keyword_logic,
                limit=job.limit,
                start_page=job.start_page,
                max_pages=job.max_pages,
                demo=job.demo,
            )
        if not job.keys:
            raise ValueError("请先选择商品")
        keys = list(dict.fromkeys(job.keys))
        if action == "delete":
            return agent.delete_products(keys, job.demo)
        products = [agent.read_product(k) for k in keys]
        if any(p["demo"] != job.demo for p in products):
            raise ValueError("不能混合提交演示和真实商品")
        if action == "submit":
            if not job.demo and job.confirm != "确认发布":
                raise ValueError("请明确确认真实发布")
            if not job.demo and any(p["status"] != "reviewed" for p in products):
                raise ValueError("真实发布前请逐件保存审核结果")
            return [agent.safe_call(agent.upload_to_xianyu, k, job.demo) for k in keys]
        if action == "prefill":
            if len(keys) == 1:
                return agent.webpage(keys[0], wait_console=False, allow_demo=True)
            return agent.batch_webpage(keys, allow_demo=True)
        if action == "reset" and job.demo:
            for p in products:
                if p["status"] == "simulated":
                    p.pop("receipt", None)
                    agent.save_product_info(p, "draft", "重新演示，保留修改历史")
            return []
        if len(keys) != 1:
            raise ValueError("请逐件编辑")
        if action == "review":
            return agent.review(keys[0], job.title, job.description, job.price, job.quantity, job.original_price)
        if action == "rewrite":
            return agent.regenerate(keys[0], job.feedback.strip())
        raise ValueError("不支持此操作")
    except Exception as exc:
        raise HTTPException(400, agent.explain(exc)) from exc
    finally:
        agent.BUSY.release()


def start():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if probe.connect_ex(("127.0.0.1", 8765)) == 0:
            print("工作台已在 http://127.0.0.1:8765 运行，正在为您直接打开浏览器…")
            webbrowser.open("http://127.0.0.1:8765")
            return
    print("请打开 http://127.0.0.1:8765 ，按 Ctrl+C 退出")
    threading.Timer(1.6, lambda: webbrowser.open("http://127.0.0.1:8765")).start()
    uvicorn.run(app, host="127.0.0.1", port=8765)


if __name__ == "__main__":
    start()
