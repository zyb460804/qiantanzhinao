# 千摊智脑 改进 Backlog（2026-10-01 全维度审计）

> 审计方式：5 个并发审计 Agent（安全 / 后端架构 / 测试 / 小程序 / 产品能力），
> 各自加载对应 skill 标准执行；本文件是结论汇总与本批已修项的存档。
> 测试基线：本批改动后 **1198 通过 / 0 失败**（改动前 1177 通过 / 2 失败）。
> ⚠️ 数据口径：（2026-10-01 历史记录，非当前值；当前见 README.md）

## 一、本批已完成（2026-10-01）

### 安全修复（审计 P1×2 + P2×1）

| 编号 | 问题 | 修复 |
|------|------|------|
| P1-1 | LLM 兜底输出的 `party_name`/`time_hint` 只做长度校验不过净化，破坏全库「落库回显必净化」不变量（存储型 XSS 面） | `llm_parser._sanitize_word()`：两字段过 `_sanitize_display_name`；商品名靠反幻觉「必须在原文出现」天然安全（原文已净化） |
| P1-2 | 本地重算金额不复检上限（数量×单价可叠出 1e11，突破文档承诺的 100 万口径）；`VoiceCorrection.quantity` 无上限；`VoiceEditRequest` 数值字段全无界；confirm/edit 出口无复检 | 重算超限视为未提供；`quantity le=100000`；`VoiceEditRequest` 全字段 ge/le；confirm/edit 出口统一 `0<x≤1000000`、`qty≤100000` 复检 |
| P2-1 | upload 路径 ASR 文本无 500 字上限（QA-29 只盖住 parse-text） | 转写后同口径 422 |

### 测试修复

- `test_env_engine` 两个**时间炸弹**（传真实 `date.today()`，国庆窗口命中 national_holiday 系数必红）→ 固定 `date(2026, 3, 10)`。
- 建议（未做）：全库禁止测试裸用 `date.today()/datetime.now()` 做断言输入，可加 conftest autouse 固定时钟。

### 新功能：赊账/回款语音直记（credit 事件，产品审计 Top1 缺口）

- **话术**：「老王赊了20块」「给老王还了50块」「张姐还款200」→ credit 事件，
  confirm 直写 `CustomerReceivable`（charge/repay），不再兜底成误记进货卡。
- **边界**：有数量（「张记饭店月结拿了100斤」）或交易动词（「老王赊账买了20斤白菜」）
  的仍是货物事件挂 `is_credit`；混合句「卖了白菜10块，老王还了5块」正确拆两笔。
- **撤销**：复用 `sync_voice_receivables` 前缀聚合（`voice:{id}:charge/repay`）冲平，
  零新增模型字段；幂等与 sale+赊账同键空间。
- **链路**：规则引擎（`voice_parser` credit 分支 + R5b「的」入集 + 还款 party 模式）
  → LLM 兜底（prompt 规则 11 + 收敛分支）→ confirm/void/correct → 小程序
  （类型五选一 + 客户名输入 + 欠/还徽章 + 客户行）。
- **测试**：`tests/test_voice_credit.py` 21 例（解析/回归/confirm/void/幂等/纠错/LLM 收敛）。

### 文档同步

- `docs/llm-fallback-parsing.md` 信任边界表补净化/重算复检/credit 三行。
- 两份 README 测试数同步为实测值 1198（原 549/872 双双过期）；「记一笔」功能行补赊账直记。

## 二、待办清单（按优先级）

