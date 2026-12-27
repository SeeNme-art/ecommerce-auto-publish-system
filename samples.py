"""离线样例由本地 HTML 和原创矢量服装示意图组成，绝不访问商品网站。"""
from urllib.parse import urlsplit, parse_qs

LIST_URL = "https://catalog.invalid/new"
ITEMS = [
    ("男士宽松圆领短袖", "雾蓝色，落肩版型，圆领短袖。", "59.90", 12, "#547692", "#e4edf4"),
    ("男装立领拉链夹克", "橄榄绿立领外套，前开拉链，左右双口袋。", "139.00", 5, "#606747", "#eeefe2"),
    ("男士翻领长袖衬衫", "杏色长袖衬衫，翻领设计，单排扣。", "89.50", 8, "#c69269", "#f8ebdf"),
    ("女款短袖", "女装样例，用于测试筛选。", "42.00", 0, "#bd9ba1", "#ffffff"),
]


def illustration(i, detail=False):
    color, bg = ITEMS[i][-2:]
    cut = "M96 59L59 76 24 135 65 159 80 139 80 248Q150 260 220 248L220 139 235 159 276 135 241 76 204 59 178 49Q150 66 122 49Z"
    trim = '<path d="M120 51Q150 95 180 51" fill="none" stroke="#20364a" opacity=".55" stroke-width="9"/>'
    if i in (1, 2):
        cut = "M116 48L68 71Q54 78 49 98L23 232 58 240 81 145 80 249Q150 258 220 249L219 145 242 240 277 232 251 98Q246 78 232 71L184 48Z"
        trim = '<path d="M150 67V253" stroke="#372d23" stroke-width="3"/>'
        if i == 1:
            trim += f'<path d="M114 70V36H186V70M92 202L117 166M208 202L183 166" fill="{color}" stroke="#383f31" stroke-width="5"/>'
        else:
            trim += '<path d="M113 56L121 32 150 63 179 32 187 56 171 88 150 65 129 88Z" fill="#dfb99b"/>'
            trim += "".join(f'<circle cx="150" cy="{y}" r="3" fill="white"/>' for y in range(95,235,26))
    view = "83 29 134 134" if detail else "0 0 300 300"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="600" height="600" viewBox="{view}">
    <defs><linearGradient id="g"><stop stop-color="#fff" stop-opacity=".08"/><stop offset=".21" stop-opacity=".16"/>
    <stop offset=".48" stop-color="#fff" stop-opacity=".04"/><stop offset=".79" stop-opacity=".19"/>
    <stop offset="1" stop-color="#fff" stop-opacity=".12"/></linearGradient></defs>
    <path fill="{bg}" d="M0 0H300V300H0Z"/><path d="{cut}" fill="{color}"/>
    <path d="{cut}" fill="url(#g)"/>{trim}
    <path d="M72 78L82 140M228 78L218 140M82 241Q150 250 218 241" fill="none" stroke="#fff" opacity=".27" stroke-width="2"/></svg>"""


def mock_site(context):
    tab = context.new_page()
    pictures = {}
    for i in range(len(ITEMS)):
        for kind in ("main", "detail"):
            tab.set_content(illustration(i, kind == "detail"))
            pictures[f"/{i}/{kind}.jpg"] = tab.locator("svg").screenshot(type="jpeg")
    tab.close()

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "catalog.invalid":
            return route.abort()
        if url.path in pictures:
            return route.fulfill(body=pictures[url.path], content_type="image/jpeg")
        if url.path == "/new":
            html = "".join(f'<div class="goods-box"><div class="goods-title"><a href="/item.htm?id={i}">{x[0]}</a></div></div>'
                           for i, x in enumerate(ITEMS))
        else:
            i = int(parse_qs(url.query)["id"][0])
            title, desc, price, stock = ITEMS[i][:4]
            html = f"""<h1>{title}</h1><span class="price">￥{price}</span><span class="stock">库存 {stock} 件</span>
            <div class="main-image"><img src="/{i}/main.jpg"></div>
            <div class="detail"><p>{desc}</p><img data-src="/{i}/detail.jpg"></div>"""
        route.fulfill(body='<meta charset="utf-8">'+html, content_type="text/html")
    context.route("**/*", serve)
    return pictures
