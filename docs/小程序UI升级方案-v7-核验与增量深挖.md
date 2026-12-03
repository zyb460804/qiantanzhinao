# 千摊智脑 · 小程序 UI 升级方案 v7.0（核验 + 增量深挖）

> **日期**：2026-11-10  
> **前序**：[`小程序UI升级方案-v6-TDesign融合.md`](小程序UI升级方案-v6-TDesign融合.md)（已全量落地）  
> **配套工具**：`qa/tools/verify-v6.py`、`qa/tools/ui-selftest.js`、`qiantan-brain/scripts/ui-gates.py`  
> **性质**：v6 的**独立核验报告** + 面向 P4/P5 的**增量方案**。不改写 v6 的历史结论。



---

## 1. 核验结论（先看这一节）

v6 声称的 34 页零失败、四道门禁全绿，**经三套独立手段复核，成立**。但复核过程本身发现了 6 个 v6 没覆盖到的问题，其中 3 个是真实缺陷。

### 1.1 三层核验手段

| 层     | 工具                      | 覆盖                                                      | 结果                         |
| ----- | ----------------------- | ------------------------------------------------------- | -------------------------- |
| 静态一致性 | `verify-v6.py`（新增）      | 事件处理器、宿主作用域、弹层语义、picker 链路、深色桥接、组件属性、组件注册、ui 引入、then 覆盖 | 9 项全 PASS（V-4 为刻意保留，见 1.3） |
| 运行时自测 | `ui-selftest.js`（新增）    | `ui.js` 降级/转发、`ui-host` 的 Promise 决议                    | **19 项全 PASS**             |
| 产物实测  | Playwright + `build.js` | 34 页无内容块扫描、深色变量实测、1x 溢出、逐页截图                            | 空块 0、溢出 0、深色实测通过           |

### 1.2 运行时自测抓到的关键保证

```
utils/ui.js 降级与转发
  PASS  confirm 点确定 -> true / 点取消 -> false
  PASS  danger 带 consequence 且 confirmColor=#d93a2b
  PASS  prompt 取消 -> null（不是 false / 空串）
  PASS  存在 #ui-host 时优先走组件，不碰 wx.showModal
  PASS  宿主方法抛错时回落原生，不炸页面
components/ui-host 决议语义
  PASS  连续打开两次不会让第一个 Promise 悬挂
  PASS  pickDate 快捷项直接给出 YYYY-MM-DD
  PASS  主题同步读取 globalData（深色/大字）
```

> 「连续打开两次不悬挂」是这套 API 最容易翻车的地方：被顶替的 Promise 必须以 `null` 结束，否则页面的 `.then` 永远不回调，按钮永久禁用。

### 1.3 核验中发现并已修的 6 个问题

| # | 问题                                                                             | 性质              | 处置                                                                                                                                 |
| - | ------------------------------------------------------------------------------ | --------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| 1 | **`<ui-host>` 挂在页面根 view 之外**，拿不到 `.ui-dark` / `.mode-elder` 作用域 → 深色模式弹层仍是浅底  | 🔴 真缺陷（v6 遗留的坑） | `ui-host` 增加 `_syncTheme()`，`attached` + `pageLifetimes.show` 读 `globalData` 并挂等价 class；实测 `#ffffff → #182019`、`#17201a → #e6ece7` |
| 2 | **`<t-avatar text="...">` 属性不存在**，组件只有默认 slot → 商品头像文字一直是空                     | 🔴 真缺陷（改造前既有）   | 改为 `<t-avatar>{{item._initial}}</t-avatar>`                                                                                        |
| 3 | **Skyline 页面缺 `componentFramework`**，且保留了 Skyline 不支持的 `enablePullDownRefresh` | 🔴 真缺陷（v6 遗留）   | 两页补 `"componentFramework": "glass-easel"`，移除 `enablePullDownRefresh`（改由 `t-pull-down-refresh` 承接）                                  |
| 4 | 34 页 `danger` 全带 `consequence`、`showModal/showActionSheet` 全归零、`ui.*` 引入无遗漏    | ✅ 无问题           | 记录为基线                                                                                                                              |
| 5 | `.ui-dark` 深色桥接 5924 字符，13 个关键颜色变量无缺失                                          | ✅ 无问题           | 记录为基线                                                                                                                              |
| 6 | 全站 `<picker>` 仅剩 pos 订单抽屉 2 个                                                  | ⚠️ 刻意保留         | 见 1.4                                                                                                                              |

