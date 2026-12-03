# 更新日志（CHANGELOG）

> 倒序记录。提交条目自 `git log` 归类；「未发布」记录已落在工作区但尚未提交的工作。
> 约定：`feat` 新功能 / `fix` 修复 / `perf` 性能 / `refactor` 重构 / `chore` 工程事务 / `docs` 文档。

## 未发布

### 2026-11-08（第三轮循环打磨 · 功能与后端加固批）

- feat: G1 供应商证照结构化台账 + 到期红条——新增 `GET /api/v1/insights/expiring-certificates`；`GET/PUT /catalog/suppliers/{id}` 的 `certificates` 升级为受校验的 JSON 数组，历史自由文本读时兼容为 `[]`（零迁移）
- feat: G2 历史进价行情——新增 `GET /api/v1/reports/purchase-price-trend` 与 `pkg-insight/price-trend/price-trend` 新页（注册页 33 → 34）；纯 CSS 柱图、SQL 聚合下推、纯读不接入 COGS/毛利/日结
- feat: G3 生鲜称重计价码 POS 扫码加购——`GET /catalog/skus` 新增可选 `barcode` 参数 + `utils/weight-barcode.js`；只提交 SKU + 重量/数量，金额一律服务端重算、忽略码内金额位（零新增端点）
- feat: G4 摊位分区与按区盘点——`GET/PUT /api/v1/auth/me/preferences` 追加可选 `zones` / `zone_assignments`（零表零迁移）；库存分区筛选、按区盘点、摊位设置分区管理卡
- feat: N7 新增 `POST /api/v1/purchase/{list_id}/transition`、`POST /api/v1/ops/preorders/expire-overdue`；采购状态机接线、`partial_arrival`/`cancelled`/`returned` 可达、预订单 `expired` 人工可达
- fix(权限): N2 `/reports/stock-flow` 与 `/product-ranking` 补 `view_profit`；顾客端 `pos_router` 角色门禁；幂等作用域并入 `merchant_id`；顾客查单第二因子 `source_stall_code`
- fix(权限): N7 B-02 admin/operations 写端点补 `DEAD_LETTER_MANAGE` / `MARKET_OPS_WRITE` 端点级门禁（auditor → 403）
- fix(后端): N7 顾客自助单 `pending` 死角回滚、发票 `draft→sent→overdue` 生命周期闭合、召回→销毁双扣流水修正、CST 口径与分页 cap、POS/结算 N+1 批量预取；N9 进价聚合 SQL 下推
- perf: 新迁移 `n2r3s4t5u6v7` 补 9 个复合索引 + `sale_orders.source_stall_code` 可空列（单 head、双库兼容、可回滚）
- refactor(ui): 设计系统追加 v5.8 附录——N3 内容层级与窄屏修复、N4 WCAG 对比度与深色状态色、R1 深色对比度 8 项修复、N9 四个新功能页面；确立纯 CSS 图表约束与演示样例保留原则
- test: 全量 pytest **1722 passed**（0 失败）；小程序 `node --test` **103 passed**；`ruff check` **0 错误**；门禁 **9 pass / 0 fail / 0 unavailable**（34 页真实渲染回归）
- docs: 校准文档宣称计数（34 注册页 / 259 端点 / 42 路由模块 / 35 模型模块 / 1722 pytest），api-spec 模块地图补 6 个缺失模块与第三轮新增端点，user-manual 补 G1–G4 摊主视角用法，db-schema 追加迁移索引附录（本轮报告 `qa/workflow-20261107/rounds/R4.md`）

### 2026-10-02（性能与体验批）

- perf: 列表分页统一收口 `core/pagination`（page<1 归 1 / limit clamp [1,100] / RA-12 limit≤0 空列表）
- perf: advice 建议生成异步化，接口不再被模型推理阻塞
- perf: 经营报表改 SQL 聚合，去掉内存全量计算
- perf: 新增 cogs 服务统一销货成本口径
- perf: 统一错误信封落地（`core/error_codes.py` 五位数分段 + 全局异常处理器）
- perf: 后台 worker 增加守卫，避免重复拉起与失控重试
- fix: 时区窗口修复——日结/报表的「今天」边界统一走 `core/timezone` 本地时区口径
- refactor(miniprogram): 包体积治理、字号与热区（点击区域）适老化放大
- feat(miniprogram): POS 页新增商品搜索

### 2026-10-01（语音直记与安全并发批）

