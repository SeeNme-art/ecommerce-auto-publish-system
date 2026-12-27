"""闲鱼服务商 TOP API。以实际获批的类目、卖家授权和业务参数为准。"""
import hashlib
import json
import os
from datetime import datetime, timezone, timedelta

import httpx

GATEWAY = "https://eco.taobao.com/router/rest"
MEDIA = "alibaba.idle.isv.media.upload"
PUBLISH = "alibaba.idle.isv.item.publish"
REQUIRED = ("TOP_APP_KEY", "TOP_APP_SECRET", "TOP_SESSION", "XY_SP_BIZ_TYPE",
            "XY_CATEGORY_ID", "XY_DIVISION_ID", "XY_CHANNEL_CAT_ID")


def missing():
    return [k for k in REQUIRED if not os.getenv(k, "").strip()]


def sign(params, secret):
    # TOP md5 模式按参数名排序，文件二进制不参与签名。
    packed = "".join(k + str(params[k]) for k in sorted(params) if k != "sign")
    return hashlib.md5((secret + packed + secret).encode("utf-8")).hexdigest().upper()


class Rejected(Exception):
    """平台明确返回业务失败。"""


class Unknown(Exception):
    """已经发出发布请求，未获得可确认的结果。"""


class Xianyu:
    def __init__(self, demo):
        self.demo = demo
        if demo:
            self.config = {"category_id":1, "channel_cat_id":"demo", "sp_biz_type":"demo", "division_id":0}
            return
        if os.getenv("ENABLE_LIVE_PUBLISH") != "1" or missing():
            raise ValueError("真实发布未启用或缺少授权参数")
        config = dict(category_id=int(os.environ["XY_CATEGORY_ID"]),
                      channel_cat_id=os.environ["XY_CHANNEL_CAT_ID"],
                      division_id=int(os.environ["XY_DIVISION_ID"]),
                      sp_biz_type=os.environ["XY_SP_BIZ_TYPE"])
        pv = json.loads(os.getenv("XY_PV_LIST") or "[]")
        if not isinstance(pv, list) or not all(isinstance(p, dict) for p in pv):
            raise ValueError("类目属性 XY_PV_LIST 应为对象数组")
        if pv:
            config["pv_list"] = pv
        self.config = config

    def call(self, method, fields, files=None):
        if self.demo:
            raise RuntimeError("样例不可访问网关")
        params = {"method":method, "app_key":os.environ["TOP_APP_KEY"], "session":os.environ["TOP_SESSION"],
                  "timestamp":datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
                  "v":"2.0", "sign_method":"md5", "format":"json", **fields}
        params["sign"] = sign(params, os.environ["TOP_APP_SECRET"])
        resp = httpx.post(GATEWAY, data=params, files=files, timeout=40)
        resp.raise_for_status()
        obj = resp.json()
        if "error_response" in obj:
            err = obj["error_response"]
            raise Rejected("TOP 拒绝请求 " + str(err.get("sub_code") or err.get("code")))
        result = obj[method.replace(".", "_") + "_response"]["result"]
        if result.get("success") is False:
            raise Rejected("闲鱼拒绝请求 " + str(result.get("err_code", "未知业务错误")))
        if result.get("success") is not True:
            raise ValueError("返回缺少成功标志")
        return result["data"]

    def send(self, product, folder):
        ids = []
        for name in ("main.jpg", "detail.jpg"):
            data = (folder / name).read_bytes()
            if not data:
                raise ValueError("图片为空")
            file_id = len(ids)+1 if self.demo else self.call(
                MEDIA, {"name":name,"type":"0"}, files={"data":(name,data,"image/jpeg")})
            if not str(file_id).isdigit() or int(file_id) <= 0:
                raise ValueError("没有有效图片 ID")
            ids.append(int(file_id))
        payload = dict(self.config, item_biz_type=2, title=product["title"], desc=product["description"],
                       reserve_price=product["price"], quantity=product["quantity"], images=ids)
        fields = {"item_param":json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}
        if self.demo:
            return {"simulated":True, "item_id":"DEMO-"+product["id"], "payload":payload}
        try:
            receipt = self.call(PUBLISH, fields)
            if not str(receipt.get("item_id", "")).isdigit() or int(receipt["item_id"]) <= 0:
                raise ValueError("缺少商品 ID")
            return {"simulated":False, "item_id":str(receipt["item_id"]),
                    "notice":str(receipt.get("notify_message") or "")[:240]}
        except Rejected:
            raise
        except Exception as exc:
            raise Unknown("未能确认发布结果，请先去闲鱼核对，禁止直接重试") from exc
