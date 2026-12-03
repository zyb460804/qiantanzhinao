# API 规范（模块地图版）

> 本文档描述后端 API 的**结构性契约**：模块划分、统一错误信封、分页约定与鉴权口径。
> 它**不再逐个手抄端点**——端点级契约（路径参数、请求体、响应 schema）以**运行时 OpenAPI 文档为准**：后端启动后访问 `http://localhost:8000/docs`（Swagger UI）或 `http://localhost:8000/redoc`。
>
> 数字口径：2026-11-08 第三轮 R4 实测（`app.openapi()['paths']`、`find backend/app/routers`、全量 pytest），详见 `qa/workflow-20261107/rounds/R4.md`。代码继续演进后一律以运行时 `/docs` 为准。

---

## 1. 定位

千摊智脑后端是一套 FastAPI 单体服务，同时服务三类调用方：

- **微信小程序**（摊主/员工）：调用 `/api/v1/*` 业务路由，Bearer JWT 鉴权（微信 code2session 换发）；
- **Web 管理后台**（平台管理员）：调用 `/api/admin/*` 路由，HttpOnly Cookie 会话；
- **边缘设备 / 租户门户**：前者走 `/api/v1/edge/*` 设备密钥鉴权，后者走 `/api/v1/tenant/*` 自助门户。

当前 `app.openapi()['paths']` 实测共 **259 个 API 端点/路径**；`backend/app/routers/` 下 **45 个 `.py`（含 3 个 `__init__`）= 42 个路由模块**（其中业务侧 30 个、`admin/` 子目录 11 个、`tenant/` 子目录 1 个）。按大类：

| 大类 | 实测 path 数 |
|------|-------------|
| `/api/v1/*`（业务 + 租户门户 4 + 应用级 health 2） | 210 |
| `/api/admin/*` | 49 |
| **合计** | **259** |

> 前缀级明细（57 个前缀分组）见 `rounds/R4.md` 实测口径表；端点级路径/方法/schema 以运行时 `/docs` 为准。

---

## 2. 模块 API 地图

> 下表只作**模块导航**与「第三轮变更」标注。旧版逐模块手抄的端点数已随代码演进失效，按本项目口径不再写死，端点计数以上表汇总与运行时 `/docs` 为准。
> 本次同步补齐 B-11 点名缺失的 6 个根级模块：`customer_order`、`loyalty`、`push`、`shares`、`telemetry`、`password_login`。

### 2.1 业务路由（`/api/v1`，30 模块）