### 1.4 两个刻意的例外

- **pos 订单抽屉的起止日期仍用原生 `<picker>`**：位于 `t-drawer` 内部，是次级筛选，原生滚轮在窄抽屉里体验可接受；门禁阈值 ≤8，当前 2。若要归零，换成 `ui.pickDate({ quick: false })` 即可（约 20 行）。
- **`wrapSuspects` 15 页 / 69 处**：这是「单行文本高度 > 2×行高」的**信号**，不是失败。抽查最严重的 inventory（37 处）与 advisor（13 处），实际是 flex 容器 `align-items: stretch` 把 `text` 拉高所致，视觉正常。该指标只用于排查，不进 FAIL。

### 1.5 核验暴露的方法论问题

v6 的「34/34 渲染通过」曾经掩盖了 slot 不透传导致的整页内容丢失。v7 因此新增一条硬规则：

> **渲染通过 ≠ 内容还在。** 任何容器型组件（slot 承载业务内容）接入后，必须同时校验「子内容是否产出」，否则门禁会持续说谎。

`verify-v6.py` 的 V-1/V-7/V-8 与 34 页空块扫描，就是这条规则的落地。

---

## 2. 调研：这一轮新挖到的四件事

### 2.1 glass-easel 已全面开放，Skyline 必须配它（2026-08-12）

| 项     | 结论                                                                                             |
| ----- | ---------------------------------------------------------------------------------------------- |
| 定位    | 组件框架层重写（替代 exparser），**不是**渲染引擎；与 Skyline 互补而非替代                                               |
| 覆盖    | 基础库 ≥ 3.8.12，官方称覆盖约 98% 微信用户                                                                   |
| 收益    | WXML 生成码执行 +20%；列表更新场景数倍；Skyline 下建树耗时 −30%~40%；setData 无序列化开销                                 |
| 新能力   | 动态 slot、Chaining 构造器、trait behaviors、模板内 `let:` / `class:`                                     |
| 启用    | 页面级 `"componentFramework": "glass-easel"`；WebView 后端还需 `"glassEaselWebview": true`（灰度）         |
| 本项目动作 | Skyline 两页已补 `componentFramework`；**全站 WebView 暂不启用**（`glassEaselWebview` 仍是灰度，34 页布局回归成本高于收益） |

### 2.2 Skyline 的三个硬约束（v6 只写了「已知盲区」，这里补可执行结论）

| 约束                          | 影响                                     | 本项目处置                                         |
| --------------------------- | -------------------------------------- | --------------------------------------------- |
| 不支持 `enablePullDownRefresh` | 试点页下拉刷新会失效                             | 已移除该字段；改用 `t-pull-down-refresh`（组件已注册）        |
| `scroll-view` 只渲染在屏节点       | 长列表必须给明确高度，且不能用「高度自适应」写法               | `report` / `stock-flow` 需逐块核对                 |
| WXSS 特性精简                   | `@media`、部分选择器、`position: sticky` 行为差异 | 项目已禁 `@media`（`wxss_lint`），风险可控；`sticky` 需真机验 |

### 2.3 适老化：项目自称合规，实测只有 1.10–1.22 倍

微信官方《小程序适老化设计指南》口径：**字体、图形、按钮等比放大 1.4 倍**；对比度 ≥4.5:1（>18dp 可 3:1）；元素周围加 **12pt** 反馈热区；小元素热区不低于 **40×40pt**；≥44pt 且有清晰边界的元素不必加热区。

