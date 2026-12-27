# 橙架 · 货源到闲鱼智能上架工作台

**橙架**是一款面向服装分销与闲鱼个人/团队卖家的**本机 AI 选品与自动化上架工作台**。  
打通「**网商园货源采集 → AI 规则增强文案生成 → 人机协同批量审核 → 闲鱼卖家端自动填表 / 官方 API 发布**」全流程，全程可视化交互，首次使用无需接触命令行或手动编辑配置文件。

> **设计原则**：本机单用户运行、密钥与登录态仅存本地、自动填表默认不替用户点击最终「发布」，兼顾效率与账号安全。

---

## 核心特性

### 1. 零代码可视化上手
- **一键可视化登录**：工作台右上角直接点击「登录网商园 ↗」与「登录咸鱼卖家端 ↗」，在专属 Chrome 中完成登录即自动持久化保存会话，后续复用无需反复扫码。
- **网页端配置热生效**：点击顶部「DeepSeek 配置」与「闲鱼 API 配置」弹窗即可完成密钥、模型、图床白名单与发布页地址设置，自动安全写入本地 `.env` 并即时生效，无需重启服务；读接口绝不回传密钥原文。
- **开箱即用离线演示**：内置原创矢量服装样例库，无账号、无 API 密钥也可完整体验采集、AI 改写、审核与模拟上架流程。

### 2. 智能选品与分批采集引擎（Playwright）
- **多关键词 `AND / OR` 组合筛选**：支持标签式添加多个标题关键词，一键切换 **全部满足（`AND`，如 `男 且 羽绒服`）** 或 **任一满足（`OR`，如 `羽绒服 或 裤子`）**。
- **两段式预检扫描 + 分批游标采集**：
  - 点击「扫描页数」识别列表真实总页数，设定「计划扫描页数」与「每批翻页」（内置单批 50 页防风控上限，超限自动弹窗提醒），自动切分为多个页码区间批次；
  - 每批自动跳转到对应起始页再向后翻页，列表页与详情页分离在独立标签页互不干扰。
- **累计目标配额与自动分批开关**：
  - 跨批次精确统计累计新采数量，自动按剩余配额采集，绝不超采；
  - 默认手动逐批执行；开启「自动分批采集」后自动按序连采并支持随时中止，**达到目标数量优先提前停止**并弹窗确认是否继续。
- **图片清洗与分类存储**：自动下载主图与详情大图并统一转为高质量 JPEG；在线采集商品与离线样例分别存放在 `data/products/online/` 和 `data/products/demo/`，支持一键打开本地储存目录及多选批量删除。

### 3. AI 规则增强文案引擎（DeepSeek + LangChain + RAG）
- **品类规则检索（轻量 RAG）**：根据商品标题与属性自动检索 `rules.md` 中的通用合规规范与品类写作规则（短袖、外套、衬衫、长裤等），约束模型基于已知事实生成文案。
- **结构化输出与自动纠错**：调用 DeepSeek API（支持 `deepseek-flash` / `deepseek-chat` 一键切换）输出严格 JSON，自动校验字数、外链、联系方式、极限词及无依据面料/成色承诺；若未通过校验自动带回原因修订。
- **交互式意见重写**：审核区内置现代化「按意见重写」弹窗，提供快捷优化标签与字数统计，支持多轮按需精修。

### 4. 高效审核、字段级审计与双通道上架
- **批量审核提效**：采集完成自动将来源价预填为「原价」与「售价」（售价默认等于原价），库存未知时可售数量默认设为 `1`（仅明确售罄时标记 `sold_out`）。
- **字段级变更审计日志**：保存审核时自动比对变更前后的差异，在「处理记录与回执」中精确记录 `更改售价`、`更改原价`、`更改可售数量`、`更改商品标题`、`更改商品描述` 及 AI 重写意见。
- **双通道上架适配**：
  - **卖家工作台通道（个人即装即用）**：深度适配闲鱼卖家工作台（`seller.goofish.com`），支持单件一键填表与左下角多选 **「批量咸鱼填表」**（同一 Chrome 窗口多标签页依次自动上传主图/详情图、填写标题描述、售价、原价与库存），停在发布前供人工核对类目与地址后手动发布；
  - **官方开放平台 API 通道（企业服务商扩展）**：内置闲鱼 TOP API 客户端（MD5 签名、`alibaba.idle.isv.media.upload`、`alibaba.idle.isv.item.publish`），配置齐全并启用后左下角按钮自动切换为 API 直发，具备幂等防重锁（`publish.lock`）与超时防重发机制。

