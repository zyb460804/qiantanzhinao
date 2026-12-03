# 千摊智脑 QianTan Brain

面向小微商户的环境感知型 AI 经营智能体与数字孪生决策系统。

[详细文档 →](./qiantan-brain/README.md)

## 快速链接

| 服务 | 地址 |
|------|------|
| 后端 API | `http://127.0.0.1:8000` |
| API 文档 | `http://127.0.0.1:8000/docs` |
| Web 管理后台 | `http://localhost:5174` |
| 管理后台登录 | 由 `seed_saas.py` 创建（开发默认口令见脚本，生产须环境变量设置） |

## 技术栈

- **小程序**：微信小程序原生 · 35 个注册页面（主包 24 + `pkg-insight` 5 + `pkg-settings` 4 + `pkg-customer` 2，含 styleguide 组件总览页）
- **管理后台**：React 18 + Vite + Ant Design 5
- **后端**：FastAPI + Python 3.13 + SQLAlchemy 2.0 · 42 个路由模块，260 条路径、298 个 HTTP 操作（`app.openapi()['paths']` 实测；端点级契约以运行时 `/docs` 为准）
- **数据库**：PostgreSQL 16（生产）/ SQLite（本地开发）· Alembic 单 head `p4q5r6s7t8u9`
- **测试**：2026-11-20 在隔离 SQLite 环境运行的 331 项后端业务测试通过

> 页面数取自小程序注册配置，路径和操作数取自 2026-11-20 的运行时 OpenAPI。历史全量测试数据见 2026-11-08 的 `qa/workflow-20261107/rounds/R4.md`。

## 快速启动

```bash
# 后端
cd qiantan-brain/backend
pip install -r requirements.txt
python -m uvicorn app.main:app --reload

# 初始化 SaaS 数据
python -m scripts.seed_saas

# Web 后台
cd admin-web
npm install && npx vite

# 测试
python -m pytest tests/ -v
```

## 项目结构

```
qiantan-brain/
├── miniprogram/      # 微信小程序
├── backend/          # FastAPI + Web 管理后台
├── edge/             # 树莓派边缘端
├── ml/               # YOLO / Prophet 训练
└── docs/             # 文档
```
