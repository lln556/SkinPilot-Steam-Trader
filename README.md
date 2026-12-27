# SkinPilot · 饰航

**Steam 饰品自动交易工作台** · BUFF 选品与买入、CS2 饰品库存、Steam 市场上架、调价和成交对账。

SkinPilot is a self-hosted Steam skin trading dashboard for BUFF sourcing, CS2 inventory, market listings and settlement tracking.

[快速开始](#-快速开始) · [策略中心](docs/strategy-guide.md) · [策略预演](docs/strategy-preview.md) · [BUFF 会话导入](docs/buff-extension.md) · [交易与调价](docs/trading-lifecycle.md) · [来源与许可](docs/NOTICE.md)

> 命令中的 `OWNER` 是占位符，请替换成仓库所有者。
> 已部署的实例只需更新 Git 远端。请保留原安装目录、Compose 项目名、数据卷及环境变量；不要另起一套买入服务。
>
> `git remote set-url origin https://github.com/OWNER/SkinPilot-Steam-Trader.git`

## 核心功能

- **任务**：查看运行中的策略、预算、等待原因和登录状态。只读模式下只能查阅记录和预演策略，不会执行交易。
- **交易与资产**：核对订单、库存和挂单，查看逐件时间线与成交到账金额。挂单消失不代表成交。
- **策略**：按成交量、波动和价格趋势筛选，在历史检查记录上预演规则。交易冷却期间价格可能变化，历史结果不保证未来收益。
- **行情与游戏折扣**：查看饰品价格与历史成交量，按折扣或好评率筛选 Steam 游戏，生成分享卡片。
- **设置**：管理登录、代理、Steam 令牌和 PushPlus 异常提醒。通知不参与付款。

许可证见 [GPL v3](LICENSE)，项目来源与兼容标识见 [来源与许可](docs/NOTICE.md)。

---

## 🚀 快速开始

### 环境要求

- **Python**: 3.10 或更高版本（[下载](https://www.python.org/downloads/)）
- **操作系统**: Windows 10/11（推荐）、带桌面环境的 Linux，或无桌面 Linux 服务器
- **网络**: 需要能够正常访问 Steam 社区

> [!IMPORTANT]
> **国内用户必读：** 由于网络限制，运行前请务必开启 **Steam 加速器**（如 [Steam++/Watt Toolkit](https://steampp.net/)、加速器等），否则程序将无法正常连接 Steam 社区，导致登录失败或行情数据拉取超时。

### 安装步骤

**第 1 步：克隆项目**

```bash
git clone https://github.com/OWNER/SkinPilot-Steam-Trader.git
cd SkinPilot-Steam-Trader
```

**第 2 步：安装依赖**

```bash
# 二选一：桌面/本地运行
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 二选一：无桌面 Linux 服务器（避免安装 pywebview）
pip install -r requirements-server.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 安装 Playwright 浏览器（Linux 服务器推荐 --with-deps）
python -m playwright install chromium
# Linux 服务器：
python -m playwright install --with-deps chromium
```

**第 3 步：启动程序**

```bash
python run.py
```

程序启动后将自动弹出 Web 控制台，按照首页的**「快速开始」**卡片引导完成配置即可。

#### 本地桌面与服务器模式

`python run.py` 会自动判断运行环境：

- 有桌面环境时进入 **desktop 模式**，绑定 `127.0.0.1:28472` 并尝试打开本地窗口/浏览器。
- 无桌面 Linux 或服务进程中进入 **server 模式**，绑定 `0.0.0.0:28472`，需要用外部浏览器访问。
- 首次非交互运行时需要先确认免责声明，可在确认已阅读后设置 `AETHERSWAP_AGREE_DISCLAIMER=1`。

常用环境变量：

```bash
# 强制服务器模式
set AETHERSWAP_MODE=server        # Windows PowerShell 可用 $env:AETHERSWAP_MODE="server"
export AETHERSWAP_MODE=server     # Linux/macOS

# 修改监听地址和端口
set AETHERSWAP_HOST=0.0.0.0
set AETHERSWAP_PORT=28472

# 非交互服务启动时跳过免责声明输入
set AETHERSWAP_AGREE_DISCLAIMER=1
```

#### Docker 部署

使用 Docker 可在无桌面 Linux 服务器上一键启动，无需手动安装 Playwright 系统依赖。

**前置条件**：已安装 [Docker](https://docs.docker.com/get-docker/) 与 [Docker Compose](https://docs.docker.com/compose/install/)。

```bash
# 1. 克隆项目并进入目录
git clone https://github.com/OWNER/SkinPilot-Steam-Trader.git
cd SkinPilot-Steam-Trader

# 2. 准备环境变量（可选，Docker Compose 会自动读取 .env）
cp .env.example .env

# 3. 确保 config/ 目录存在（首次运行会自动创建数据库等文件）
mkdir -p config log

# 4. 构建并启动
docker compose up -d --build

# 5. 查看日志
docker compose logs -f
```

启动后通过浏览器访问 `http://<服务器IP>:28472` 打开 Web 控制台。若要修改宿主机访问端口，请在 `.env` 中设置 `AETHERSWAP_HOST_PORT`，容器内监听端口会保持为 `28472`。**强烈建议配置 Nginx 反向代理与访问鉴权，不要将管理面板直接暴露在公网。**

常用命令：

```bash
docker compose ps          # 查看容器状态
docker compose stop        # 停止服务
docker compose down        # 停止并移除容器
docker compose restart     # 重启服务
```

`config/` 与 `log/` 目录通过 volume 挂载持久化，容器重建后数据不会丢失。容器内以非 root 用户（uid 1000）运行；若遇到权限问题，请确保宿主机 `config/` 与 `log/` 目录对 uid 1000 可写。

如果启动时报 `cannot import name 'Sentinel' from 'typing_extensions'`，说明本机 `typing_extensions` 版本过旧，请执行：

```bash
python -m pip install --upgrade typing_extensions
# 或重新安装项目依赖
python -m pip install -r requirements.txt
```



### 引导流程（约 3 分钟）

```
打开控制台 → 填写手机令牌密钥 → 添加 Steam 账号并验证 → 启动自动任务 🎉
```

1. 观察首页**「快速开始」**待办卡片，逐项完成配置
2. 在【系统设置】中填写 `shared_secret`、`identity_secret` 及通知 Token
3. 在【账号管理】中添加 Steam 账号，点击「验证」自动完成模拟登录
4. 返回首页，点击**「启动任务」**，坐等余额入账 🚀

---

## 🧭 策略中心使用教程

策略中心用于管理自动购入和自动出售的交易决策。现在交易相关参数不再混在设置页里，设置页主要保留账号、通知、代理、刷新、系统等全局配置；具体买什么、怎么买、何时卖、如何定价，请进入左侧导航的【策略中心】。

### 1. 三个工作区

顶部可以切换：

- **购入策略**：决定候选饰品如何过滤、如何校验 Buff/Steam 价格、如何做历史稳定性和采购上限保护，最后是否进入 Buff 锁单付款流程。
- **出售策略**：决定库存饰品如何过滤、同名在售上限、Steam 定价、趋势等待、利润比例保护，最后是否自动上架。
- **模块管理**：查看内置模块和用户导入模块；也能查看声明式模块可读取的数据字段、可用比较操作符和运行阶段。

### 2. 系统策略和自定义策略

- 系统预设策略的模块结构只读，保证默认流程始终可恢复；模块参数可以直接编辑并保存。
- 系统预设策略支持“恢复默认”，会把所有模块参数重置为内置默认值并保存到配置。
- 如果想调整系统策略的模块增删、启用状态或排序，请先点击复制，生成自定义策略后再编辑。
- 自定义策略可以保存、删除、导入、导出和启用。
- 启用策略前会显示与当前启用策略的差异摘要；可以先从“检查记录与预演”比较参数对真实检查结果的影响。

### 3. 模块编辑规则

策略由一串模块组成。每个模块都有类型、参数、依赖和互斥限制。

- 固定模块不能删除，避免用户把流程删到无法运行。
- 非固定模块支持添加、删除、启用/禁用和长按拖拽排序。
- 出售策略的基础库存校验和上架动作会固定保留；定价核心可以在“价格墙定价”和“墙+断层一体定价”之间替换，添加新定价核心时会自动移除互斥模块。
- 参数可以直接在右侧/下方参数面板编辑，保存时会校验类型、范围和枚举值。
- 模块数量有限制；重复添加、依赖缺失、顺序错误、互斥冲突都会被阻止。
- 模拟运行是 dry-run，不会触发 Buff 锁单、付款等待或 Steam 上架。

自动上架后，操作记录会区分“上架状态待核实”“待 Steam 确认”和“出售中”。开启【系统设置 → 自动确认上架】并配置 `identity_secret` 后，程序只会确认本地购买记录对应的市场挂单；`device_id` 可留空，程序会按当前 Steam 账号生成。确认请求成功后还会读取市场状态，确认正式在售后才显示“出售中”。暂未完成的确认会在后台在售检查时重试，也可以点击该物品的“确认上架”或“核实状态”；未配置确认密钥时，请在 Steam App 中手动确认。

切换出售策略不会自动调整已有挂单。手动下架后，程序会核实物品返回库存后的资产 ID（可能保持不变）；重新上架会使用当时启用的策略，并可能再次触发 Steam 确认。

### 4. 用户自定义模块

当前版本开放的是**安全声明式模块**，而不是任意代码执行。

声明式模块 manifest 示例：

```json
{
  "id": "custom.sell.price_floor",
  "name": "出售底价保护",
  "module_kind": "declarative",
  "strategy_types": ["sell"],
  "uses_modules": ["pricing.steam_wall_price"],
  "stage": "sell.listing_guard",
  "conditions": [
    {
      "left": "outputs.pricing.steam_wall_price.list_price",
      "op": "gte",
      "value": 15
    }
  ],
  "fail_status": "reject",
  "message": "上架价低于自定义底价，跳过出售"
}
```

常用字段说明：

| 字段 | 说明 |
|---|---|
| `id` | 模块唯一 ID，不能覆盖内置模块 |
| `module_kind` | 当前可启用值为 `declarative` |
| `strategy_types` | `buy` 或 `sell`，也可以同时声明 |
| `stage` | 运行阶段；购入为 `buy.candidate_guard`，出售为 `sell.listing_guard` |
| `uses_modules` | 声明依赖哪些前置模块输出，系统会校验顺序 |
| `conditions` | 条件列表，支持 `eq/ne/gt/gte/lt/lte/contains/in/exists/between` 等操作 |
| `fail_status` | 条件不满足时返回 `reject`、`wait`、`pass` 或 `error` |
| `message` | 决策解释和日志中显示的原因 |

声明式模块能读取 `item`、`buy_record`、`listing`、`config` 和前置模块 `outputs`。例如：

- `item.daily_volume`
- `item.min_price`
- `listing.list_price`
- `buy_record.price`
- `outputs.buy.steam_sell_depth.estimated_ratio`
- `outputs.pricing.steam_wall_price.list_price`

带有 `code`、`source`、`entrypoint`、`command` 等字段的外部代码模块只会登记展示，不会执行，也不能加入启用链。这是为了避免用户代码直接影响锁单、付款、上架等高风险动作。

### 5. 推荐使用流程

1. 在【策略中心】选择购入或出售策略。
2. 如果只改系统策略参数，可以直接编辑并保存；如果要调整模块顺序、启用状态或增删模块，请先复制为自定义策略。
3. 调整模块参数，或在自定义策略中调整模块顺序和启用状态。
4. 打开“检查记录与预演”，选择真实检查，阅读原因并在固定数据上比较临时参数。缺少后续行情时会显示无法判断，可主动刷新为新版本。
5. 对预演参数满意后另存为未启用副本；检查数据缺口及模块依赖后，再决定是否启用。
6. 在策略管理页面单独启用策略，并观察真实检查结果。

检查记录保留最近 7 天、最多 10,000 条；自动调价仅提供解释。详见[策略预演使用说明](docs/strategy-preview.md)。

---

## ⚙️ 工作原理

SkinPilot 通过两条后台流程处理交易：

### 采买 Pipeline

```
SteamDT 行情接口 → 折扣筛选 → 稳定性分析(CV/R²) → 防呆校验 → Buff 自动下单
```

1. **实时选品**：对接 SteamDT 接口，拉取综合折扣最优的饰品列表
2. **稳定性过滤**：请求 Steam 历史价格数据，计算 `CV`（变异系数）与 `R²`（趋势拟合度），自动剔除高波动品
3. **安全下单**：验证每日限购数量、最低折扣等防呆条件后，通过预检后在 BUFF 提交单件订单

> **自动付款范围**：自动买入仅放行 BUFF 的 CS2 单件订单。微信或支付宝是渠道选择，不代表已开通免密。必须由 BUFF 预检确认该渠道可用、已免密、没有额外费用且不需要额外验证，才允许下单。批量、多平台和 DOTA 2 暂不执行交易；行情可用不代表支持自动扣款。

### 出售 & 数据沉淀 Pipeline

```
库存监听 → 获取 Steam 寄售深度 → 自动上架 → 令牌签名确认 → 交易数据入库
```

1. **库存监听**：智能检测 Steam 新入库饰品，自动触发上架流程
2. **令牌无感确认**：使用 `identity_secret` 自动签署 Steam 商品上架二次确认
3. **数据沉淀**：订单完成后永久记录进销存信息，精确计算每笔余额的实际折损比率

---

## 🔧 进阶配置

账号、通知、代理、刷新、系统等全局参数可在 Web 控制台的【系统设置】中实时调整，**修改立即生效，无需重启**。购入/出售决策相关参数请在【策略中心】中通过模块参数管理。

### 常用参数说明

| 参数 | 默认值 | 说明 |
|---|---|---|
| `stability.days` | `30` | 历史价格回溯天数，天数越长分析越稳健 |
| `stability.cv_threshold` | `0.05` | 波动率上限，调高可买入更多品类（风险同步上升） |
| `stability.r2_threshold` | `0.7` | 趋势拟合度下限，调低可接受更多震荡走势品 |
| `pipeline.max_daily_buy` | - | 每日最大购买金额上限，用于资金风控 |
| `strategies.active_buy_strategy_id` | `system.buy.default` | 当前启用的购入策略 ID |
| `strategies.active_sell_strategy_id` | 自动兼容旧配置 | 当前启用的出售策略 ID |
| `pipeline.sell_strategy` | `4` | 旧版出售策略兼容字段；新版本建议在【策略中心】切换出售策略 |
| `proxy_pool` | - | 自定义代理列表，留空则使用内置 Webshare 自动轮换 |

> **保守策略提示**：默认策略极度保守（宁少赚不亏本）。若想提高买入频率，建议复制系统购入策略后，在【策略中心】调整历史稳定性、最高折扣、卖压保护等模块参数，并先通过真实检查记录进行策略预演。

### 自动付款、核单与续跑

浏览器只负责操作和查看状态。只要后台服务在运行，关闭网页不影响已启动的任务。不需要上传截图、扫描付款码、回复邮件或点击「已支付」。

1. 在「策略」核对预算和入场条件，在「任务」确认账号、运行时段和剩余额度。启动使用已经保存的配置，不会顺带保存页面草稿。预算为 0 时不创建新订单。
2. 下单后只查询原订单。订单号、商品、金额、付款时间和状态必须互相吻合，才会记账并进入履约。订单已经创建、返回了链接或没有返回链接，都不算扣款证明。
3. 暂时查不到凭证时，暂停新买入。证据完整且登录正常的单件订单会由后台继续核对；迟到的扣款凭证可以补记，**不会自动重启已停止的买入任务**。已明确退款或确认未扣款且关闭的订单不补成待收货。
4. 「继续本轮」沿用已购笔数和支出，额度不会因停止或重启而增加。「开启新一轮」需要另行确认。恢复交易备份不会恢复支出授权。未核订单不能通过启动、重置或导入绕过。
5. 缺订单号、账号不符、平台验证、登录失效或结果相互矛盾时，先查看「任务」的提示及运行日志。原单未核实前不要更换交易身份、清除记录或重复购买。限流期间按服务端冷却时间等待。

> **付款后报价：** 已在报价中的订单不重复催发。其余订单按 BUFF 状态决定是否请求卖家发起报价。启用 `buff.auto_send_buyer_offer=true`（默认关闭）后，遇到明确要求买家发报价的订单，会重新核实订单号、商品、金额、付款时间、报价期限和绑定 Steam 账号，再调用 BUFF 官方的买家报价接口。此方式在本机加密 Steam 会话 Cookie 后交给 BUFF 官方服务器，由其按订单代发报价；不发送账号密码或令牌密钥。后台对账也会处理有效期内漏发的订单。每笔订单的发送尝试保存至 `config/buff_buyer_offers.json`，超时或重启后不重复提交；接口接收请求不代表物品已到账，最终以 BUFF 订单及 Steam 库存对账为准。自动报价未完成时保留已付款记录并提醒人工处理；自动报价失败的卖家后续会被跳过。

> **收货同步与自动出售：** 收货任务在购买循环的等待阶段执行。已在 App 收货的订单，会核对 BUFF 订单号、商品、金额、绑定 Steam 账号与成功状态，再以物品名称、类别、模板号和精确磨损值唯一匹配当前 Steam 库存，补全资产 ID。缺少证据或匹配有歧义时保留待收货，不按同名物品猜测。已结束的失败或退款订单保存至 `config/buff_receipt_archive.json` 后移出购买持仓。可用 `POST /api/purchases/reconcile_receipts` 手动触发一次检查。收货完成后仍会定期刷新库存，保护期解除后按现有出售策略判断上架。

---

## 🏗 项目结构

```
SkinPilot-Steam-Trader/
├── app/                   # FastAPI 后端核心
│   ├── api.py             # FastAPI/ASGI 应用实例与路由注册
│   ├── main.py            # 桌面 / 服务器运行启动器
│   ├── runtime_env.py     # 桌面/服务器模式自动判断
│   ├── strategy_engine.py # 策略中心、模块校验、模拟运行与运行时接入
│   ├── pipeline_steps.py  # 采买 / 出售 Pipeline 逻辑
│   ├── database.py        # SQLModel ORM & 数据库操作
│   ├── routes/            # FastAPI 路由，包含策略中心 API
│   └── services/          # 后台任务队列与调度
├── buff/                  # Buff 平台接口封装
├── steam/                 # Steam API & Playwright 自动化
├── steamdt/               # SteamDT 行情数据接口
├── utils/                 # 公共工具（代理、推送、配置等）
├── web/                   # 前端静态文件（HTML/JS/CSS）
├── tests/                 # 单元测试套件
├── run.py                 # 一键启动入口
├── requirements.txt       # 桌面/本地运行依赖清单
└── requirements-server.txt # 无桌面服务器依赖清单
```

---

## 🧪 运行测试

```bash
# 运行全部单元测试
pytest -q

# 运行策略中心专项测试
pytest tests/test_strategies.py -q

# 前端脚本语法检查
node --check web/js/strategies.js web/js/main.js web/js/utils.js
```

---

## 💡 常见问题 FAQ

<details>
<summary><b>Q：报错获取不到历史数据？</b></summary>

请检查steam是否完成登录，历史数据获取需要登录信息用于获取。

</details>


<details>
<summary><b>Q：我只想倒箱子怎么设置？</b></summary>

将销售量过滤参数设置为2000后适当调整参数即可。

</details>

<details>
<summary><b>Q：启动后控制台窗口打不开？</b></summary>

请确认依赖安装无报错。若为端口占用，可设置 `AETHERSWAP_PORT=其他端口`，或直接使用 `python -m uvicorn app.api:app --host 0.0.0.0 --port 其他端口`。

如果报错类似 `cannot import name 'Sentinel' from 'typing_extensions'`，请升级依赖：

```bash
python -m pip install --upgrade typing_extensions
python -m pip install -r requirements.txt
```

</details>

<details>
<summary><b>Q：账号登录失败 / Cookie 提取不到？</b></summary>

请确保当前网络（加速器）能够访问 Steam 社区。若自动登录持续失败，可在【账号管理】中手动填入从浏览器获取的 Cookie 作为备用方案。

</details>

<details>
<summary><b>Q：系统频繁提示"因波动率/斜率放弃购买"？</b></summary>

这是正常的保守行为。若希望增加买入频率，请在设置中将 `cv_threshold` 调至 `0.08`，并降低 `r2_threshold` 至 `0.6` 左右。调整前请充分理解风险。

</details>

<details>
<summary><b>Q：如何部署到 Linux 服务器？</b></summary>

SkinPilot 支持无桌面的 Linux 环境。直接运行：

```bash
pip install -r requirements-server.txt
python -m playwright install --with-deps chromium
AETHERSWAP_MODE=server AETHERSWAP_AGREE_DISCLAIMER=1 python run.py
```

也可以直接运行 Uvicorn：

```bash
python -m uvicorn app.api:app --host 0.0.0.0 --port 28472
```

`python run.py` 会自动判断当前环境：有桌面时打开本地窗口，无桌面 Linux/服务器环境则进入服务器模式并监听 `0.0.0.0:28472`。可通过 `AETHERSWAP_MODE=server|desktop`、`AETHERSWAP_HOST`、`AETHERSWAP_PORT` 覆盖默认行为；首次以非交互服务运行时，确认已阅读免责声明后可设置 `AETHERSWAP_AGREE_DISCLAIMER=1`。

再通过外部浏览器访问服务器 IP 即可。**强烈建议配置 Nginx 反向代理与访问鉴权，不要将管理面板直接暴露在公网。**

</details>

<details>
<summary><b>Q：策略中心里的用户模块可以直接执行代码吗？</b></summary>

不可以。当前版本只允许启用 `module_kind: "declarative"` 的安全声明式模块；它只能读取上下文和前置模块输出，再用白名单操作符做判断。带 `code`、`source`、`entrypoint`、`command` 等字段的外部代码模块只会登记展示，不会执行，也不能加入启用链。

</details>

<details>
<summary><b>Q：Buff Cookie 过期了怎么办？</b></summary>

在首页的 **BUFF 登录**卡片点击「检测登录」，查看服务器保存的会话是否仍有效。失效后可选择「从浏览器导入」或「手动填写」，不必等待登录提醒弹窗。

Chrome 扩展可从卡片中的安装指南下载，解压后在 `chrome://extensions` 开启开发者模式并「加载已解压的扩展程序」。在扩展中授权当前 SkinPilot 地址，登录同一 Chrome 个人资料中的 BUFF，再回到首页发起导入并确认目标地址。详细步骤见 [BUFF 扩展安装与使用](docs/buff-extension.md)。

服务端会核实 BUFF 绑定的 Steam 账号，验证通过才替换 Cookie。买入运行、待付款或订单尚未核实时不能替换。更新成功后不会自动启动买入，请确认状态后手动开始；网络异常与限流不等同于登录失效。

</details>

---

## 🤝 参与贡献

欢迎任何形式的贡献！请遵循以下流程：

1. **Fork** 本仓库。
2. 基于 `main` 创建你的特性分支：`git checkout -b feature/my-awesome-feature`
3. 提交你的更改：`git commit -m 'feat: add some awesome feature'`
4. 推送到远端：`git push origin feature/my-awesome-feature`
5. 发起一个 **Pull Request**

修改代码前请先运行测试（`python -m pytest tests/`），交易相关逻辑的改动需要附带回归测试。

提交问题时请附复现步骤和必要的脱敏日志，不要提供账号、凭据或原始订单数据。

---

## 🗺 Roadmap

> 以下为计划中的功能，欢迎通过 Issue 或 PR 参与建设！

- [ ] **更多交易平台接入**
  - [ ] C5Game 平台对接
  - [ ] IGXE 平台对接
  - [ ] 悠悠有品平台对接
- [ ] **更多支付方式**
  - [x] 微信支付
  - [x] 支付宝支付
- [ ] **移动端 / 响应式 UI 适配**
- [x] **Docker 一键部署支持**
- [ ] **多账号并发任务调度**

---

## 📄 开发者说明

- **后端栈**：`Python 3.10+` · `FastAPI` · `SQLModel (PostgreSQL / SQLite)` · `Playwright`
- **前端栈**：原生 `HTML / JS / CSS`（无框架依赖）
- **并发机制**：异步 + 多线程融合的后台 Task Queue（`app/services/workers`）
- **扩展性**：高内聚、低耦合的模块化设计，接入 C5、IGXE 等其他平台仅需添加对应 API 封装层

---

## ⚠️ 免责声明

> **在使用、克隆或下载本项目前，请务必仔细阅读本免责声明。您的任何使用行为（包括但不限于下载、安装、运行、修改及分发本项目代码）均被视为对本声明全部条款的无条件知晓、认可及接受。若您不同意本声明的任何内容，请立即停止使用本项目并删除所有相关文件。**

1. **学习与研究目的**：本项目完全开源且免费，仅作为 Python 自动化操作、数据爬取、全栈架构及数学模型应用的**学习、交流与技术验证**之用。项目本身并未集成任何用于破解、攻击或恶意破坏第三方平台的基础设施。**严禁**将本项目或其任何衍生版本用于任何非法、违规或违反第三方平台（如 Steam、网易 Buff 等）《用户协议》及《服务条款》的商业或黑产行为。因违规使用导致的任何法律红线触碰，均由使用者自行承担全部法律及连带责任。
2. **账号风控与封禁风险**：Steam 及相关饰品交易平台针对“使用自动化脚本、API 滥用、机器批量操作”等行为持有严格的零容忍政策及风控机制。使用本项目进行实盘交易，存在**账号被红信、API 封禁及资产被永久冻结的风险**。使用者应当充分了解此风险，做好风控隔离处理（如使用独立代理、限制请求频率等）。**因使用本项目导致的任何账号限制、封禁或资产清零，本项目及开发者（含代码贡献者）概不负责，不承担任何形式的赔偿或连带责任。**
3. **市场波动与资金损失风险**：虚拟饰品市场受多方因素影响（包括但不限于平台政策变更、游戏更新、外汇波动等），存在极大的市场不确定性与暴雷风险。本项目内置的任何算法、趋势拟合（如 CV、R²）及数据分析功能，仅基于历史数据进行学术性质的模型推演与展示，**不构成任何形式的投资、购买或理财建议**。实际运行中的任何异常（如：网络延迟、接口报错、算法偏差或不可预见的黑天鹅事件）均可能导致高挂低售或财产损失。**由此引发的一切直接或间接的经济损失，开发者免责。**
4. **数据隐私与安全**：本项目在本地运行，涉及敏感信息（如账号 Cookie、移动令牌身份密钥 `identity_secret` 及支付相关参数）均储存于使用者本地设备。使用者需自行妥善保管上述敏感数据。因个人保管不当、设备中毒、代理泄露或服务器被入侵导致的隐私泄露或财产损失，开发者不承担任何责任。
5. **严禁商业滥用与倒卖**：本项目遵循开源协议免费发布，**严禁任何人、工作室或利益团体在未获原作者明确书面授权的情况下，将本项目（包括源代码、衍生修改版本、二次编译封装的二进制程序等）用于商业兜售、代挂收费、知识付费打包或任何变相盈利行为**。对于任何侵权、倒卖或损害开源社区利益的行为，开发者保留依法追究其侵权与不正当竞争责任的权利。
6. **请求频率限制与 DDoS 风险**：因防范恶意滥用与平台风控等安全考量，本项目故意设置并限制了默认的请求频率。如果您擅自更改代码逻辑取消延时保护，或是使用大量代理池进行高并发、无限制的请求，导致被官方服务器认定为恶意爬虫甚至 DDoS 攻击，本项目及开发者概不负责，均由使用者自行承担全部法律责任及封禁后果。

**【最终声明】本项目按“原样”提供，不带有任何明示或暗示的担保。开发者不对代码的准确性、可靠性或适用性做任何承诺。一切使用后果由操作者本人全权负责。**

---

## 交易中心与自动调价

交易中心按购买、挂单、成交分别记录，提供今日/近 7 天/近 30 天筛选和单件物品时间线。
成交必须有明确证据；挂单消失不会自动标为售出。Steam 只提供成交日期时，界面保留日期精度。

自动调价默认关闭，可在交易中心启用。默认正式在售满 24 小时后评估，只降价，净到账最低为原始买入成本的 70%；价差须同时达到 1% 和 ¥0.10。遵守当前出售策略的趋势、利润及自定义限制。当前自动调价支持人民币钱包的 CS2 饰品。
市场核实独立每 10 分钟执行；未调价每小时重评，重新上架成功后重新计时。撤单和上架分阶段持久保存，响应不明时先核实。

服务端可通过 `AETHERSWAP_DATABASE_URL` 使用 PostgreSQL。Compose 部署添加 `compose.postgres.yaml`，并在私有 `.env` 中设置独立的 `AETHERSWAP_DB_PASSWORD`（建议随机十六进制密码）。数据库不向主机发布端口。迁移前停止应用并用 SQLite backup API 制作离线备份，再运行 `scripts/migrate_trading_database.py <备份路径>`；目标必须为空，脚本逐列核对迁移结果。保留原库用于回滚。PostgreSQL 后续应单独使用 `pg_dump` 备份，旧 JSON 导出仅用于兼容旧记录，不包含完整新流水。

完整规则见 [交易生命周期设计](docs/trading-lifecycle.md)。