---

## 系统架构

```mermaid
flowchart LR
    B["本地浏览器 (127.0.0.1:8765)"] --> UI["index.html 可视化工作台"]
    UI --> S["server.py (FastAPI 本地服务)"]
    S --> A["main.py (任务编排 / 审核审计 / 网页自动化)"]
    A --> C["crawler.py (Playwright 采集 / 扫描分页 / 跳页)"]
    C -. 离线演示 .-> M["samples.py (离线样例库)"]
    A --> AI["content_ai.py (LangChain + RAG + DeepSeek)"]
    AI --> R["rules.md (品类规则库)"]
    A --> D["data/products/online & demo"]
    A --> P["Playwright 闲鱼卖家端 (seller.goofish.com)"]
    A --> API["xianyu.py (闲鱼官方 TOP API)"]
```

---

## 快速开始

### 环境要求
- Python **3.10+**（推荐 Python 3.12）
- 系统已安装 Chrome 或 Edge（或使用 Playwright 自带 Chromium）

### 1. 安装依赖（Windows PowerShell）

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

### 2. 启动工作台

Windows 用户可直接双击项目根目录下的 **`启动工作台.cmd`**，或在终端运行：

```powershell
.\.venv\Scripts\python.exe main.py
```

启动后自动打开浏览器访问 `http://127.0.0.1:8765` 并**默认进入「真实商品（线上模式）」**（若端口已在运行则直接唤起浏览器，不会重复启动报错）。在终端按 `Ctrl+C` 退出服务。

---

## 4 步使用指南

1. **完成账号与模型配置**：启动后默认处于 **「真实商品」** 模式（如需无账号体验，可随时点右上角切换到「离线演示」模式）：
   - 点击 **「登录网商园 ↗」** 完成货源站登录；
   - 点击 **「登录咸鱼卖家端 ↗」** 完成闲鱼卖家工作台登录；
   - 点击 **「DeepSeek 未配置 · 点击填写」** 填入你的 DeepSeek API Key（默认已配置常用图床域名 `img.alicdn.com`）。
2. **选品采集与 AI 生成**：
   - 粘贴网商园商品页、搜索页或分类页链接，设置「数量上限」与 `AND / OR` 多关键词标签；
   - 大范围列表可先点击 **「扫描页数」** 查看总页数，再填写「计划扫描页数」与「每批翻页」自动切分批次（可手动逐批点选，也可开启「自动分批采集」）。
3. **审核与润色**：
   - 核对主图/详情图、AI 生成的标题与描述、自动预填的售价/原价与可售数量，可点击「按意见重写」继续润色；
   - 点击 **「保存并通过审核」**，系统自动在「处理记录与回执」中记录每个改动字段的精确变更日志。
4. **一键上架到闲鱼**：
   - 单件可直接点右侧 **「咸鱼卖家端自动填表 ↗」**；
   - 多件可在左侧勾选已审核商品后点左下角 **「批量咸鱼填表」**，在同一 Chrome 窗口内自动打开多个已填好的发布标签页，核对无误后手动点击发布（若已配置并启用企业 TOP API，则自动切换为 API 提交）。

---

## 目录结构