| 模块 | 前缀 | 职责 | 第三轮变更 |
|------|------|------|-----------|
| accounts | `/api/v1/accounts` | 客户往来账（赊账欠款本/回款） | — |
| advice | `/api/v1` | AI 每日建议 + 沙盘 what-if/场景模拟 | — |
| ai_actions | `/api/v1/ai-actions` | AI 建议的执行记录与统计 | — |
| anomalies | `/api/v1/anomalies` | 销量异常检测 | — |
| auth | `/api/v1/auth` | 商户登录（微信 code2session）、token 与 PIN、商户偏好 | `GET/PUT /auth/me/preferences` 追加可选 `zones` / `zone_assignments`（R2 G4，零迁移、旧数据兼容） |
| behavior | `/api/v1/behavior` | 摊主行为画像与反馈（feedback 子路由挂 `/api/v1/feedback`） | — |
| catalog | `/api/v1/catalog` | SKU/别名/规格/单位换算/供应商比价 + 供应商证照 | `GET /catalog/skus` 新增可选 `barcode` 精确匹配参数（G3，零新增端点）；`GET/PUT /catalog/suppliers/{id}` 的 `certificates` 由自由文本升级为结构化 JSON 数组（G1） |
| customer_order | `/api/v1/customer` | 顾客自助下单/查单/签发码 | N2 A3-02 查单第二因子 `source_stall_code`；A3-03 `pos_router` 端点角色门禁（补入模块地图） |
| device | `/api/v1/devices` | 树莓派设备注册/心跳/价签同步 | — |
| edge | `/api/v1/edge` | 边缘端数据摄入与设备鉴权（Device ID + API Key） | — |
| environment | `/api/v1/env` | 天气与环境系数 | — |
| expense | `/api/v1/expenses` | 费用记账（摊位费/水电等） | — |
| food_safety | `/api/v1/food-safety` | 批次追溯/证书/问题上报 | — |
| insights | `/api/v1/insights` | 智能分析（动态定价/报童最优进货量）+ 证照到期 | **新增** `GET /insights/expiring-certificates`（G1） |
| inventory | `/api/v1/inventory` | 库存查询/批次/盘点 | 前端按分区筛选为纯本地过滤，不新增后端端点 |
| loyalty | `/api/v1/loyalty` | 会员/积分 | —（B-11 补入模块地图） |
| market_admin | `/api/v1/market-admin` | 市场管理端（商户入场/巡检/投诉/通知） | — |
| operations | `/api/v1/ops` | 损耗/临期促销/客户赊账/数据导出/预订单 | **新增** `POST /ops/preorders/expire-overdue`（N7 B-09） |
| password_login | `/api/v1/auth` | 密码登录（与 auth 共前缀） | —（B-11 补入模块地图） |
| pos | `/api/v1/pos` | 收银下单/多支付方式/退款/日结 | 计价码扫码只提交 SKU + 重量/数量，金额服务端重算（G3） |
| purchase | `/api/v1/purchase` | 采购清单/下单/验收/退货/供应商付款 | **新增** `POST /purchase/{list_id}/transition`（N7 B-05） |
| push | `/api/v1/push` | 推送 | —（B-11 补入模块地图） |
| reconciliation | `/api/v1/reconciliation` | 微信/支付宝渠道账单对账 | N7 B-10：`GET /reconciliation/tasks` 的 `limit` 收紧为 `[1,100]` |
| reports | `/api/v1/reports` | 日报/周报/月报（历史回看）+ 进价行情 | **新增** `GET /reports/purchase-price-trend`（G2）；N2 A3-01：`GET /reports/stock-flow` 与 `/product-ranking` 补 `view_profit` 门禁 |
| shares | `/api/v1/shares` | 分享 | —（B-11 补入模块地图） |
| staff | `/api/v1/staff` | 员工/6 角色/14 项权限 | — |
| telemetry | `/api/v1/telemetry` | 遥测 | —（B-11 补入模块地图） |
| twin | `/api/v1/twin` | 数字孪生（库存镜像/趋势/风险雷达） | — |
| vision | `/api/v1/vision` | 拍照识货（YOLO 识别→入库/出库） | — |
| voice | `/api/v1/voice` | 语音/文字记账：上传、解析、确认、纠错、作废 | — |

### 2.2 平台管理路由（`/api/admin`，11 模块）

| 模块 | 前缀 | 职责 | 第三轮变更 |
|------|------|------|-----------|
| admins | `/api/admin/admins` | 平台管理员 CRUD + 角色分配 | — |
| auth | `/api/admin` | 管理后台登录/登出/权限矩阵 | — |
| dashboard | `/api/admin` | 平台数据看板统计 | — |
| audit | `/api/admin` | 管理员操作审计日志 | — |
| export | `/api/admin/export` | 平台数据 CSV 导出 | — |
| invoices | `/api/admin/invoices` | 发票（生成/标记已付/自动生成） | N7 B-03/B-04：两个出票入口统一初始状态 `draft`，worker 推进 `draft→sent→overdue`；`mark-paid` 自动恢复订阅 active 并推进周期 |
| operations | `/api/admin` | 运维监控（健康检查/死信队列/设备/市场运营） | N7 B-02：死信 retry/resolve 挂 `DEAD_LETTER_MANAGE`、投诉 resolve 挂 `MARKET_OPS_WRITE`；B-10：`/api/admin/stalls` 改 CST 业务日 |
| plans | `/api/admin/plans` | 套餐 CRUD + 配额 + 功能开关 | — |
| subscriptions | `/api/admin/subscriptions` | 订阅（创建/升级/取消/激活） | — |
| tenants | `/api/admin/tenants` | 租户管理 + 接入向导 | — |
| usage | `/api/admin/usage` | 按租户用量监控 + 人工记账 | — |