- feat: 语音解析新增 LLM 兜底链路——规则解析置信度不足时调用 LLM 补解析（`services/llm_parser.py`，设计见 `docs/llm-fallback-parsing.md`）
- feat: 赊账/回款语音直记——「老王赊了20块」「给老王还了50块」直写欠款本 `CustomerReceivable`，不再误兜底成采购；不碰库存/批次/费用，幂等键与 POS 赊账同前缀
- fix(安全): 富文本/备注字段净化（存储型 XSS）；语音金额与草稿条目上限，防天价金额误记
- fix(并发): 日结 TOCTOU——冲正/作废与日结加锁互斥，`settlement_guard` 统一日结锁定判定

### 2026-10-01（文档批）

- docs: `docs/api-spec.md` 重写为模块地图版（不再手抄端点，端点契约以运行时 /docs 为准）
- docs: `docs/user-manual.md` 按 5 Tab + 工具页重写，补进销存/赊账回款/费用语音话术
- docs: 根目录 `overview.md` 归档为 `docs/overview-2026-07-worklog.md`，新建项目总览
- docs: 新建本 `CHANGELOG.md`；README 数字按实测校正（测试数 1198 → 1212）

## 已发布（按提交归类）

### 2026-09-23

- fix: 多 Agent QA 复查闭环——存储型 XSS、日结锁口径、改价权限、金额上下限、登录加固

### 2026-09-19

- feat: 第八轮安全 + 设计 v5.0——XSS 净化、语音草稿上限、全模型表注释、挑战杯申报文档

### 2026-09-08

- fix: 第七轮审计修复——PIN 哈希、日结锁定口径、语音金额重算、日结快照、IA 收敛 notices（含分支合入）

### 2026-08-29

- chore: 根 `.gitignore` 追加 `.mimosa/` 忽略（工具运行时缓存）
- docs: 协作规范——远程只推 develop 分支（CONTRIBUTING.md + CLAUDE.md）

### 2026-08-17

- fix: 第六轮产品第一性审计全量修复——实测 P0、语音金额、迁移对齐、IA 收敛、SaaS 可信、仓库卫生

### 2026-08-15

- fix: 第四轮验证轮修复——锁序、utc_now 收口、POS 幂等键、发票跨入口、seed 提权链

### 2026-08-14

- fix: 第三轮审计 P1/P2 全量修复（时区/xfail 转正/安全加固/发票幂等/迁移收尾/测试盲区/前端/ONNX）
- fix: 第三轮对抗审计 P0 批量修复（并发/资金/权限/迁移）

### 2026-08-09

- fix: 全项目安全 + 正确性 + 系统性修复（第一性原理对抗性审计驱动）

### 2026-07-27 ~ 2026-07-28

- refactor(ui): 小程序设计系统升级 v4.2「市井账本风」+ 去 AI 化（文案/emoji/入场动画清理）
- refactor(ui): 经营台今日待办飘卡改为容器 + 条目式
- fix: 参赛 P0/P1 安全/算法批量修复 + 小程序页面整改 + 文档对齐

### 2026-07-19 ~ 2026-07-21

- feat: 用户调研问卷 + 商户案例故事包（3 个典型商户）
- refactor: 统一库存状态判定口径、供应商统计与方言对齐
- refactor: 小程序页面功能合理性整改——清理重复入口、修复不合理按键
- feat: 通知/员工/供应商/租户页接入吉祥物组件，加载态视觉统一

### 2026-07-17 ~ 2026-07-18

- chore/ci: 质量门禁完善、`.github` 与 pre-commit 上移仓库根、pytest 版本对齐、PR 触发对齐 develop
- fix: 修复 ruff/mypy 全部门禁错误（89 ruff + 6 mypy → 0）
- feat: 新增员工管理等 3 个小程序页面，完善全栈业务功能

### 2026-07-12 ~ 2026-07-14

- feat: 完成千摊智脑全项目初始搭建（前后端 + 小程序 + SaaS 体系）
- feat: 员工权限系统、日结锁定、AI 执行、采购验收
- feat: 反馈系统 + 小程序页面全面升级 + 工具模块
- chore: 清理根目录无用文件（15 个规划文档/HTML 预览与 3 个缓存目录）
- fix: P0 质量修复与 P1 新测试（first commit 起的连续加固）

---

> 更早细节见 `git log --date=short`；各审计轮次的完整报告在 `docs/`（full-project-audit-*、first-principles-audit-* 等）。