```text
.
├── main.py             # 核心调度器、状态与审计日志、浏览器登录与卖家端填表、CLI 入口
├── crawler.py          # Playwright 采集、域名白名单、AND/OR 筛选、页数扫描与跳页翻页
├── content_ai.py       # LangChain 提示词编排、品类规则 RAG 检索、DeepSeek 调用与合规校验
├── rules.md            # 可扩展的品类文案写作与合规规则库
├── xianyu.py           # 闲鱼开放平台 TOP API 适配器（签名、传图、发品、幂等与容错）
├── server.py           # FastAPI 本机工作台服务（CSRF/TrustedHost/CSP 安全策略、配置热更新）
├── index.html          # 单页零构建前端工作台 UI
├── samples.py          # 离线矢量服装样例库
├── test_project.py     # 25 项自动化单元测试（含 Playwright 前端与表单仿真测试）
├── 启动工作台.cmd       # Windows 一键启动脚本
├── .env.example        # 环境变量配置模板
└── requirements.txt    # Python 依赖列表
```

运行期本地数据存放在 `data/` 目录（默认已被 `.gitignore` 忽略）：
- `data/products/online/`：在线真实采集商品（每个商品以 20 位链接哈希分目录，含 `main.jpg`、`detail.jpg`、`info.json`）
- `data/products/demo/`：离线演示样例商品
- `data/wsy-session.json`：网商园登录会话
- `data/profile/`：闲鱼卖家端持久化浏览器目录

---

## 配置说明

所有常用配置均可直接在工作台右上角弹窗中填写并即时生效，也可手动复制 `.env.example` 为 `.env` 编辑：

| 配置项 | 必填 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 真实 AI 生成必填 | DeepSeek API 密钥 |
| `DEEPSEEK_MODEL` | 否 | 默认 `deepseek-flash`，支持切换 `deepseek-chat` |
| `WSY_CDN` | 建议填写 | 允许下载商品图的额外图片域名白名单，逗号分隔（默认 `img.alicdn.com`） |
| `XIANYU_PUBLISH_URL` | 否 | 咸鱼卖家发布页地址，默认 `https://seller.goofish.com/?site=COMMONPRO#/seller-item/publish` |
| `BROWSER_CHANNEL` | 否 | 留空自动依次尝试系统 Chrome、Edge 与 Playwright Chromium；指定 Edge 可填 `msedge` |
| `TOP_APP_KEY` 等 7 项 + `ENABLE_LIVE_PUBLISH` | 仅企业 API 通道 | 闲鱼开放平台企业服务商参数，个人走卖家工作台自动填表通道无需填写 |

---

## 命令行（CLI）用法

除 Web 工作台外，也支持通过命令行进行批处理与自动化集成：

```powershell
# 查看任务规划工具链
.\.venv\Scripts\python.exe main.py --plan

# 运行离线演示采集
.\.venv\Scripts\python.exe main.py --demo --keyword 男 --limit 3

# 真实多关键词与翻页采集
.\.venv\Scripts\python.exe main.py --url "https://www.wsy.com/search.htm?search_type=item&q=羽绒服&pid=0" --keyword "男,羽绒服" --keyword-logic and --start-page 1 --max-pages 3 --limit 5

# 命令行登录与单品网页填表预览
.\.venv\Scripts\python.exe main.py --login-wsy
.\.venv\Scripts\python.exe main.py --login-xianyu
.\.venv\Scripts\python.exe main.py --preview <20位商品ID>
```

---

## 自动化测试

项目内置 25 项本地自动化测试，覆盖爬虫边界、实站 DOM 解析、翻页跳页、RAG 纠错重试、TOP API 协议与超时防重、卖家端自动填表、自动分批配额控制、字段级审计日志与密钥脱敏等核心场景：

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```

---

## 安全与合规声明

- **本地数据隔离**：服务仅监听 `127.0.0.1:8765`，写接口校验本机同源头，读接口绝不输出密钥原文。
- **隐私保护**：请勿将 `.env`、`.env.*`、`data/`、`data_backup/` 提交至公开代码仓库（`.gitignore` 已默认屏蔽）。
- **合规使用**：仅采集和使用您拥有合法授权的商品资料与图片，遵守各平台服务条款；AI 生成文案在正式发布前请务必人工核实面料、成色、尺码与售后信息。
