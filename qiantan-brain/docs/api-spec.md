# API 规范（模块地图版）

> 本文档描述后端 API 的**结构性契约**：模块划分、统一错误信封、分页约定与鉴权口径。
> 它**不再逐个手抄端点**——端点级契约（路径参数、请求体、响应 schema）以**运行时 OpenAPI 文档为准**：后端启动后访问 `http://localhost:8000/docs`（Swagger UI）或 `http://localhost:8000/redoc`。
>
> 数字口径：2026-10-01 从代码提取（`grep -c "@router\." app/routers/*.py` 等）。代码演进后以 /docs 实测为准。

---

## 1. 定位

千摊智脑后端是一套 FastAPI 单体服务，同时服务三类调用方：

- **微信小程序**（摊主/员工）：调用 `/api/v1/*` 业务路由，Bearer JWT 鉴权（微信 code2session 换发）；
- **Web 管理后台**（平台管理员）：调用 `/api/admin/*` 路由，HttpOnly Cookie 会话；
- **边缘设备 / 租户门户**：前者走 `/api/v1/edge/*` 设备密钥鉴权，后者走 `/api/v1/tenant/*` 自助门户。

当前共 **36 个路由模块、约 248 个端点**：业务路由 24 模块 192 端点（含 behavior 的 feedback 子路由）、admin 路由 11 模块 50 端点、租户门户 1 模块 4 端点，另有 main.py 注册的 2 个应用级健康检查端点。

---

## 2. 模块 API 地图

### 2.1 业务路由（`/api/v1`，24 模块 192 端点）

| 模块 | 前缀 | 职责 | 端点数 |
|------|------|------|-------|
| accounts | `/api/v1/accounts` | 客户往来账（赊账欠款本/回款） | 6 |
| advice | `/api/v1` | AI 每日建议 + 沙盘 what-if/场景模拟 | 3 |
| ai_actions | `/api/v1/ai-actions` | AI 建议的执行记录与统计 | 4 |
| anomalies | `/api/v1/anomalies` | 销量异常检测 | 2 |
| auth | `/api/v1/auth` | 商户登录（微信 code2session）、token 与 PIN | 7 |
| behavior | `/api/v1/behavior` | 摊主行为画像与反馈（另有 feedback 子路由挂 `/api/v1/feedback`） | 2 (+1) |
| catalog | `/api/v1/catalog` | SKU/别名/规格/单位换算/供应商比价 | 28 |
| device | `/api/v1/devices` | 树莓派设备注册/心跳/价签同步 | 7 |
| edge | `/api/v1/edge` | 边缘端数据摄入与设备鉴权（Device ID + API Key） | 7 |
| environment | `/api/v1/env` | 天气与环境系数 | 5 |
| expense | `/api/v1/expenses` | 费用记账（摊位费/水电等） | 7 |
| food_safety | `/api/v1/food-safety` | 批次追溯/证书/问题上报 | 13 |
| insights | `/api/v1/insights` | 智能分析（动态定价/报童最优进货量） | 2 |
| inventory | `/api/v1/inventory` | 库存查询/批次/盘点 | 14 |
| market_admin | `/api/v1/market-admin` | 市场管理端（商户入场/巡检/投诉/通知） | 9 |
| operations | `/api/v1/ops` | 损耗/临期促销/客户赊账/数据导出 | 16 |
| pos | `/api/v1/pos` | 收银下单/多支付方式/退款/日结 | 12 |
| purchase | `/api/v1/purchase` | 采购清单/下单/验收/退货/供应商付款 | 11 |
| reconciliation | `/api/v1/reconciliation` | 微信/支付宝渠道账单对账 | 9 |
| reports | `/api/v1/reports` | 日报/周报/月报（支持历史回看） | 5 |
| staff | `/api/v1/staff` | 员工/6 角色/14 项权限 | 7 |
| twin | `/api/v1/twin` | 数字孪生（库存镜像/趋势/风险雷达） | 4 |
| vision | `/api/v1/vision` | 拍照识货（YOLO 识别→入库/出库） | 3 |
| voice | `/api/v1/voice` | 语音/文字记账：上传、解析、确认、纠错、作废 | 8 |

### 2.2 平台管理路由（`/api/admin`，11 模块 50 端点）

| 模块 | 前缀 | 职责 | 端点数 |
|------|------|------|-------|
| admins | `/api/admin/admins` | 平台管理员 CRUD + 角色分配 | 3 |
| auth | `/api/admin` | 管理后台登录/登出/权限矩阵 | 4 |
| dashboard | `/api/admin` | 平台数据看板统计 | 3 |
| audit | `/api/admin` | 管理员操作审计日志 | 1 |
| export | `/api/admin/export` | 平台数据 CSV 导出 | 1 |
| invoices | `/api/admin/invoices` | 发票（生成/标记已付/自动生成） | 6 |
| operations | `/api/admin/operations` | 运维监控（健康检查/死信队列/设备） | 10 |
| plans | `/api/admin/plans` | 套餐 CRUD + 配额 + 功能开关 | 4 |
| subscriptions | `/api/admin/subscriptions` | 订阅（创建/升级/取消/激活） | 6 |
| tenants | `/api/admin/tenants` | 租户管理 + 接入向导 | 7 |
| usage | `/api/admin/usage` | 按租户用量监控 + 人工记账 | 5 |

### 2.3 租户门户（`/api/v1/tenant`，1 模块 4 端点）

| 模块 | 前缀 | 职责 | 端点数 |
|------|------|------|-------|
| tenant/portal | `/api/v1/tenant` | 租户自助：订阅/用量/发票/密钥 | 4 |

### 2.4 应用级端点（main.py 直挂）

| 端点 | 职责 |
|------|------|
| `GET /api/v1/health` | 存活探针 |
| `GET /api/v1/health/detailed` | 依赖明细健康检查 |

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

兼容性铁律：错误响应**只能加字段不能改形状**——小程序端 catch 读 `err.body.detail || err.body.message`，`detail` 必须原样保留。精确段内码通过 `BizHTTPException(biz_code=...)` 携带（如 40901 日结锁定）。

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

---

## 6. 端点级契约声明

> **以运行时 `/docs`（OpenAPI 3）为唯一权威**：路径参数、请求/响应 schema、枚举值、必填项均以运行时生成的内容为准。本文的模块地图与计数是代码快照，用于导航与容量评估；两者冲突时以 `/docs` 为准，并欢迎提 issue 修正本文数字。