实测 `app.wxss` 的 `.mode-elder`：

| token       | 默认    | 适老    | 倍率       |
| ----------- | ----- | ----- | -------- |
| `--fs-2xs`  | 20rpx | 24rpx | 1.20     |
| `--fs-xs`   | 22rpx | 26rpx | 1.18     |
| `--fs-sm`   | 23rpx | 28rpx | 1.22     |
| `--fs-base` | 28rpx | 32rpx | **1.14** |
| `--fs-lg`   | 32rpx | 38rpx | 1.19     |
| `--fs-xl`   | 38rpx | 44rpx | 1.16     |
| `--fs-hero` | 84rpx | 92rpx | 1.10     |

**结论**：整体约 1.15 倍，距离 1.4 有明显差距。直接拉到 1.4 会让 34 页里大量定宽/定高容器溢出（hero、Pos 宫格、表格行）。建议**两档制**：

```css
/* 档位 A · 大字（现有 .mode-elder，1.15×，日常可用） */
.mode-elder { --fs-base: 32rpx; }

/* 档位 B · 超大（新增 .mode-elder-xl，1.4×，只在核心四页开放：
   pos / inventory / voice / index，且这些页需先过 1x 无溢出） */
.mode-elder-xl {
  --fs-2xs: 28rpx;  --fs-xs: 31rpx;  --fs-sm: 32rpx;  --fs-md: 36rpx;
  --fs-base: 39rpx; --fs-lg: 45rpx; --fs-xl: 53rpx;
  --fs-2xl: 64rpx;  --fs-3xl: 81rpx; --fs-hero: 118rpx;
}
```

选 A 还是 B 是产品决策（摊主平均年龄偏高，B 的用户价值明确，但要接受布局重排成本）。

### 2.4 无障碍：官方 19 项基本级指标，项目目前 0 覆盖

| 优先级 | 要求                                         | 本项目现状                | 落地成本                          |
| --- | ------------------------------------------ | -------------------- | ----------------------------- |
| P1  | 可交互元素补 `role`（button/img/checkbox）         | 未做                   | 中（34 页 WXML）                  |
| P1  | 纯图标按钮补 `aria-label`                        | 未做，`icon` 自建组件无该属性   | 低（改 `components/icon`，一处生效全站） |
| P2  | 自定义组件状态同步 `aria-checked` / `aria-expanded` | `ui-host` 弹层未暴露状态    | 低（`ui-host` 内加 2 个属性）         |
| P2  | 字体放大后不截断                                   | 见 2.3                | 与适老化同批                        |
| P3  | 不依赖颜色传达信息                                  | 库存状态已有文字（"正常/临期"），达标 | —                             |

> 微信开发者工具可装「无障碍访问模式插件」，模拟器右下角能看每个组件的读屏内容，是唯一可靠的验收方式。

### 2.5 POS 设计模式（Square / Toast / Rewardly / SmartPrints 横向对照）

| 模式     | 做法                                  | 本项目               | 建议                            |
| ------ | ----------------------------------- | ----------------- | ----------------------------- |
| 分区     | 品类条（顶）+ 商品宫格（中）+ 购物车/结算（右或底）        | ✅ 已是三区            | 保持                            |
| 宫格密度可配 | 列数 **2–6**、商品名字号 **12–28** 可按收银台配置  | 固定 2 列            | 把「列数/字号」提到设置项，老人模式自动 2 列      |
| 搜索     | 同时匹配 **name / code / tag**；唯一命中直接加购 | 只匹配名称             | 加 code（条码）匹配 + 唯一命中直接加购，少一次点击 |
| 收藏     | 常点商品置顶（favorites）                   | 无                 | 用现有 `sku` 频次统计生成「常卖」分组        |
| 挂单     | parked baskets，可多单并行                | ✅ 有挂单             | 保持                            |
| 离线     | 本地排队、恢复后同步、绝不阻塞收银                   | ✅ 有 `pos-offline` | 保持                            |
| 收据     | 蓝牙 ESC/POS 打印                       | 有 canvas 海报       | 不在本轮范围                        |
| 班次     | shift 开关 + 现金对账                     | ✅ 有日结             | 保持                            |