> **2026-10-01 第二批（并发修复）已完成**：①统一分页（P1，`core/pagination.py` +
> 6 路由收口，cap=100）；②advice 异步化（P1，Prophet `asyncio.to_thread` + 批量
> 聚合，100 品类 SQL ~580→12 条）；③统一错误信封（P1，`core/error_codes.py` +
> 全局 handler，加法保留 detail 兼容小程序）；④报表 SQL 化（P1，reports 五端点
> GROUP BY 下推 + `services/cogs.py` 共享成本口径，twin 已接入）；⑤日结 TOCTOU
> （P2-3，`services/settlement_guard.py` 锁 Merchant 行串行化，锁序
> Merchant→VoiceLog→InventoryRecord→批次）；⑥worker.py Windows 守卫（P2-6）；
> ⑦小程序：.mimosa 出包忽略、styleguide 移出注册、字号下限 22rpx、按钮热区
> 64rpx、POS 商品搜索+分片渲染。**顺带修了 `cst_days_ago_bounds_utc` 实现与
> docstring 不符的隐患**（返回 1 天窗口而非近 N 天窗口，旧调用只取 [0] 未暴露）。
> 验证：全量 1212 通过/0 失败。
>
> ⚠️ 事故记录：报表 Agent 中途 API 断连，删除了**从未提交**的
> `tests/test_metric_semantics.py`（无法恢复；算术证明其最后收集数为 0，
> 疑为空占位；同域覆盖在 test_qa_metric_semantics.py，仍全绿）。教训：
> 未提交文件无恢复手段，重要新测试应尽早提交。

### 仍待办

> **2026-10-02 第六批（第九轮审计+修复，backlog-2）**：6 并发审计 Agent
> （安全/口径/测试有效性/小程序/admin-web 首审/产品）+ 5 并发修复 Agent：
> ①**P0 提权修复**：switch-merchant 曾给 member 签 owner 全权 token 且可
> 二段冒充摊主微信身份接管全部摊位——JWT 增加 openid claim（login/refresh/
> switch 三处签发），_ensure_wechat_principal 要求 claim==商户行 openid，
> member 只能日常经营；②voice confirm/correct 按事件类型挂权限
> （credit→credit_sale 等，员工销账欠款面关闭）；③**口径 P0×2**：分账
> percent 物化（fixed 元 + 当日流水×比例，三处共享实现）、财务月报
> purchase 改 InventoryRecord 口径（语音进货不再漏计、净利不再虚高）；
> ④F4-F9（临期三口径统一 count_expiring_batches、trends 毛利用实际成本+
> 发现并修 _daily_product_rows 的 and/& 连带双计 bug、expense CST 日历、
> 分账月报可见性、twin 上界）；⑤admin-web：审计 reason 前后端打通
> （ tenants/invoices/export）、架构文档移出 public/、7 项 P2、
> getElementById hack 改 props（原 hack 本身是坏的）；⑥小程序：
> credit 纠错死路、advisor 授权时机改手势触发+成功才消费、ACCEPTED 防重弹、
> missing_fields 中文化等；⑦新功能 UI：财务页帮工分账区块（T3）、
> ops 逾期置顶+催款转发卡（T1 前端）；⑧测试卫生：ContextVar teardown、
> LLM guard reset 补齐、push token cache 清理、日期敏感固定、
> asyncio 误标记清理。验证：全量 **1391 通过/0 失败**。

### 下一波待办（产品审计 Top6 剩余 + 残留）

1. **T2 语音进货归因**：confirm 时自动核销当日 pending 采购条目 +
   record_adoption 自动回流（adoption_rate 北极星的地基；当前手动点赞失真）。
2. **T4 首页「明日三件事」大字卡**：advice top3 + 临期 + 逾期欠款
   （逾期数据已就绪）合成一卡，可分享图片二期。
3. **T1 后端部分**：credit confirm 查 CreditProfile 超额软提醒（黄字不硬拦）、
   逾期进推送第四判定、语音 credit 支持 due_date（「说好月底还」）。
4. **T5 换机无忧**：手机号绑定（注意 getPhoneNumber 需非个人主体，
   降级手动输号）。
5. **T6 语音设库存阈值**：商品级阈值迁移（inventory.py:62 单位写死待迁），
   推送判定质量的校准器。
6. 残留小项：batch export 的 reason 字段（admin/operations.py 一行）；
   insight 孤岛页（注册但无入口）补入口或下线；北极星指标建议重构为
   「周记账天数≥5 活跃占比」（adoption_rate 在 T2 前不可信）。

