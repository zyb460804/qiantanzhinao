# 协作规范（CONTRIBUTING）

> 千摊智脑 · 2026-08-17 起生效。本文件是仓库协作的唯一权威规范。

## 一、分支与推送策略（核心规则）

**远程唯一推送分支：`develop`。**

- 所有对远程的更新一律通过 `git push origin develop` 完成。
- **禁止**推送任何其他分支到远程（包括 `git push -u origin <新分支>`）。
- 本地可以自由开特性分支做隔离实验，但发布时必须先合回 `develop`：

  ```bash
  git switch develop
  git merge <你的本地分支>
  git push origin develop
  ```

- 若在非 develop 分支上产生了提交：合回 develop 再推 develop，不要推送该分支本身。
- PR（如有需要）从 develop 向 main 发起，不从特性分支发起。

## 二、提交规范

- 格式：`<type>: <描述>`，类型取 `feat / fix / refactor / docs / test / chore / perf / ci`。
- 描述用中文，概括「哪一轮/哪个主题 + 关键改动」，例：`fix: 第六轮产品第一性审计全量修复（实测P0/语音金额/迁移对齐）`。
- 多主题大批量改动在正文分节列要点与验证结果（测试数字、门禁结果）。

## 三、质量门禁（提交前必须全绿）

| 范围 | 命令 | 要求 |
|---|---|---|
| 后端全量 | `cd backend && ./scripts/check.sh`（= ruff + mypy + pytest） | pytest 全绿，ruff `app/ tests/ migrations/` 零错误 |
| 单项快跑 | `.venv\Scripts\python -m pytest tests/ -q` | 无 failed |
| 管理后台 | `cd backend/admin-web && npm run build` | 构建成功、eslint 0 错误 |
| 小程序 | 对改动的 js 逐个 `node --check`；`app.json` JSON 校验 | 语法全过 |

- pre-commit 已配置（`cd backend && pre-commit install`），提交时自动执行 ruff / ruff-format / WXSS 兼容扫描 / 敏感文件检查。
- 钩子改写了文件时，重新 `git add` 后再次提交即可。

## 四、其他约定

- **不要把无关目录带进提交**：仓库根下的非本项目目录（如 `dsh-routing-suite/`）已在 `.git/info/exclude` 本地排除；提交前检查 `git status`，发现陌生目录先核实。
- 生成物不入库：`datasets/`（合成占位数据）、`reference/`（过时参考实现）、`edge/edge_data.db`、`edge/edge_config.json` 均已在 `.gitignore`。
- Windows 环境 venv 位于 `backend/.venv`（Python 3.13）。
- 文档数字（页面数/路由数/测试数等）改动后须同步 `README.md` 与 `docs/`，以实测值为准。

## 五、UI 架构边界（v6.0）

> 适用范围：`qiantan-brain/miniprogram/`。v6.0 起，TDesign 只做**行为层**（弹层 / 表单 / 手势 / 反馈 / 长列表），
> 「鲜 · 晨光菜市」继续做**视觉层**（版式 / 色彩 / 签名元素），两者只通过 `app.wxss` 的 `--td-*`
> 桥接层连接，互不侵入。以下 4 条为铁律，代码评审与门禁 `qiantan-brain/scripts/ui-gates.py` 共同校验。

**① TDesign 不得决定版式**

禁止用 `t-layout` / `t-grid`（及同类版式组件）重写页面骨架。小票撕边、红印章、
宋体金额、hero 灯箱等签名元素必须保留；页面栅格、留白、层级继续由千摊自建样式决定。
组件只替换「手指碰到的那一层」，不替换「眼睛看到的整体」。

**② 千摊不得重造交互**

弹层、选择器、手势、下拉筛选一律走 `miniprogram/utils/ui.js` + `components/ui-host/`，
`pages/` 与 `pkg-*/` 下禁止直接出现 `wx.showModal` / `wx.showActionSheet` 与原生 `<picker>`。
统一交互层提供 `alert / confirm / danger / prompt / choose / pickDate / pickFrom / toast / loading`，
统一返回 Promise；系统弹窗降级实现**只保留在 `utils/ui.js` 一处**（供离线渲染器等无宿主场景兜底），
业务侧不得再自行调用。

**③ 颜色只从 L1 令牌取**

颜色一律从 `app.wxss` 的 L1 品牌令牌（`--green-* / --tomato / --corn / --paper / --ink` 等）取；
L2 桥接层（`--td-*`）**只做映射不做定义**，不引入新色值。页面与自建组件都不写裸色值
（`#xxx` / `rgb()` / `rgba()` 等）。新增 TDesign 组件时须同步补齐 `--td-*` 映射，
浅色与 `.ui-dark` 两套主题各写一遍，否则深色模式会停留在浅色底。

**④ 组件样式类名不进页面**

页面 WXML / WXSS 不写 `.t-dialog__body {}`、`.t-button {}` 等 TDesign 内部类名选择器。
需要微调组件外观时，覆盖 `--td-*` 变量（先组件级、再语义级），不要穿透组件内部 DOM 结构；
组件升级后内部类名变化不应导致页面样式失效。

### 迁移示例

```diff
- wx.showModal({
-   title: '删除这条赊账？',
-   content: '删除后不可恢复',
-   success(r) { if (r.confirm) del(); }
- });
+ const ui = require('../../utils/ui');
+ ui.danger({
+   title: '删除这条赊账？',
+   content: '删除后不可恢复',
+   consequence: '月底对账会少这一笔',
+   confirmText: '确认删除'
+ }).then(ok => { if (ok) del(); });
```

要点：`ui.danger` 把「业务后果」显式建模为 `consequence`，并把 `success` 回调改成 `.then(boolean)`；
替换成本 = 改一行调用 + 补宿主。其余 `alert / confirm / choose / pickDate / pickFrom` 同理。

### ui-host 挂载（每个用到 ui.* 的页面必做）

凡 `.js` 里 `require(.../utils/ui)` 的页面，必须在对应 `.wxml` 末尾挂宿主：

```xml
<ui-host id="ui-host" />
```

`ui-host` 已在 `app.json` 全局注册，无需在页面 `.json` 重复声明。不挂宿主时统一交互层
找不到组件实例，只能走系统弹窗降级，界面会退回「系统默认脸」。门禁 **G-4「宿主挂载齐全」**
会逐个校验并列出缺失的 `.wxml` 文件名。

> 门禁复跑：`python qiantan-brain/scripts/ui-gates.py`（加 `--json` 只输出 JSON）。
> v6 落地状态与并发工作流分工见 `docs/小程序UI升级方案-v6-TDesign融合.md` 第 9 章。