### 2.3 租户门户（`/api/v1/tenant`，1 模块）

| 模块 | 前缀 | 职责 | 第三轮变更 |
|------|------|------|-----------|
| tenant/portal | `/api/v1/tenant` | 租户自助：订阅/用量/发票/密钥 | — |

### 2.4 应用级端点（main.py 直挂）

| 端点 | 职责 |
|------|------|
| `GET /api/v1/health` | 存活探针 |
| `GET /api/v1/health/detailed` | 依赖明细健康检查 |

### 2.5 第三轮新增端点与契约变更（2026-11-08 实测，均已在 `app.openapi()` 注册）

| # | 方法 + 路径 | 归属模块 | 权限 | 说明 | 来源 |
|---|-------------|---------|------|------|------|
| 1 | `POST /api/v1/purchase/{list_id}/transition` | purchase | `purchase_confirm` | body `{"target": "partial_arrival"\|"returned"\|"cancelled", "reason"?: str}`，受 `VALID_TRANSITIONS` 约束、写审计日志，让三状态可达 | N7 B-05 |
| 2 | `POST /api/v1/ops/preorders/expire-overdue?before=YYYY-MM-DD` | operations | `credit_sale` | 把 `pending` 且 `pickup_date < cutoff` 的预订单批量置 `expired`（显式人工触发，默认 CST 今日；非 worker 自动过期） | N7 B-09 |
| 3 | `GET /api/v1/insights/expiring-certificates?days=30` | insights | `view_profit` + `merchant_id` 行级过滤 | 供应商证照到期预警；`days_left` 按 CST 业务日，`level ∈ {expired, danger, warn}`，`data:{total, items}` | N9 G1 |
| 4 | `GET /api/v1/reports/purchase-price-trend` | reports | `view_profit` + `merchant_id` 行级过滤 | 历史进价行情；`SKU × 供应商 × CST 业务日` 聚合，返回 `data:{items, total, page, limit}`，纯读、不接入 COGS/日结 | N9 G2 |
| 5 | `GET/PUT /api/v1/auth/me/preferences` | auth | `require_role("owner","manager")` | 追加两个**可选**字段 `zones`（分区字典）/ `zone_assignments`（SKU→分区指派）；旧数据缺省 `[]`/`{}`，零迁移、零新增端点 | R2 G4 |
| 6 | `GET /api/v1/catalog/skus?barcode=` | catalog | 既有门禁 | 既有端点新增**可选查询参数** `barcode` 精确匹配（零新增端点，返回形状不变），供生鲜称重计价码扫码加购 | N9 G3 |
| 7 | `GET/PUT /api/v1/catalog/suppliers/{id}` | catalog | 既有门禁 | `certificates` 由自由文本升级为 JSON 数组 `[{type,no,issued_at,expires_at,note}]`，`type` 为 6 类枚举；历史自由文本读时兼容为 `[]` | N9 G1 |

> 路径口径说明：第 1、2 项以 `n7-backend.md` §5 实测路径为准（下发任务中出现的 `.../pos/orders/expire-overdue` 并非实际注册路径，已按报告纠正）。
> 新增 2 个纯读端点按 BUG-016 既有口径**不挂** `QuotaCheck("api_calls")`，避免免费套餐被纯浏览耗尽配额；SaaS 门禁链由 `get_current_merchant` 统一承担。

---

## 3. 错误信封契约

统一信封由 `backend/app/core/error_codes.py` 定义，main.py 全局异常处理器生成：

- **成功**：`{"code": 0, "message": "...", "data": ...}`（`code=0` 为成功保留值）
- **错误**：`{"code": <五位数业务码>, "message": <detail 字符串>, "detail": <detail 原样>}`

分段规则（五位数 = HTTP 状态码 × 100，后两位预留段内细分）：