**唯一高价值增量**：搜索匹配 code + 唯一命中直接加购。按 30 单/日、每单少 1 次点击估算，一年省约 1 万次操作。

### 2.6 可抄的组件结构：Vant Sku 的三段式

Vant 的 `Sku` 把「选规格」拆成固定顺序的插槽，值得直接借用其数据模型（本项目商品有箱/斤换算，本质是多规格）：

```
tree: [{ k:'包装', k_s:'s1', v:[{id,name,imgUrl}] }]   // 规格类目
list: [{ id, s1, price, stock_num }]                    // 组合与库存
none_sku / price / stock_num / messages                 // 兜底与留言
slots: header → group → stepper → messages → actions
```

对比本项目：`catalog-units` 已有「箱→斤 ×30」的换算关系，但**没有「规格组合 × 库存 × 价格」的三维模型**。当商品出现「箱/斤/袋」多包装且价格不同时，现在的实现是分 SKU 建多条记录 —— 用 Vant 的 `tree + list` 可以收敛成一条商品 + N 个组合。

---

## 3. 组件能力矩阵（96 个组件的实测盘点）

`miniprogram_npm/tdesign-miniprogram` 实有 **96 个**组件目录（v6 按官方文档写的 66 是文档口径，本地构建产物更多）。项目已用 **24 个**，未用 72 个。

按「事件数×2 + 属性数 + 插槽数×2」打分，未使用的高能力组件 Top 12：

| 组件                        | props | events | slots | 对本项目的价值                         |
| ------------------------- | ----- | ------ | ----- | ------------------------------- |
| `t-input`                 | 40    | 8      | 6     | 表单统一（现在各处手写 input，样式漂移）         |
| `t-upload`                | 21    | 5      | 3     | 证照、小票拍照（supplier 现在手写）          |
| `t-pull-down-refresh`     | 16    | 7      | 2     | 24 页在用原生下拉刷新；Skyline 下必需        |
| `t-textarea`              | 28    | 6      | 1     | 反馈、备注（profile/trace 手写）         |
| `t-message`               | 14    | 3      | 5     | 全局消息条（现在用 toast 顶）              |
| `t-swiper`                | 16    | 4      | 2     | 首页 banner（现在自建轮播）               |
| `t-cell` / `t-cell-group` | 13    | 1      | 6     | 设置类页面骨架（profile 手写 40+ 行）       |
| `t-picker`                | 15    | 6      | 0     | 多列选择（如「品类 + 单位」联动）              |
| `t-cascader`              | 14    | 2      | 4     | 品类层级（现在手写两层）                    |
| `t-guide`                 | 16    | 5      | 0     | 新手引导（摊主首次使用，现在没有）               |
| `t-calendar`              | 17    | 4      | 0     | 报表区间（比 date-time-picker 更适合选范围） |
| `t-checkbox` / `t-radio`  | 17    | 0      | 4     | 盘点区域多选、支付方式单选                   |

---

## 4. 增量方案（P4 / P5）

### P4 · 收口剩余手写件（1 周，风险低）

| #    | 事项      | 现状                               | 目标                                           | 收益           |
| ---- | ------- | -------------------------------- | -------------------------------------------- | ------------ |
| P4-1 | 手写空态收敛  | 17 文件 / 43 处 `.empty-state`      | 全部换 `t-empty`，统一插图位与行动按钮                     | 视觉一致性        |
| P4-2 | 手写骨架收敛  | 21 文件 / 51 处 `.skeleton`         | 换 `t-skeleton` 的三种预设（列表/卡片/头图）               | 视觉一致性        |
| P4-3 | 手写折叠面板  | `ui-acc` 22 处 / 2 文件             | 换 `t-collapse` + `t-collapse-panel`          | 交互一致性        |
| P4-4 | 设置页骨架   | profile 手写 40+ 行行式布局             | `t-cell-group` + `t-cell`                    | 少 200 行 WXML |
| P4-5 | 表单统一    | 各页手写 `input`                     | `t-input` + `t-form` + `t-form-item`（校验规则内置） | 少重复校验代码      |
| P4-6 | 图标按钮无障碍 | `components/icon` 无 `aria-label` | 组件加 `aria-label` / `role="img"` 透传           | 一次改动全站生效     |