> **2026-10-02 第四/五批（最终批）已完成，本 backlog 全清**：
> ①**凌晨进货推送**按 PRD 落地（微信类目限制不支持定时推送，方案=首页日报
> 卡片 + 触发式一次性订阅消息）：后端 push 模型/服务/路由/worker cron
> （5-21 点逐时扫描）、三判定（库存<1天/明日降雨>50%/临期）、24h 去重+
> 日 ≤2 频控、未配凭证零外呼降级；小程序首页 daily-report 卡片、语音确认/
> 参谋首进的授权时机、profile 开关、参谋页 recommendation_id 锚点。
> ②**帮工日结分账**（记录型）：HelperShare 模型+/shares 路由（view_profit
> 权限，日结锁拦截）+日结详情只读附加 helper_shares_total；不动资金流、
> 不与 expenses labor 双计。
> ③**多摊位 MVP**：MerchantBinding/BindingInvite 模型，login 响应带
> merchants 列表，/auth/switch-merchant 归属校验后换签，invite→redeem
> 邀请码（10 分钟）；员工 token 全端点 403 防提权。
> ④audit_archiver 同秒碰撞→毫秒级时间戳；⑤皮肤 behavior 收敛 16 页
> （8 页因 setData 混排无法无损收敛，已记录）；⑥低频页拆分包：insight/
> report→pkg-insight、devices/stall-settings/doc→pkg-settings（主包 23→18
> 页）；⑦**业务错误码铺开**：BizHTTPException + 141 处铺码（40001 参数/
> 40002 金额/40003 数量/40301 越权/40901 日结/40902 库存/40903 状态冲突/
> 40904 幂等），AST codemod 保证 status/detail 零变化。
> 验证：全量 **1360 通过/0 失败**（1287+57 新测试+16 错误码抽样），
> node:test 19/19。遗留到新 backlog：模板 ID 替换（需微信后台申请）、
> 分包/推送 UI 的 DevTools 人工验收、P1-3 采纳快捷入口、语音设库存阈值。

> **2026-10-02 第三批已完成**：①pos.py COGS 接入 cogs.py + N+1×3（挂单计数/
> clearance 批量/device 价签批量化）；②LLM 兜底频控+熔断（每商户 10 次/分 +
> 连续 5 失败熔断 60s，进程内存）；③voice SKU 匹配批量预取（一句话 2 条目录
> 查询，原最多 5×8）；④config 死键×6 清理 + .env.example 全键对齐 +
> Settings extra=ignore；⑤**定价建议一键改价**（POST /insights/pricing-
> suggestions/apply，挂 change_price 权限，复用 device 价签服务，落
> PriceHistory+AuditLog，同价幂等）；⑥测试补口 +75 例（environment API/
> supplier_scoring/device_monitor/audit_archiver/catalog DELETE）；⑦小程序
> voice.js 拆 utils/voice-parse.js（node:test 19 例）+ report.js 三态收敛；
> ⑧文档批（api-spec 重写为模块地图、user-manual 按真实 Tab 重写含赊账话术、
> overview 归档、CHANGELOG 新建）；⑨修复 environment 0°C/0% 被 truthy 判成
> None + 顶层死键。验证：全量 1287 通过/0 失败 + node:test 19/19。
> 测试补口时发现并已修：env 信封外死键；仍观察：audit_archiver 同秒归档
> 文件名碰撞（低危）。

1. ~~统一分页依赖~~ ✅ 已完成（第二批）
2. ~~advice 查询风暴 + Prophet 阻塞~~ ✅ 已完成（第二批）
3. ~~报表 SQL 化~~ ✅ 已完成（第二批；pos.py 的 COGS 调用点待接入 cogs.py）
4. ~~统一错误信封~~ ✅ 已完成（第二批；127 处 raise 的精确业务码接入待按需铺开）

### P2 · 后端卫生

