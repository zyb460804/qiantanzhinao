# 千摊智脑 — 项目总览

> 最后更新：2026-10-01 | 详细内容见 [`qiantan-brain/README.md`](qiantan-brain/README.md)

**一句话定位**：面向菜市场摊位、社区夫妻店等小微商户的环境感知型 AI 经营智能体——说话就能记账管库存，AI 帮你决定明天进多少货。

---

## 当前能力一屏清单

| 端 | 能力 |
|----|------|
| 微信小程序（32 个注册页面） | 语音/文字记账（进销存+赊账回款+费用一句话直记）、库存与临期预警、AI 参谋+沙盘、POS 收银（微信/现金/赊账、挂单、退款、日结）、采购与验收、盘点、SKU/供应商管理、财务与对账、报表（日/周/月+AI 点评）、拍照识货、食品安全溯源、经营日历、智能分析（异常检测/动态定价/报童模型）、员工与权限、设备管理 |
| FastAPI 后端 | 30 个路由模块 / 292 个 API 路由：业务 `/api/v1` + 平台管理 `/api/admin` + 租户门户；统一错误信封、分页收口、SaaS 多租户门禁链（租户状态 + 订阅，生产启用；套餐功能门禁待接线）、配额计量、1628 个 pytest 测试 |
| Web 管理后台 | 数据看板、运维监控、租户/套餐/订阅/发票/用量管理、AI 运营、审计日志、管理员与 RBAC |
| 边缘端 | 树莓派 5 + 摄像头（YOLO 识货）+ HX711 称重，设备密钥鉴权接入 |

---

## 快速启动（三步）

1. **起后端**：`cd qiantan-brain/backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload`，API 文档 `http://localhost:8000/docs`；
2. **种数据**：`python -m scripts.seed_saas` 创建套餐/演示租户/平台管理员；
3. **开前端**：微信开发者工具打开 `qiantan-brain/miniprogram/`；管理后台 `cd qiantan-brain/backend/admin-web && npm install && npx vite`（`http://localhost:5174`）。

完整步骤（含测试与质量门禁）见 [qiantan-brain/README.md](qiantan-brain/README.md) 的「快速开始」。

---

## 文档索引（`qiantan-brain/docs/`）

| 文档 | 内容 |
|------|------|
| [api-spec.md](qiantan-brain/docs/api-spec.md) | API 模块地图 + 错误信封/分页/鉴权约定（端点契约以运行时 /docs 为准） |
| [user-manual.md](qiantan-brain/docs/user-manual.md) | 摊主/运营操作手册（5 Tab + 工具页 + 语音话术） |
| [architecture.md](qiantan-brain/docs/architecture.md) | 系统架构总览 |
| [db-schema.md](qiantan-brain/docs/db-schema.md) | 数据库设计 |
| [deployment-guide.md](qiantan-brain/docs/deployment-guide.md) | 部署指南 |
| [test-report.md](qiantan-brain/docs/test-report.md) | 系统测试报告 |
| [llm-fallback-parsing.md](qiantan-brain/docs/llm-fallback-parsing.md) | 语音 LLM 兜底解析设计 |
| [privacy-design.md](qiantan-brain/docs/privacy-design.md) | 隐私设计 |
| [asr-integration.md](qiantan-brain/docs/asr-integration.md) | 讯飞 ASR 集成 |
| [model-training.md](qiantan-brain/docs/model-training.md) | 模型训练（YOLO/Prophet） |
| [overview-2026-07-worklog.md](qiantan-brain/docs/overview-2026-07-worklog.md) | 历史工作日志归档（2026-07） |
| [README.md](qiantan-brain/docs/README.md) | docs 目录完整索引（含审计报告、申报材料等） |

> 仓库 `qiantan-brain/` 的版本历史见 [CHANGELOG.md](qiantan-brain/CHANGELOG.md)。