**验收**：`grep -c "empty-state"` ≤ 3（保留特殊版式）；`ui-acc` 归零；`t-input` 覆盖 ≥ 8 页。

### P5 · 引擎与无障碍（2 周，风险中）

| #    | 事项                           | 内容                                                                            |
| ---- | ---------------------------- | ----------------------------------------------------------------------------- |
| P5-1 | `t-pull-down-refresh` 替换原生下拉 | 24 页；Skyline 试点两页优先，其余按需                                                      |
| P5-2 | 适老化两档制                       | 新增 `.mode-elder-xl`（1.4×），先只在 pos / inventory / voice / index 四页灰度，过 1x 无溢出再扩 |
| P5-3 | 无障碍 19 项                     | 按 2.4 的 P1/P2 顺序推进，用开发者工具「无障碍访问模式插件」验收                                        |
| P5-4 | 商品多规格模型                      | 借 Vant Sku 的 `tree + list` 重构 `catalog-units`，一条商品挂 N 个包装组合                   |
| P5-5 | POS 搜索增强                     | name/code/tag 三路匹配 + 唯一命中直接加购                                                 |
| P5-6 | Skyline 扩面                   | 试点两页过真机门槛（首屏 −30%、掉帧 −30%、内存 −30%）后再评估 `insight` / `regulars`                 |

### 明确不做

1. 全站启用 `glassEaselWebview`（灰度特性，34 页回归成本高）；
2. 全站 Skyline（长尾页面用不到虚拟列表，收益不抵风险）；
3. 引入 Vant/NutUI 组件包（只抄结构与数据模型，不引入第二套主题）；
4. 上第三方图表库（v5.6 已全量退役 canvas 图表）。

---

## 5. 复跑方式

```bash
# 四道 UI 门禁（G-2 桥接 / G-3 弹层残留 / G-4 宿主挂载 / G-5 1x 走查）
python qiantan-brain/scripts/ui-gates.py

# 九项一致性核验（事件处理器 / 宿主作用域 / 弹层语义 / 深色桥接 / 组件属性…）
python qa/tools/verify-v6.py

# 十九项运行时自测（降级路径 / 宿主转发 / Promise 决议）
node qa/tools/ui-selftest.js

# 全量渲染 + 两套截图
cd qa/tools/render && node build.js && node build.js --state=1x
node shot.js && node shot.js --state=1x --dpi=1
```

---

## 6. 证据索引

| 结论             | 复现命令                                                                         |
| -------------- | ---------------------------------------------------------------------------- |
| 34 页零空块        | Playwright 全量扫描 `view/scroll-view` 中 `width≥280 && height≥180 && 无文本` → `[]` |
| 深色变量实测         | `#ffffff → #182019`、`#17201a → #e6ece7`（给 `.uih-root` 加 `ui-dark` 前后对比）      |
| 弹层全归零          | `grep -rc "wx.showModal" pages pkg-*` → 0                                    |
| 适老化倍率          | `app.wxss` 第 222–234 行 vs 第 1389–1400 行                                      |
| 组件 96 个        | `miniprogram_npm/tdesign-miniprogram/*/props.js` 计数                          |
| glass-easel 口径 | 微信官方《Skyline 特性》+ 2026-08-12 开放公告                                            |
| 适老化 1.4 倍      | 微信官方《小程序适老化设计指南》3.2                                                          |