5. ~~公共 COGS 服务~~ 大部分完成（reports×3/twin 已接入 cogs.py；**pos.py 调用点待换**）
6. N+1：`pos.list_held_orders` 循环 count；`device.sync_price_display` 逐 SKU 两查；
   `voice._match_merchant_sku` 兜底全表拉 SKU × 逐事件调用。
7. ~~worker.py Windows 必崩~~ ✅ 已完成（第二批，平台守卫）
8. config.py 死键清理（db_backend/privacy_epsilon/default_city 等 6 个 0 引用）+
   `.env`/`.env.example` 19 键漂移对齐；backend 根目录 4 个残留 .db 删除。
9. 拆 pos.py（2110 行：订单/支付/退款/挂单/日结五块）；`_check_settlement_locked`
   三处双定义收敛。
10. ~~日结 TOCTOU~~ ✅ 已完成（第二批，settlement_guard 锁商户行）
11. LLM 兜底每商户频控 + 连续失败熔断（成本型 DoS 面）。

### P2 · 小程序

12. ~~packOptions.ignore 补 .mimosa~~ ✅ 已完成（第二批）；styleguide 已移出注册
    （磁盘保留）；低频页拆分包仍待办。
13. ~~pos 商品搜索~~ ✅ 已完成（第二批，搜索 + 前 100 分片 + onReachBottom 追加）；
    常卖置顶（需后端支持）仍待办。
14. ~~字号下限 20→22rpx~~ ✅ 已完成（第二批，散点清零，徽章保 20rpx）；
    ~~`.act-btn` 热区~~ ✅ 已完成（min-height 64rpx + flex 居中）。
15. 皮肤样板 24 页重复抽 behavior；voice.js 解析纯逻辑拆 `utils/voice-parse.js`（可测）。（2026-10-01 历史记录，非当前值；当前见 README.md）

### P2 · 测试补口

16. `environment.py` 路由层（/env/forecast|history|seasonal 零 API 测试）；
    4 个零测试服务：audit_archiver / channel_bill_download / device_monitor /
    supplier_scoring；catalog DELETE 端点族；food-safety trace/QR 链路。
17. conftest teardown 显式 reset tenant ContextVar；test_voice_p0_fixes 的 asyncio
    误标记清理（103 warnings 归零）。

### 产品功能（产品审计 Top8，按性价比）

18. **凌晨进货单推送**（价值高/成本中）：docs/prd-daily-report-push.md 已有 PRD
    未落地。先做固定时间微信订阅消息（16 点备货 + 凌晨 4 点出门前）。
19. **定价建议一键改价**（价值高/成本低）：insights 的 pricing-suggestions 与
    device 的 price-display/sync 两端点已存在，只差「改/不改」按钮胶水。
20. **欠款催还红条**：逾期账置顶 + 转发催款卡片。
21. **换机无忧码**：绑定手机号 + 备份二维码。
22. **明日三件事大字卡**：action_items 聚合成可分享图片（含本批 credit 后可加
    催款项）。
23. **语音设库存阈值**：「白菜少于10斤提醒我」，顺带完成阈值商品级配置迁移
    （inventory.py:62 目前按单位写死）。
24. **帮工日结分账**（价值中/成本高）：日结分账记录，先记账不做资金流。

### 文档

25. `docs/api-spec.md` 严重过期（声称 8 模块 25 端点，实际 24+ 路由约 250 端点）→
    改为模块级 API 地图 + 指向 /docs。
26. `docs/user-manual.md` 停留 MVP 时代 → 按 5 Tab + 工具页重写，突出语音话术示例。
27. 根 `overview.md` 是历史工作日志却顶着「总览」名 → 移入 docs/ 归档；
    建 CHANGELOG.md。

## 三、已核实无需整改（安全审计排除项）

SSRF（base_url 全服务端 env）/ API key 泄漏路径（仅 Authorization 头，异常不带原文）/
JSON 解析容错 / 横向越权全扫（26 路由逐一对 ID 取对象处核验）/ 依赖 CVE（全钉版）/
锁序（VoiceLog→InventoryRecord→批次，28 处 with_for_update）。
