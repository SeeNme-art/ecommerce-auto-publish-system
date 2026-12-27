"""仅使用临时目录、离线页面和模拟的网络回执。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import main as agent
from content_ai import generate, validate
from crawler import allowed, browser, extract_public_cards, links, match_keywords, parse_detail, parse_total_pages
from fastapi.testclient import TestClient
import server
from xianyu import Xianyu, MEDIA, PUBLISH, REQUIRED, Rejected


def valid_item():
    return dict(id="1"*20, demo=False, source_title="男士短袖", source_desc="雾蓝色，圆领短袖。",
                title="男士短袖", description="圆领短袖，雾蓝色款式。需要了解更多尺码信息可以留言。",
                quantity=1, stock=3, price="69.90")


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=agent.ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path_patch = patch.object(agent, "PRODUCTS_DIR", self.root)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.item = valid_item()
        self.key = self.item["id"]
        agent.save_product_info(self.item, "draft", "测试")
        agent.download_images(self.item, (b"jpeg1", b"jpeg2"))
        settings = {key:"123456" for key in REQUIRED}
        settings.update(ENABLE_LIVE_PUBLISH="1", XY_PV_LIST="[]")
        env = patch.dict(os.environ, settings)
        env.start()
        self.addCleanup(env.stop)

    def test_demo_plan_and_aliases(self):
        self.assertEqual(agent.decide_tools("把网商园男装发布到抖店")[-1], "upload_to_douyin")
        self.assertEqual(agent.decide_platforms("上架到咸鱼、闲鱼，不要淘宝"), ["xianyu"])
        self.assertEqual(agent.decide_tools("只查库存"), [])

    def test_filter_and_url_boundary(self):
        html = '<div class="goods-box"><a href="/item.htm?id=3">男士短袖</a><a href="/item.htm?id=3">男士短袖</a></div>'
        self.assertEqual(list(links(html,"https://cs.wsy.com/new","男")),["https://cs.wsy.com/item.htm?id=3"])
        for url in ("https://evilwsy.com","http://127.0.0.1","https://wsy.com@fake.com","https://wsy.com:8090"):
            self.assertFalse(allowed(url))

    def test_range_rejected(self):
        with self.assertRaisesRegex(ValueError,"价格"):
            parse_detail('<h1>衣服</h1><p class="price">30-90</p><div class="detail">翻领</div>',"https://cs.wsy.com")

    def test_deepseek_feedback_and_rules(self):
        seen = []
        def fake(prompt):
            seen.append(prompt.to_string())
            return "" if len(seen)==1 else json.dumps(self.item,ensure_ascii=False)
        result = generate(self.item,"精简",fake)
        self.assertEqual(result["attempts"],2)
        self.assertIn("袖型",seen[0])
        self.assertIn("精简",seen[1])
        self.assertIn("Expecting value",seen[1])
        with self.assertRaises(ValueError):
            validate(dict(self.item,title="纯棉短袖"),self.item)

    def test_mock_top_transport(self):
        calls = []
        def send(url, data, files, timeout):
            calls.append(data["method"])
            self.assertEqual(len(data["sign"]),32)
            if data["method"]==MEDIA:
                self.assertIn("data",files)
                result=len(calls)
            else:
                payload=json.loads(data["item_param"])
                self.assertEqual(payload["images"],[1,2])
                self.assertEqual(payload["reserve_price"],"69.90")
                result={"item_id":456}
            key=data["method"].replace(".","_")+"_response"
            return httpx.Response(200,request=httpx.Request("POST",url),
                                  json={key:{"result":{"success":True,"data":result}}})
        with patch("xianyu.httpx.post",side_effect=send):
            self.assertEqual(agent.upload_to_xianyu(self.key,False)["status"],"published")
            with self.assertRaises(ValueError):
                agent.upload_to_xianyu(self.key,False)
        self.assertEqual(calls,[MEDIA,MEDIA,PUBLISH])

    def test_lost_receipt_never_retry(self):
        with patch.object(Xianyu,"call",side_effect=[11,12,httpx.ReadTimeout("late")]) as send:
            result=agent.upload_to_xianyu(self.key,False)
            self.assertEqual(result["status"],"publish_unknown")
            self.assertEqual(agent.safe_call(agent.upload_to_xianyu,self.key,False)["status"],"failed")
            self.assertEqual(send.call_count,3)
            self.assertTrue((agent.folder_for(self.key)/"publish.lock").exists())

    def test_rejected(self):
        with patch.object(Xianyu,"call",side_effect=[11,12,Rejected("类目错误")]):
            self.assertEqual(agent.upload_to_xianyu(self.key,False)["status"],"rejected")
            self.assertFalse((agent.folder_for(self.key)/"publish.lock").exists())

    def test_mode_and_quantity_guards(self):
        with self.assertRaises(ValueError):
            agent.upload_to_xianyu(self.key,True)
        with self.assertRaises(ValueError):
            agent.review(self.key, "短袖",self.item["description"],"1",8)
        with patch.dict(os.environ,{"ENABLE_LIVE_PUBLISH":"0"}):
            with self.assertRaises(ValueError):
                agent.upload_to_xianyu(self.key,False)

    def test_offline_browser_pipeline(self):
        with patch("httpx.post",side_effect=AssertionError("演示禁止外部请求")):
            rows=agent.agent_run(demo=True,limit=2,publish=True)
        self.assertEqual(len(rows),2)
        self.assertTrue(all(p["submission"]["status"]=="simulated" for p in rows))
        for p in rows:
            for image in ("main.jpg","detail.jpg"):
                self.assertTrue((agent.folder_for(p["id"], True)/image).read_bytes().startswith(b"\xff\xd8"))
            self.assertTrue(agent.read_product(p["id"])["receipt"]["simulated"])

    def test_safe_call_invalid_result(self):
        for invalid in (None, {}, {"status": None}):
            with self.subTest(invalid=invalid):
                result = agent.safe_call(lambda: invalid)
                self.assertEqual(result["status"], "failed")
                result["url"] = "https://example.invalid/"
                self.assertIn("error", result)

    def test_safe_call_retries_only_preview(self):
        with patch.object(agent, "webpage", side_effect=[ValueError("未就绪"), {"status": "form_filled"}]) as preview:
            self.assertEqual(agent.safe_call(preview, self.key)["status"], "form_filled")
            self.assertEqual(preview.call_count, 2)
        with patch.object(agent, "prepare_one", side_effect=ValueError("采集失败")) as collect:
            self.assertEqual(agent.safe_call(collect)["status"], "failed")
            self.assertEqual(collect.call_count, 1)

    def test_seller_goofish_form_fill(self):
        html = """<!doctype html><meta charset="utf-8"><form>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="宝贝图片">宝贝图片 *</label></div>
          <input id="img-up" type="file" name="file" accept="image/png, image/jpg, image/jpeg, image/webp" multiple></div>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="宝贝视频">宝贝视频</label></div>
          <input id="vid-up" type="file" accept="video/mp4,video/quicktime"></div>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="宝贝描述">宝贝描述 *</label></div>
          <div id="desc" contenteditable="true" data-placeholder="描述一下宝贝的品牌型号、货品来源..."></div></div>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="价格">价格 *</label></div>
          <input id="sell-price" type="text" placeholder="0.00"></div>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="原价">原价</label></div>
          <input id="orig-price" type="text" placeholder="0.00"></div>
        <div class="ant-form-item"><div class="ant-form-item-label"><label title="库存">库存</label></div>
          <input id="stock" type="text" placeholder="1"></div>
        </form>"""
        item = dict(self.item, quantity=3)
        paths = [agent.folder_for(self.key) / "main.jpg", agent.folder_for(self.key) / "detail.jpg"]
        with browser() as instance:
            page = instance.new_page()
            page.set_content(html)
            agent._fill_seller_form(page, item, paths)
            self.assertEqual(page.eval_on_selector("#img-up", "el => el.files.length"), 2)
            self.assertEqual(page.eval_on_selector("#vid-up", "el => el.files.length"), 0)
            self.assertIn("男士短袖", page.locator("#desc").inner_text())
            self.assertIn("雾蓝色款式", page.locator("#desc").inner_text())
            self.assertEqual(page.locator("#sell-price").input_value(), "69.90")
            self.assertEqual(page.locator("#orig-price").input_value(), "")
            self.assertEqual(page.locator("#stock").input_value(), "3")

            # 填写原价后，自动填表应同步填充原价输入框
            item_with_orig = dict(item, original_price="129.00")
            agent._fill_seller_form(page, item_with_orig, paths)
            self.assertEqual(page.locator("#orig-price").input_value(), "129.00")

    def test_public_wsy_card_extraction(self):
        html = """<div class="item">
          <a href="/item.htm?id=27620701"><img src="https://imgcdn.wsy.com/v/43255/demo.jpg"></a>
          <span>电商基地A001</span><span>￥45.00</span>
        </div>"""
        cards = extract_public_cards(html, "https://www.wsy.com/")
        self.assertIn("https://www.wsy.com/item.htm?id=27620701", cards)
        card = cards["https://www.wsy.com/item.htm?id=27620701"]
        self.assertEqual(card["price"], "45.00")
        self.assertIn("电商基地A001", card["source_title"])

    def test_real_wsy_detail_structure(self):
        html = """<!doctype html><meta name="description" content="网商园整站广告语">
        <div class="item-mb"><a>[现货] 2026秋冬圆领针织宽松男毛衣 MY9903</a></div>
        <span class="p_price J_p_price">82.00</span>
        <div class="wsy-booth tb-main-pic"><img src="https://imgcdn.wsy.com/v/1/main.jpg"></div>
        <div class="item-info">发货地 浙江杭州 上架时间: 2026-12-27</div>
        <dl class="J_Prop_Color"><dt>颜色</dt><dd>米白 藏青</dd></dl>
        <div class="item-main-c-l">
          <div class="li">版型分类:常规款</div>
          <div id="J_DivItemDesc"><span class="floor-loading"><img data-original="https://imgcdn.wsy.com/v/1/detail.jpg_800xA.jpg"></span></div>
        </div>"""
        parsed = parse_detail(html, "https://www.wsy.com/item.htm?id=27742253", demo=False)
        self.assertIn("圆领针织宽松男毛衣", parsed["source_title"])
        self.assertEqual(parsed["price"], "82.00")
        self.assertIn("浙江杭州", parsed["source_desc"])
        self.assertIn("版型分类:常规款", parsed["source_desc"])
        self.assertNotIn("网商园整站广告语", parsed["source_desc"])
        self.assertEqual(parsed["photos"], [
            "https://imgcdn.wsy.com/v/1/main.jpg",
            "https://imgcdn.wsy.com/v/1/detail.jpg_800xA.jpg",
        ])

    def test_workbench_visual_login_and_prefill_routes(self):
        client = TestClient(server.app)
        resp = client.get("/api/items")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("xianyu_login", body)
        self.assertIn("wsy_login", body)
        self.assertIn("seller.goofish.com", body["publish_url"])

        headers = {"X-Local-Action": "1", "Origin": "http://testserver"}
        with patch.object(agent, "open_xianyu_login", return_value={"status": "logged_in", "message": "ok"}) as m_xy:
            r1 = client.post("/api/login_xianyu", json={"demo": False}, headers=headers)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["status"], "logged_in")
            self.assertEqual(m_xy.call_count, 1)
        with patch.object(agent, "open_wsy_login", return_value={"status": "logged_in", "message": "ok"}) as m_wsy:
            r2 = client.post("/api/login_wsy", json={"demo": False}, headers=headers)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(m_wsy.call_count, 1)
        with patch.object(agent, "webpage", return_value={"id": self.key, "status": "form_filled", "message": "ok"}) as m_pf:
            r3 = client.post("/api/prefill", json={"demo": False, "keys": [self.key]}, headers=headers)
            self.assertEqual(r3.status_code, 200)
            m_pf.assert_called_once_with(self.key, wait_console=False, allow_demo=True)

    def test_multi_keyword_and_or_logic(self):
        self.assertTrue(match_keywords("男士秋冬圆领毛衣", keywords=["男", "毛衣"], logic="and"))
        self.assertFalse(match_keywords("男士秋冬圆领毛衣", keywords=["男", "夹克"], logic="and"))
        self.assertTrue(match_keywords("男士秋冬圆领毛衣", keywords=["夹克", "毛衣", "卫衣"], logic="or"))
        self.assertFalse(match_keywords("男士秋冬圆领毛衣", keywords=["夹克", "卫衣"], logic="or"))
        self.assertTrue(match_keywords("任意商品", keywords=[], logic="and"))

        html = (
            '<div class="goods-box">'
            '<a href="/item.htm?id=1">男士圆领短袖</a>'
            '<a href="/item.htm?id=2">男装立领夹克</a>'
            '<a href="/item.htm?id=3">女款针织毛衣</a>'
            '</div>'
        )
        self.assertEqual(
            list(links(html, "https://cs.wsy.com/new", keywords=["男", "夹克"], keyword_logic="and")),
            ["https://cs.wsy.com/item.htm?id=2"],
        )
        self.assertEqual(
            list(links(html, "https://cs.wsy.com/new", keywords=["短袖", "毛衣"], keyword_logic="or")),
            ["https://cs.wsy.com/item.htm?id=1", "https://cs.wsy.com/item.htm?id=3"],
        )

        or_rows = agent.agent_run(demo=True, keywords=["短袖", "夹克"], keyword_logic="or", limit=5)
        self.assertEqual(len(or_rows), 3)
        and_rows = agent.agent_run(demo=True, keywords=["男", "夹克"], keyword_logic="and", limit=5)
        self.assertEqual(len(and_rows), 1)
        self.assertEqual(and_rows[0]["status"], "skipped")

    def test_unknown_stock_defaults_quantity_to_one(self):
        class FakeCatalog:
            demo = False
            def __init__(self, stock_val, item_id):
                self._stock = stock_val
                self._id = item_id
            def fetch(self, link):
                return ({
                    "id": self._id, "url": link, "demo": False,
                    "source_title": "男士秋冬针织毛衣", "source_desc": "圆领宽松毛衣。",
                    "price": "82.00", "stock": self._stock, "photos": ["a", "b"],
                }, [b"\xff\xd8a", b"\xff\xd8b"])

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            key_unknown = "a" * 20
            with patch("crawler.product_id", return_value=key_unknown):
                agent.prepare_one(FakeCatalog(None, key_unknown), "https://www.wsy.com/item.htm?id=101", "男")
            saved_unknown = agent.read_product(key_unknown)
            self.assertEqual(saved_unknown["quantity"], 1)
            self.assertEqual(saved_unknown["original_price"], "82.00")
            self.assertEqual(saved_unknown["price"], "82.00")

            key_zero = "b" * 20
            with patch("crawler.product_id", return_value=key_zero):
                res = agent.prepare_one(FakeCatalog(0, key_zero), "https://www.wsy.com/item.htm?id=102", "男")
            self.assertEqual(res["status"], "sold_out")
            self.assertEqual(agent.read_product(key_zero)["quantity"], 0)

    def test_delete_products_and_batch_prefill_route(self):
        client = TestClient(server.app)
        headers = {"X-Local-Action": "1", "Origin": "http://testserver"}
        second = dict(valid_item(), id="2" * 20, source_title="男士夹克")
        agent.save_product_info(second, "reviewed", "测试2")
        agent.download_images(second, (b"jpeg1", b"jpeg2"))

        with patch.object(agent, "batch_webpage", return_value={"status": "form_filled", "filled": 2, "message": "ok"}) as m_batch:
            r_batch = client.post("/api/prefill", json={"demo": False, "keys": [self.key, second["id"]]}, headers=headers)
            self.assertEqual(r_batch.status_code, 200)
            m_batch.assert_called_once_with([self.key, second["id"]], allow_demo=True)

        # 跨模式删除应被拦截
        r_cross = client.post("/api/delete", json={"demo": True, "keys": [self.key]}, headers=headers)
        self.assertEqual(r_cross.status_code, 400)
        self.assertTrue((agent.folder_for(self.key) / "info.json").exists())

        # 同模式批量删除成功
        r_del = client.post("/api/delete", json={"demo": False, "keys": [self.key, second["id"]]}, headers=headers)
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json()["deleted"], 2)
        self.assertFalse((self.root / "online" / self.key).exists())
        self.assertFalse((self.root / "online" / second["id"]).exists())

    def test_visual_config_api_and_secret_safety(self):
        client = TestClient(server.app)
        headers = {"X-Local-Action": "1", "Origin": "http://testserver"}
        env_path = self.root / ".env"
        env_path.write_text("# comment\nDEEPSEEK_API_KEY=old-secret-token\nDEEPSEEK_MODEL=deepseek-flash\n", encoding="utf-8")
        with patch.object(agent, "ENV_FILE", env_path), patch.dict(os.environ, {"DEEPSEEK_API_KEY": "old-secret-token"}, clear=False):
            # 留空密钥只改模型，原密钥应保留且绝不出现在 /api/items 响应中
            r1 = client.post("/api/config", json={
                "DEEPSEEK_API_KEY": "",
                "DEEPSEEK_MODEL": "deepseek-chat",
                "WSY_CDN": "img.alicdn.com",
            }, headers=headers)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(os.environ["DEEPSEEK_API_KEY"], "old-secret-token")
            self.assertEqual(os.environ["DEEPSEEK_MODEL"], "deepseek-chat")
            saved_text = env_path.read_text(encoding="utf-8")
            self.assertIn("DEEPSEEK_API_KEY=old-secret-token", saved_text)
            self.assertIn("DEEPSEEK_MODEL=deepseek-chat", saved_text)
            self.assertIn("WSY_CDN=img.alicdn.com", saved_text)

            # 校验读接口不泄露任何密钥原文
            items_resp = client.get("/api/items").text
            self.assertNotIn("old-secret-token", items_resp)

            # 非法 XY_PV_LIST 应被拒绝
            r_bad = client.post("/api/config", json={"XY_PV_LIST": "not-json"}, headers=headers)
            self.assertEqual(r_bad.status_code, 400)

    def test_auto_pagination_collects_across_pages(self):
        from crawler import Catalog
        page1 = """<!doctype html><meta charset="utf-8">
        <div id="list"><div class="goods-box"><a href="/item.htm?id=1001">男士羽绒服第一页</a></div></div>
        <a class="a-jump" id="nextBtn" onclick="
          document.getElementById('list').innerHTML='<div class=goods-box><a href=/item.htm?id=1002>男士羽绒服第二页</a></div>';
          this.classList.add('disabled');
        ">下一页</a>"""
        with browser() as instance:
            cat = Catalog(instance, demo=True)
            def serve_paged(route):
                if route.request.url == "https://catalog.invalid/paged":
                    return route.fulfill(body=page1, content_type="text/html")
                return route.abort()
            cat.ctx.route("https://catalog.invalid/paged", serve_paged)
            only_p1 = list(cat.collect("https://catalog.invalid/paged", "羽绒服", max_pages=1))
            self.assertEqual(only_p1, ["https://catalog.invalid/item.htm?id=1001"])
            both_pages = list(cat.collect("https://catalog.invalid/paged", "羽绒服", max_pages=3))
            self.assertEqual(both_pages, [
                "https://catalog.invalid/item.htm?id=1001",
                "https://catalog.invalid/item.htm?id=1002",
            ])

    def test_original_price_review_and_open_folder_route(self):
        client = TestClient(server.app)
        headers = {"X-Local-Action": "1", "Origin": "http://testserver"}
        r_rev = client.post("/api/review", json={
            "demo": False, "keys": [self.key],
            "title": "男士短袖", "description": self.item["description"],
            "price": "69.90", "original_price": "119.5", "quantity": 2,
        }, headers=headers)
        self.assertEqual(r_rev.status_code, 200)
        saved = agent.read_product(self.key)
        self.assertEqual(saved["original_price"], "119.50")
        self.assertEqual(saved["quantity"], 2)

        with patch.object(agent, "open_storage_folder", return_value={"status": "opened", "message": "ok"}) as m_open:
            r_root = client.post("/api/open_folder", json={"demo": False, "keys": []}, headers=headers)
            self.assertEqual(r_root.status_code, 200)
            m_open.assert_called_with("", demo=False)
            r_demo = client.post("/api/open_folder", json={"demo": True, "keys": []}, headers=headers)
            self.assertEqual(r_demo.status_code, 200)
            m_open.assert_called_with("", demo=True)
            r_item = client.post("/api/open_folder", json={"demo": False, "keys": [self.key]}, headers=headers)
            self.assertEqual(r_item.status_code, 200)
            m_open.assert_called_with(self.key, demo=False)

    def test_online_and_demo_folder_separation_and_migration(self):
        # 构造一个旧版平铺离线目录和一个在线目录，验证自动归类分离
        legacy_demo = self.root / ("c" * 20)
        legacy_demo.mkdir()
        (legacy_demo / "info.json").write_text(json.dumps({"id": "c" * 20, "demo": True, "status": "draft"}), encoding="utf-8")
        moved = agent.migrate_product_folders()
        self.assertEqual(moved, 1)
        self.assertTrue((self.root / "demo" / ("c" * 20) / "info.json").exists())
        self.assertTrue((self.root / "online" / self.key / "info.json").exists())
        self.assertFalse(legacy_demo.exists())

    def test_review_history_tracks_individual_field_changes(self):
        # 1. 只改售价
        p1 = agent.review(self.key, self.item["title"], self.item["description"], "99.00", 1, "")
        self.assertIn("更改售价（69.90 → 99.00）", p1["history"][-1]["message"])
        self.assertNotIn("更改可售数量", p1["history"][-1]["message"])

        # 2. 只改可售数量
        p2 = agent.review(self.key, self.item["title"], self.item["description"], "99.00", 3, "")
        self.assertIn("更改可售数量（1 → 3）", p2["history"][-1]["message"])
        self.assertNotIn("更改售价", p2["history"][-1]["message"])

        # 3. 同时改标题、描述、原价
        new_desc = self.item["description"] + "欢迎咨询。"
        p3 = agent.review(self.key, "男士圆领短袖T恤", new_desc, "99.00", 3, "159.00")
        msg3 = p3["history"][-1]["message"]
        self.assertIn("更改商品标题（男士短袖 → 男士圆领短袖T恤）", msg3)
        self.assertIn("更改商品描述", msg3)
        self.assertIn("更改原价（空 → 159.00）", msg3)

        # 4. 无改动保存
        p4 = agent.review(self.key, "男士圆领短袖T恤", new_desc, "99.00", 3, "159.00")
        self.assertEqual(p4["history"][-1]["message"], "人工核对无改动，确认通过审核")

    def test_scan_pages_and_start_page_jump(self):
        from crawler import Catalog
        html = """<!doctype html><meta charset="utf-8">
        <div id="list"><div class="goods-box"><a href="/item.htm?id=2001">男士羽绒服第1页</a></div></div>
        <div class="beo-pagination"><ul>
          <li class="cur" id="curp"><a>1</a></li>
          <li><a class="a-jump" onclick="
            document.getElementById('list').innerHTML='<div class=goods-box><a href=/item.htm?id=2022>男士羽绒服第22页</a></div>';
            document.getElementById('curp').innerText='22';
          ">下一页</a></li>
        </ul>
        <span>跳转到</span><input id="jp" type="text"><span>页</span>
        <a onclick="
          var p=document.getElementById('jp').value;
          document.getElementById('list').innerHTML='<div class=goods-box><a href=/item.htm?id=20'+p+'>男士羽绒服第'+p+'页</a></div>';
          document.getElementById('curp').innerText=p;
        ">确定</a><span>共200页</span></div>"""
        self.assertEqual(parse_total_pages(html), 200)

        with browser() as instance:
            cat = Catalog(instance, demo=True)
            def serve_jump(route):
                if route.request.url == "https://catalog.invalid/jump":
                    return route.fulfill(body=html, content_type="text/html")
                return route.abort()
            cat.ctx.route("https://catalog.invalid/jump", serve_jump)

            scanned = cat.scan_pages("https://catalog.invalid/jump")
            self.assertEqual(scanned["total_pages"], 200)
            self.assertTrue(scanned["paginated"])

            jumped = list(cat.collect("https://catalog.invalid/jump", "羽绒服", start_page=21, max_pages=2))
            self.assertEqual(jumped, [
                "https://catalog.invalid/item.htm?id=2021",
                "https://catalog.invalid/item.htm?id=2022",
            ])

        client = TestClient(server.app)
        headers = {"X-Local-Action": "1", "Origin": "http://testserver"}
        self.assertEqual(client.get("/api/items").json()["max_pages_limit"], 50)
        with patch.object(agent, "scan_source_pages", return_value={"status": "scanned", "total_pages": 200, "paginated": True}) as m_scan:
            r_scan = client.post("/api/scan_pages", json={"demo": False, "urls": ["https://www.wsy.com/search.htm?q=1"]}, headers=headers)
            self.assertEqual(r_scan.status_code, 200)
            self.assertEqual(r_scan.json()["total_pages"], 200)
            self.assertEqual(m_scan.call_count, 1)
        # 超过 50 页应被后端校验拦截
        r_over = client.post("/api/collect", json={"demo": False, "urls": ["https://www.wsy.com/"], "max_pages": 51}, headers=headers)
        self.assertEqual(r_over.status_code, 422)

    def test_frontend_auto_batch_stops_at_exact_target_quota(self):
        html = (agent.ROOT / "index.html").read_text(encoding="utf-8")
        collect_calls = []
        with browser() as instance:
            ctx = instance.new_context()
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def serve(route):
                u = route.request.url
                if u == "http://127.0.0.1:8765/":
                    return route.fulfill(body=html, content_type="text/html")
                if u.endswith("/api/items"):
                    return route.fulfill(json={
                        "items": [], "key": True, "missing": [], "live": False,
                        "category": "", "division": "", "xianyu_login": True, "wsy_login": True,
                        "publish_url": agent.XIAN_YU_URL, "max_pages_limit": 50, "settings": {}, "busy": False,
                    })
                if u.endswith("/api/scan_pages"):
                    return route.fulfill(json={
                        "status": "scanned", "url": "https://www.wsy.com/search.htm?q=1",
                        "total_pages": 200, "paginated": True, "max_pages_limit": 50,
                        "message": "扫描完成：共 200 页",
                    })
                if u.endswith("/api/collect"):
                    body = json.loads(route.request.post_data or "{}")
                    collect_calls.append(body)
                    # 第1批返回4件，第2批最多按剩余配额返回（应为3件），共正好7件
                    n = 4 if len(collect_calls) == 1 else min(body["limit"], 5)
                    rows = [{"id": f"{len(collect_calls)}{i:019d}", "status": "draft", "message": "ok"} for i in range(n)]
                    return route.fulfill(json=rows)
                return route.abort()

            ctx.route("http://127.0.0.1:8765/**", serve)
            page.goto("http://127.0.0.1:8765/", wait_until="domcontentloaded")
            # 默认启动即进入线上真实商品模式
            self.assertIn("on", page.locator("#real").get_attribute("class") or "")
            page.fill("#limit", "7")
            page.fill("#maxPages", "2")
            page.click("#scanBtn")
            page.wait_for_selector("#scanPanel.show")
            # 扫描后计划扫描页数应默认为 0，且不会铺开几十上百个批次
            self.assertEqual(page.locator("#planPages").input_value(), "0")
            self.assertEqual(page.locator(".batch-chip").count(), 0)
            page.fill("#planPages", "7")
            page.fill("#maxPages", "2")
            page.dispatch_event("#maxPages", "change")

            # 默认自动分批开关必须为关闭
            self.assertFalse(page.is_checked("#autoBatch"))
            # 打开自动分批开关并启动
            page.check("#autoBatch")
            page.click("#start")
            # 达到7件后必须提前停止并弹出「已采集足够的数量」确认框
            page.wait_for_selector("#modalMask.show", timeout=10000)
            self.assertIn("已采集足够的数量", page.locator("#modalTitle").inner_text())
            self.assertIn("7 件", page.locator("#modalSub").inner_text())
            page.click("#modalCancel")
            self.assertEqual(errors, [])
            # 仅执行前2批（第2批只请求剩余配额3件），绝不跑到第3/4批
            self.assertEqual(len(collect_calls), 2)
            self.assertEqual(collect_calls[0]["limit"], 7)
            self.assertEqual(collect_calls[0]["start_page"], 1)
            self.assertEqual(collect_calls[1]["limit"], 3)
            self.assertEqual(collect_calls[1]["start_page"], 3)
            ctx.close()


if __name__ == "__main__":
    unittest.main()