| 业务码 | 语义 | HTTP |
|--------|------|------|
| 40000 | 参数类 | 400 |
| 40100 | 未认证/凭证失效 | 401 |
| 40300 | 越权 | 403 |
| 40400 | 资源不存在 | 404 |
| 40900 | 状态冲突（如日结锁定后冲正） | 409 |
| 42200 | 校验失败 | 422 |
| 42900 | 配额/频控 | 429 |
| 50000 | 服务端错误 | 500 及其余 5xx |

兼容性铁律：错误响应**只能加字段不能改形状**——小程序端 catch 读 `err.body.detail || err.body.message`，`detail` 必须原样保留。精确段内码通过 `BizHTTPException(biz_code=...)` 携带（如 40901 日结锁定）。幂等中间件 4 类错误响应已统一走 `error_envelope`（N2 A2-04）。

---

## 4. 分页约定

列表端点统一 `page` / `limit` 参数，收口在 `app/core/pagination.py`：

- `page` 从 1 起，`page < 1` 归 1；
- `limit` 合法区间 **[1, 100]**，超上限 clamp 到 100（防大 limit 拉全表），回显 clamp 后的值；
- **RA-12**：`limit ≤ 0` 返回空列表 `{"code": 0, "data": [], "meta": {"page": page, "limit": 0}}`，而非报错或回退默认值（防 SQLite `LIMIT -N` 泄全量）；
- 响应 `meta` 回显 `{"page": ..., "limit": ...}`。

---

## 5. 认证与权限

小程序侧 Bearer JWT（微信 code2session 换发，`app/core/security.py`），admin 侧 HttpOnly Cookie（邮箱 + bcrypt）；业务请求经门禁链 `JWT 认证 → 租户状态 → 订阅有效性 → 套餐功能开关 → 配额检查`（`app/core/tenant_context.py`），敏感操作受员工 14 项细粒度权限矩阵约束（`app/routers/staff.py` + `app/models/staff.py`）。

### 5.1 第三轮权限与安全收紧（2026-11）

| 变更 | 内容 | 来源 |
|------|------|------|
| 经营数据端点补权限 | `GET /reports/stock-flow` 与 `/product-ranking` 补 `require_permission("view_profit")`，cashier → 403、owner → 200 | N2 A3-01 |
| 顾客端 `pos_router` 角色门禁 | `/customer-stall-code/reset` 挂 `require_role("owner","manager")`，其余挂 `require_permission("credit_sale")`；`public_router` 3 个端点按要求未加 JWT | N2 A3-03 |
| 幂等作用域并入 `merchant_id` | `idempotency_middleware._scope_identity()` 从**已验证 JWT claim** 解析商户 ID，`tenant_id = f"{principal}:{merchant_id}"`；不读请求头，伪造 `X-Merchant-Id` 被忽略 | N2 A2-03 |
| 顾客查单第二因子 | `sale_orders.source_stall_code`（可空）与路径 `stall_code` 需匹配，不匹配 404；NULL 历史单保持旧行为 | N2 A3-02 |
| admin/operations 写端点权限 | 新增权限点 `DEAD_LETTER_MANAGE` / `MARKET_OPS_WRITE`，仅 `super_admin` / `ops_admin` 持有；死信 retry/resolve 与投诉 resolve 挂端点级门禁，auditor → 403 | N7 B-02 |
| 新增纯读端点权限 | `expiring-certificates` / `purchase-price-trend` 均挂 `get_current_merchant` + `require_permission("view_profit")` + `merchant_id` 行级过滤 | N9 G1/G2 |

---

## 6. 端点级契约声明

> **以运行时 `/docs`（OpenAPI 3）为唯一权威**：路径参数、请求/响应 schema、枚举值、必填项均以运行时生成的内容为准。本文的模块地图与计数是 2026-11-08 的代码快照（`app.openapi()['paths']` = 259），用于导航与容量评估；两者冲突时以 `/docs` 为准，并欢迎提 issue 修正本文数字。
