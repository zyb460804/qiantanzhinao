# 千摊智脑 · 小程序 UI 升级方案 v6.0

> **副标题**：TDesign 组件体系融合 + 交互骨架重构
> **日期**：2026-11-10
> **范围**：`qiantan-brain/miniprogram/`（34 页 / 8550 行 WXML / 8656 行 WXSS）
> **配套预览**：[`qiantan-ui-upgrade-lab.html`](../qiantan-ui-upgrade-lab.html)
> **基线设计系统**：[`设计系统-v5.0-鲜晨光菜市.md`](设计系统-v5.0-鲜晨光菜市.md)（v5.8 附录）

---

## 0. 结论先说

**视觉层不需要重做，交互层需要重建。**

本项目已经有比绝大多数商业小程序更完整的设计系统（品牌令牌、12 档字号、语义别名层、深浅两套主题、WCAG 对比度治理、减动效开关、34 页视觉门禁）。缺的不是审美，是**手指真正碰到的那一层**：

| 维度 | 现状 | 判断 |
|---|---|---|
| 品牌视觉 | v5.8 完整令牌 + 签名元素（小票撕边 / 红印章 / 宋体金额） | ✅ 保留，不动 |
| 交互组件 | 90 处 `wx.showModal`、14 处 `showActionSheet`、33 个原生 `picker` | ❌ 系统默认脸 |
| 组件库 | TDesign 1.18.0 装了 103 个组件，实际上场 9 类 / 30 处 | ⚠️ 装了没用 |
| 主题桥接 | 已桥 19 个 `--td-*`，实际被引用 394 个 | ❌ 只搭了半截 |
| 视觉门禁 | 今天新增 21 个全局组件后，4 个使用 t-* 的页面**全部渲染失败**（34→30） | 🔴 已修复 |

**升级主线**：让 TDesign 只做「行为层」（弹层 / 表单 / 手势 / 反馈 / 长列表），
让「鲜 · 晨光菜市」继续做「视觉层」（版式 / 色彩 / 签名元素），
两者通过 60 行 CSS 变量桥接，互不侵入。

---

## 1. 调研一：TDesign 小程序到底给了什么

### 1.1 组件体系（66 个正式组件 / 5 大类）

| 分类 | 数量 | 代表组件 | 本项目缺口 |
|---|---|---|---|
| 基础 | 7 | Button / Fab / Icon / Layout / Link / Typography / Divider | 版式自建，不迁 |
| 导航 | 8 | Navbar / TabBar / Tabs / Steps / Drawer / SideBar / Indexes / BackTop | **Drawer 缺**（挂单/订单靠铺开） |
| 输入 | 17 | Picker / DateTimePicker / Calendar / Cascader / Form / Upload / Search / Stepper | **前三项全缺**（用原生 picker 顶） |
| 数据展示 | 21 | Cell / Collapse / Grid / Skeleton / Result / Segmented / Sticky / Table / QRCode / CountDown | **Collapse / Result / Skeleton / Sticky 缺** |
| 反馈 | 13 | Dialog / ActionSheet / DropdownMenu / Popup / Toast / Message / Loading / SwipeCell / NoticeBar | **Dialog / ActionSheet / DropdownMenu / SwipeCell 缺** |

> 另有 AIGC 系列 `chat-list / chat-sender / chat-markdown / chat-thinking / chat-record`（1.16.0 起），
> 正好可用于「AI 参谋」页 —— 见 5.3 的机会点。

### 1.2 三层 Design Token（这是 TDesign 最值得学的东西）

```
品牌色阶层   --td-primary-color-1 … 10     一个主色的 10 阶明度
语义层       --td-brand-color / --td-error-color / --td-text-color-primary
组件层       --td-button-large-height / --td-tag-medium-padding / --td-tab-item-height
```

组件**只读语义层与组件层，不读硬编码色值**。这意味着：只要把语义层指向品牌令牌，103 个组件一次性换皮。
这正是本项目现有 19 个 `--td-*` 桥接变量的思路 —— 但只做了三分之一。

### 1.3 主题机制与本项目门禁天然兼容

官方做法（`page { --td-brand-color: … }`）与项目 `wxss_lint.py` 的「变量只在 `page{}` 定义」规则**完全一致**，
不需要 `:root`、不需要 `@media`、不需要构建插件。**零冲突接入**。

### 1.4 Skyline 渲染引擎（1.4.24 / 2026-10-16）

| 能力 | 对本品类的价值 |
|---|---|
| `list-view` 虚拟列表 | 库存 18 行、订单 13 行、价签行情 —— 长列表性能根治 |
| `sticky-section` / `sticky-header` | 库存按品类分组吸顶，替代手写 sticky |
| `grid-view` | 商品宫格，自带复用池 |
| worklet 手势（pan/scale/long-press） | 收银台长按改价、滑动改数量 |
| `draggable-sheet` | 半屏挂单抽屉 |

**结论**：Skyline 是「长列表 + 手势」的正解，但它不支持自定义导航、部分组件有盲区，
不适合整站切换 —— 放到 P3 用子包灰度。

---

## 2. 调研二：其他开源方案，各取一件

| 方案 | 规模 | 最强的地方 | 值得学的一件 | 不该学 | 本项目结论 |
|---|---|---|---|---|---|
| **TDesign 小程序** | 66 组件 | 组件最全、token 三层最完整、腾讯生态同源 | 全量 `--td-*` 派生色阶（浅底/描边/悬停统一） | 不套它的 Layout/Grid 重写页面 | **主干 · 只做行为层** |
| **Vant Weapp** | 70+ 组件 | 电商业务组件（SKU 选择 / 提交栏 / 地址）开箱即用 | `Sku` 的信息结构：规格 → 数量 → 价格三段式 | 不引入其主题体系（与现有令牌打架） | 抄结构，不装包 |
| **WeUI** | 30+ 组件 | 与微信原生零视觉差异，认知成本最低 | 半屏弹层的尺度（安全区 / 拖拽把手 / 遮罩层级） | 不学它的克制灰调（摊主场景需要色彩编码） | 只借手势 |
| **Ant Design Mini** | 50+ 组件 | CSS 变量覆盖到组件内部；亮/暗双主题并置；适老化细 | `ConfigProvider` + 双主题同源，不做反色 | 不引入 Less 编译链（徒增构建复杂度） | 抄主题开关 |
| **NutUI** | 60+ 组件 | 京东电商场景组件（Price / CountDown / Coupon） | `Price` 组件的金额排版语义（符号/整数/小数分级） | 不引入（Taro/uni 生态绑定） | 参考排版 |
| **Skyline** | 原生引擎 | 虚拟列表 + 手势动画，性能数量级提升 | `list-view` / `sticky-section` | 不整站切换 | P3 子包灰度 |

> **选型结论**：**不换库**。TDesign 是唯一「已装好 + 腾讯生态同源 + token 体系可桥接」的方案，
> 换 Vant/NutUI 的迁移成本（34 页重排 + 全部令牌重映射）远大于收益。
> 真正的问题是「装了没用」，不是「库选错了」。

---

## 3. 本项目体检（全部可复现）

### 3.1 门禁现状 🔴

| 事实 | 证据 |
|---|---|
| `app.json` 今日新增 21 个 `t-*` 全局组件 | `git diff app.json`：`+21` 条 t-* |
| 渲染管线按「页面目录」拼组件路径，`tdesign-miniprogram/…` 必然落空 | `build.js` 原逻辑 `path.join(path.dirname(route), p)` |
| 结果：4 个使用 `t-*` 的页面（经营台/收银台/商品/洞察）全部 `ENOENT`，门禁 **34 → 30** | `node build.js` → `page fail: pages/index/index … notice-bar.wxml` |
| 组件 WXSS 从未注入产物（产物里没有一条 `.t-*` 规则） | `grep "\.t-tag" render/pages__index__index.html` → 0 |
| 修复后恢复 **34/34**，组件样式注入 | `[render] ok=34/34` |
| 但 8 个组件 JS 是 ESM，渲染器无法执行 → 组件「空壳化」 | `SyntaxError: Cannot use import statement outside a module` |

> **最危险的一条**：修复前所有走查截图里，TDesign 组件都是**无样式裸元素**。
> 「34 页 0 失败」这条门禁绿了很久，但没有人真正看过组件库的样子。

### 3.2 交互层欠债

| 指标 | 数量 | 后果 |
|---|---|---|
| `wx.showModal` | **90 处** | 不可换肤、无 loading 态、iOS/Android 双端不一致、无法标红危险项 |
| `wx.showActionSheet` | **14 处** | 无标题、无分组、无危险项红字 |
| 原生 `<picker>` | **33 处** | 滚轮样式不可控、无「今天/昨天/本周」快捷 |
| 手写 `.empty-state` | **26 页** | 26 套留白与字距，视觉漂移 |
| 手写 `.skeleton` | **18 页** | 骨架节奏各不相同 |
| 自建组件 | 7 个 / 129 行 WXML | 组件层非常薄，逻辑全在页面里 |

### 3.3 主题桥接覆盖率

| 指标 | 数值 |
|---|---|
| 已注册 TDesign 组件 | 21 个 |
| 这些组件引用的 `--td-*` 去重变量 | **394 个** |
| `app.wxss` 已桥接 | **19 个**（4.8%） |
| 其中「基础级」（色阶/中性/字体/间距/圆角）待桥 | **≈ 85 个**（含 13 个 `--td-tab-*` 专属） |

典型缺口：`--td-primary-color-1…10`（组件浅底/描边/悬停全靠它）、`--td-gray-color-1…10`、
`--td-success-color-5`、`--td-error-color-6`、`--td-bg-color-component`、`--td-component-border`、
`--td-font-body-*`、`--td-spacer-*`、`--td-radius-*`。

**症状**：同一个语义绿，页面上是 `#1b7a44`，TDesign 组件里可能是腾讯默认 `#2ba471`。

### 3.4 窄屏实证

375px 真机宽度下，收银台 hero 抬头四个元素全部折行（「收银台 · 毫秒开单」的「单」单独掉行，
「云端在线」竖排）。而走查截图按 2 倍像素输出、在窄屏里缩到一半看，**折行恰好被缩没了**。
→ 截图规范需要补一条「1 倍像素原尺寸走查」。

---

## 4. 方案：三层架构与边界

```
┌─ L1 品牌层（已有，不动） ─────────────────────────────┐
│  --green-700 / --tomato / --corn / --paper / --ink     │
│  签名：小票撕边 · 红印章 · 宋体金额 · hero 灯箱         │
└───────────────────────┬───────────────────────────────┘
                        │ 映射（60 行 WXSS）
┌─ L2 桥接层（本次新增） ─┴─────────────────────────────┐
│  --td-primary-color-1…10  →  green-50…950              │
│  --td-gray-color-*        →  paper-2/3 / line           │
│  --td-success/warning/error-color-N →  green/corn/tomato│
│  --td-font-* / --td-spacer-* / --td-radius-*            │
└───────────────────────┬───────────────────────────────┘
                        │ 被读取（零源码改动）
┌─ L3 组件层 ────────────┴───────────────────────────────┐
│  TDesign 66 组件：只管行为（弹层/表单/手势/反馈/列表）   │
│  千摊自建：只管视觉（card/ticket/stamp/kpi/hero）        │
└───────────────────────────────────────────────────────┘
```

### 4.1 边界铁律（写进 CONTRIBUTING）

1. **TDesign 不得决定版式** —— 禁止用 `t-layout` / `t-grid` 重写页面骨架，签名元素必须保留；
2. **千摊不得重造交互** —— 弹层、选择器、手势、下拉筛选一律走 TDesign，不再手写；
3. **颜色只从 L1 取** —— 页面与组件都不写裸色值，L2 只做映射不做定义；
4. **组件样式类名不进页面** —— 需要微调时覆盖 `--td-*`，不写 `.t-dialog__body { … }`。

---

## 5. 分阶段落地

> **状态更新（2026-11-10）**：下列 P0-3/P0-4/P0-5、P1-1/P1-2、P2-1..P2-5、P3
> **已由并发工作流实施，最终以门禁复跑为准**（实施记录见第 9 章）。
> 第 0 章结论表与第 3 章体检中的「现状」数字均为 v6.0 立项时的**历史基线，保留不改**。

| 事项 | 落地状态 |
|---|---|
| P0-3 组件 JS ESM 转译 | ✅ 已落地 |
| P0-4 产物组件样式断言 | ✅ 已落地 |
| P0-5 1 倍像素原尺寸走查 | ✅ 已落地 |
| P1-1 `--td-*` 桥接层（浅色 + `.ui-dark`） | ✅ 已落地 |
| P1-2 弹层收口（`utils/ui.js` + `ui-host`） | ✅ 已落地 |
| P2-1 收银台信息架构 | ✅ 已落地 |
| P2-2 库存长列表 | ✅ 已落地 |
| P2-3 表单与选择器 | ✅ 已落地 |
| P2-4 空态与骨架收敛 | ✅ 已落地 |
| P2-5 AI 参谋对话流（机会点） | ✅ 已落地 |
| P3 Skyline 子包灰度 | ✅ 已落地 |

### P0 · 止血：让门禁重新看得见组件（1–2 天）

> 目的：后续所有视觉改动有可信护栏。**这条不做，P1/P2 全是盲改。**

| # | 事项 | 状态 |
|---|---|---|
| P0-1 | 组件路径解析加 `miniprogram_npm/` 回退（绝对 → 页面目录 → 根目录 → npm 产物） | ✅ 已修 `qa/tools/render/build.js`，`ok=34/34` |
| P0-2 | 组件 WXSS 改为按归一后路径编译注入（此前被静默跳过） | ✅ 已修，产物已有 `.t-*` 规则 |
| P0-3 | 组件 JS 是 ESM，渲染器需转译（esbuild transform 或 `import`→`require` 正则） | ✅ 已落地 |
| P0-4 | 产物断言：`render/*.html` 若出现已注册组件但无对应 `.t-*` 规则 → 判失败 | ✅ 已落地 |
| P0-5 | 截图规范补「1 倍像素原尺寸」走查（防折行被缩没） | ✅ 已落地 |

**验收**：`node build.js` → 34/34；`render-report.json` 里 `componentStyleMissing=[]`；
首页顶部 `t-notice-bar` 正常渲染（不再是一行裸文本）。

---

### P1 · 换骨架：桥接层 + 弹层收口（1 周）

#### P1-1 补齐 `--td-*` 桥接层（约 60 行）

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

追加到 `app.wxss` 的 `page{}` 内，与现有令牌同层：

```css
/* ============ TDesign 桥接层 v6.0 ============
   原则：只做映射，不定义新颜色；值一律来自 L1 品牌层。
   缺失变量会回退到 TDesign 默认（腾讯蓝/绿），必须全量覆盖。 */

/* 品牌色 10 阶：组件浅底、描边、hover、disabled 全靠它 */
--td-primary-color-1:  var(--green-50);
--td-primary-color-2:  var(--green-100);
--td-primary-color-3:  var(--green-200);
--td-primary-color-4:  var(--green-300);
--td-primary-color-6:  var(--green-600);
--td-primary-color-7:  var(--green-700);   /* 主色 */
--td-primary-color-8:  var(--green-800);
--td-primary-color-9:  var(--green-900);
--td-primary-color-10: var(--green-950);

/* 语义状态：与页面上的 tag/banner 完全同源 */
--td-success-color-1:  var(--green-50);
--td-success-color-5:  var(--green-600);
--td-warning-color-1:  var(--corn-soft);
--td-warning-color-5:  var(--corn);
--td-error-color-1:    var(--tomato-soft);
--td-error-color-6:    var(--tomato);
--td-error-color-7:    var(--tomato-600);

/* 中性层：不用腾讯灰，用白瓷纸面 */
--td-gray-color-1:  var(--paper-2);
--td-gray-color-2:  var(--paper-3);
--td-gray-color-3:  var(--paper-3);
--td-gray-color-4:  var(--line);
--td-gray-color-6:  var(--muted);
--td-gray-color-10: var(--ink);
--td-bg-color-page:            var(--canvas);
--td-bg-color-container:       var(--paper);
--td-bg-color-component:       var(--paper-2);
--td-bg-color-secondarycontainer: var(--paper-2);
--td-bg-color-component-disabled: var(--paper-3);
--td-component-border:  1rpx solid var(--ring);
--td-component-stroke:  var(--line);
--td-text-color-anti:   var(--white);
--td-text-color-disabled: var(--muted);
--td-mask-active:       var(--scrim-40);

/* 字体：与页面同一套；金额仍走宋体（页面层控制，组件不碰） */
--td-font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui;
--td-font-size-base: var(--fs-base);
--td-font-body-small:   var(--fs-sm) / 1.5  var(--td-font-family);
--td-font-body-medium:  var(--fs-base) / 1.5 var(--td-font-family);
--td-font-body-large:   var(--fs-lg) / 1.5  var(--td-font-family);
--td-font-title-large:  var(--fs-xl) / 1.35 var(--td-font-family);

/* 形状与节奏：白瓷器，不是圆角糖 */
--td-radius-small:   var(--r-sm);
--td-radius-default: var(--r-md);
--td-radius-large:   var(--r-lg);
--td-radius-round:   var(--r-xl);
--td-radius-circle:  50%;
--td-spacer:   16rpx;
--td-spacer-1: 8rpx;
--td-spacer-2: 16rpx;
--td-spacer-3: 24rpx;
--td-spacer-4: 32rpx;

/* 动效：与项目 .rise 同一条缓动 */
--td-anim-duration-base: 220ms;
--td-anim-time-fn-easing: cubic-bezier(0.16, 1, 0.3, 1);
```

> 注意：`.ui-dark` 里需要**同步覆写**颜色类变量（`--td-primary-color-1/2/3`、`--td-gray-color-*`、
> `--td-bg-color-*`、`--td-text-color-*`），否则深色模式下组件会停留在浅色底。
> 这是 P1 唯一的坑：**桥接层必须两套主题各写一遍**。

#### P1-2 弹层收口：一个语义 API 替掉 90 处系统弹窗

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

新增 `miniprogram/utils/ui.js`：

```js
/**
 * 千摊统一交互层 v6.0
 * 目标：页面不再直接调 wx.showModal / showActionSheet / picker。
 * 保持 Promise 签名，替换成本 = 改一行。
 */
const ui = {
  /** 普通确认：单按钮信息型 */
  alert({ title, content, confirmText = '知道了' } = {}) {},

  /** 危险确认：红主按钮 + 业务后果文案，必须传 consequence */
  danger({ title, content, consequence, confirmText = '确认删除' } = {}) {},

  /** 二选一及以上：底部动作面板，支持 { danger: true } 标红 */
  choose({ title, items } = {}) {},

  /** 选日期：带「今天 / 昨天 / 本周 / 上月」快捷 */
  pickDate({ value, mode = 'date', quick = true } = {}) {},

  /** 选一项：Picker 包装，返回 { label, value } */
  pickFrom({ title, options, value } = {}) {},
};
```

页面侧迁移：

```diff
- wx.showModal({ title:'删除这条赊账？', content:'删除后不可恢复', success(r){ if(r.confirm) del(); } });
+ ui.danger({ title:'删除这条赊账？', consequence:'月底对账会少这一笔', confirmText:'确认删除' }).then(ok => ok && del());
```

**改造清单**（按收益排序，逐页回归）：

| 优先级 | 页面 | 调用点 | 改造内容 |
|---|---|---|---|
| 1 | `pos` 收银台 | 最高频，退款/挂单/清空 | danger + choose |
| 2 | `inventory` 库存 | 售罄、改价、删除批次 | danger + pickFrom |
| 3 | `credit` 赊账 | 回款、核销、删除 | danger + pickDate |
| 4 | `purchase` 采购 | 验收、退货 | choose + pickDate |
| 5 | `finance` / `ops` | 导出、日结 | pickDate + alert |
| 6 | 其余 15 页 | 零散 | alert / choose |

**验收**：`grep -rc "wx.showModal" pages/` 归零；`wx.showActionSheet` 归零；
原生 `<picker>` 从 33 降到 ≤ 8（保留少量非日期场景）。

---

### P2 · 信息架构：长列表与选择器（2 周）

> 这一阶段不碰样式，只搬结构。目标是「核心路径少滚两屏」。

#### P2-1 收银台（2528px → 单屏）

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

| 现状 | 改法 | 组件 |
|---|---|---|
| 13 条订单默认铺在底部，把主流程推到 2500px | 收进右侧抽屉，默认收起，入口带角标 | `t-drawer` + `t-badge` |
| 商品宫格 3 列、字号 22rpx、热区不足 | 2 列，商品名 28rpx、价格 38rpx、加购热区 ≥ 88rpx | `t-grid` 或自建 |
| 品类横滑 chip（12 个放不下） | 顶部下拉菜单，带计数 | `t-dropdown-menu` |
| 顶部 4 个 pill 折行 | 收敛为 2 个：挂单角标 + 大字关怀开关 | — |
| 结算栏 | 固定底部，金额 + 主 CTA + 支付方式 | `t-button`（block） |

#### P2-2 库存（18 行全展开）

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

- `t-swipe-cell` 左滑：改价（麦穗金）/ 售罄（价签红），就地操作不跳页；
- `t-sticky` 或 Skyline `sticky-section`：按品类分组吸顶；
- `t-dropdown-menu`：品类 / 库存状态 / 排序三档筛选；
- 批量模式：底部浮出操作条（`t-button` 组）。

#### P2-3 表单与选择器（33 个原生 picker）

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

| 场景 | 现在 | 换成 |
|---|---|---|
| 报表区间 / 对账日期 | 两个原生 picker | `t-date-time-picker` + 快捷 chips |
| 供应商 / SKU 单选 | 原生 picker | `t-picker`（带搜索） |
| 盘点区域多选 | 手写 | `t-checkbox-group` |
| 品类层级 | 手写两层 | `t-cascader` |

#### P2-4 空态与骨架收敛

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

- 26 页 `.empty-state` → 统一 `t-empty`（自定义插图 + 一个主行动）；
- 18 页 `.skeleton` → `t-skeleton` 的 `row-col` 预设（列表 / 卡片 / 头图三种模板）；
- 保留 `.skeleton` 的流光动画：用 `--td-*` 桥接渐变，不另写。

#### P2-5 机会点：AI 参谋对话流

> 状态：✅ 已落地（由并发工作流实施，最终以门禁复跑为准）

`t-chat-list / t-chat-sender / t-chat-markdown / t-chat-thinking` 是 TDesign 的 AIGC 组件，
正好匹配「参谋」页的问答形态：`thinking` 展示推理过程、`markdown` 渲染表格与建议、
`sender` 支持语音输入（与项目已有的语音记账链路天然对齐）。**建议作为 P2 的可选加分项。**

---

### P3 · 引擎：Skyline 子包灰度（评估后再定）

| 项 | 内容 |
|---|---|
| 状态 | ✅ 已落地（由并发工作流实施，最终以门禁复跑为准；详见 `docs/Skyline灰度试点说明.md`） |
| 试点范围 | 仅 `pkg-insight`（`report` / `stock-flow`）—— 长列表 + 纯展示，回退成本最低 |
| 用到能力 | `list-view` 虚拟列表、`sticky-section` 吸顶、`grid-view` 宫格 |
| 量化门槛 | 首屏渲染耗时、滚动掉帧率、内存峰值，三项都要优于 WebView **30% 以上**才继续 |
| 回退策略 | 页面级 `"renderer": "skyline"` 单页开关，不达标整包回退，不留半截 |
| 已知盲区 | 自定义导航栏、`web-view`、`editor`、`movable-*` 不支持；`page-meta` 部分属性失效 |

---

## 6. 验收门禁（在现有 9 道之外新增 4 道）

| # | 门禁 | 判定标准 |
|---|---|---|
| G-1 | 组件样式完整性 | 已注册 `t-*` 在产物中必须有对应 `.t-*` 规则，否则 fail |
| G-2 | 桥接覆盖率 | `--td-*` 基础级未覆盖数 = 0；新增组件时必须同步补桥 |
| G-3 | 原生弹层残留 | `wx.showModal` / `showActionSheet` 计数 = 0；原生 `<picker>` ≤ 8 |
| G-4 | 1 倍像素走查 | 34 页在 375×812 @1x 下无折行、无横向溢出（`overflowPages=0`） |

现有门禁保持：`wxss_lint` 41 文件 PASS / 令牌 `undefined=[]` / 34 页 `renderFail=0` /
API 契约 `unmatched=0` / 全量 9 道门禁。

---

## 7. 明确不做的五件事

1. **不整体换 Vant / NutUI** —— 迁移成本 34 页重排，收益只是「组件更多」，而问题不是组件少；
2. **不让 TDesign 决定版式** —— 小票撕边、红印章、宋体数字、hero 灯箱是产品的记忆点，组件只管行为；
3. **不做全站暗色反色** —— 现有 `.ui-dark` 是逐档调过对比度的，反色会毁掉治理成果；
4. **不上第三方图表库** —— canvas 已于 v5.6 全量退役，纯 CSS 图表是正确路线；
5. **不一次性重写 34 页** —— 按「弹层 → 选择器 → 列表 → 引擎」四批，每批独立可回滚。

---

## 8. 工时与风险

| 阶段 | 工作量 | 风险 | 回滚成本 |
|---|---|---|---|
| P0 止血 | 1–2 天 | 低（只动 QA 工具链） | 极低 |
| P1 桥接 + 弹层 | 1 周（桥接 0.5 天 + 90 处迁移 4 天 + 回归 1.5 天） | 中（调用点分散 20 页） | 低（按页回滚） |
| P2 信息架构 | 2 周（收银台 4 天 + 库存 3 天 + 表单 3 天 + 空态骨架 2 天 + 回归 2 天） | 中高（动 WXML 结构） | 中（按页回滚） |
| P3 Skyline | 5 天试点 + 评估 | 高（引擎差异） | 低（单页开关） |

**最大风险不是技术，是「边改边加功能」**。建议每阶段冻结新功能，改完当批门禁再开。

---

## 附录 A · 组件采纳矩阵

| 场景 | 采用 | 理由 |
|---|---|---|
| 危险确认 / 信息提示 | `t-dialog` | 品牌化按钮 + 业务后果文案 |
| 多选一操作 | `t-action-sheet` | 支持危险项标红 |
| 挂单 / 订单 / 筛选面板 | `t-drawer` / `t-dropdown-menu` | 替代铺开与横滑 chip |
| 日期 / 时间 / 区间 | `t-date-time-picker` / `t-calendar` | 替代 33 个原生 picker |
| 列表行操作 | `t-swipe-cell` | 就地改价 / 售罄 |
| 空态 / 骨架 / 结果页 | `t-empty` / `t-skeleton` / `t-result` | 26 + 18 页收敛 |
| 加载 / 反馈 | `t-loading` / `t-toast` / `t-message` | 统一节奏 |
| 折叠 / 步骤 / 分段 | `t-collapse` / `t-steps` / `t-segmented` | 替代手写 ui-acc / ui-steps / seg |
| 上传 / 图片预览 | `t-upload` / `t-image-viewer` | 证照、小票拍照 |
| 二维码 | `t-qrcode` | 收款码、溯源公示 |
| AI 参谋对话 | `t-chat-*` | 机会点（P2 可选） |

**不采用**：`t-layout` / `t-grid`（版式自建）、`t-navbar` / `t-tab-bar`（用原生导航与 tabBar）、
`t-watermark` / `t-color-picker` / `t-tree-select` / `t-rate` / `t-comment`（无对应场景）、
`t-guide` / `t-back-top` / `t-indexes` / `t-side-bar`（场景不匹配）。

---

## 附录 B · 证据索引

| 结论 | 复现命令 / 文件 |
|---|---|
| 21 个 t-* 全局注册 | `git diff qiantan-brain/miniprogram/app.json` |
| 4 页渲染失败 → 已修复 34/34 | `cd qa/tools/render && node build.js` |
| 组件样式曾未注入 | `grep -c "\.t-tag" qa/workflow-20261108/render/pages__index__index.html` |
| 90 处 showModal | `grep -rc "wx.showModal" --include=*.js pages pkg-*` |
| TDesign 实际调用 30 处 | `grep -rho "<t-[a-z-]*" --include=*.wxml pages pkg-* \| sort \| uniq -c` |
| 令牌桥接 19 个 | `grep -o "\-\-td-[a-z0-9-]*" qiantan-brain/miniprogram/app.wxss \| sort -u` |
| 窄屏折行 | `qa/workflow-20261108/render/pages__pos__pos.html` @375×812 @1x |

---

## 9. 实施记录（2026-11-10）

> 本章记录 v6.0 由并发工作流落地的实施状态。所有「✅ 已落地」均为
> **「由并发工作流实施，最终以门禁复跑为准」**的快照，**不是放行结论**。

### 9.1 共享契约（主 agent 先行完成，各工作流只读依赖）

| 文件 | 作用 |
|---|---|
| `miniprogram/utils/ui.js` | 统一交互层：`alert / confirm / danger / prompt / choose / pickDate / pickFrom / toast / loading`，统一 Promise 签名；系统弹窗降级实现仅保留在此一处 |
| `miniprogram/components/ui-host/` | 弹层宿主组件（`ui-host.js` / `.json` / `.wxml` / `.wxss`），`app.json` 全局注册 `<ui-host id="ui-host" />` |
| `miniprogram/app.json`（基线） | 预置 54 个组件注册与 `rendererOptions.skyline` 全局配置 |
| `miniprogram/app.wxss`（基线） | 已有 L1 品牌令牌与深浅两套主题；L2 桥接层由 W3 在其上补齐 |

### 9.2 六条并发工作流与文件范围

> 按「文件独占」划分，彼此集合互斥，避免并发写冲突；编号与边界以主 agent 分工为准。

| # | 工作流 | 独占文件范围 | 职责 |
|---|---|---|---|
| W1 | 主包页面交互迁移 | `miniprogram/pages/**` | `wx.showModal` / `wx.showActionSheet` / 原生 `<picker>` → `ui.*`，WXML 末尾挂 `<ui-host id="ui-host" />` |
| W2 | 子包页面交互迁移 | `miniprogram/pkg-*/**` | `pkg-insight` / `pkg-settings` / `pkg-customer` 三子包同口径迁移 |
| W3 | 主题桥接层 | `miniprogram/app.wxss` | 补齐 L1 → L2 `--td-*` 映射，浅色 + `.ui-dark` 两套各写一遍，只映射不定义新色 |
| W4 | 组件注册收口与引擎开关 | `miniprogram/app.json` | 组件注册收口、`rendererOptions.skyline`、两页 Skyline 试点开关 |
| W5 | QA 渲染器与走查 | `qa/tools/render/**`、`qa/workflow-20261108/**` | ESM 转译、组件样式断言（G-1）、375×812 @1x 走查与 `shot-issues.json` |
| W6 | 规范与门禁（本工作流） | `qiantan-brain/CONTRIBUTING.md`、`docs/**`、`qiantan-brain/scripts/ui-gates.py` | 4 条边界铁律、方案状态回写、4 道门禁脚本、Skyline 试点说明 |

W3 / W4 是在 9.1 共享契约基线上继续收口（补 L2 桥接、补页面 Skyline 开关），并非重建契约；
其余工作流只读依赖契约文件，不重复修改。

### 9.3 新增 4 道门禁

实现于 `qiantan-brain/scripts/ui-gates.py`（纯标准库，`python3` 可跑，`--json` 只输出 JSON，
有 FAIL 时 exit 1；每道门禁给出 `name / status(PASS|FAIL|SKIP) / detail`）：

| 门禁 | 判定标准 |
|---|---|
| G-2 桥接覆盖率 | 扫描 `app.json` 注册的 TDesign 组件对应 WXSS 提取 `--td-*`，排除「以已注册组件名为前缀」的组件专属变量后，基础级缺口必须为 0 |
| G-3 原生弹层残留 | `pages/` 与 `pkg-*/` 下 `wx.showModal` / `wx.showActionSheet` 计数 = 0，原生 `<picker` ≤ 8；按目录排除 `utils/ui.js` 与 `components/ui-host/` 的降级实现 |
| G-4 宿主挂载齐全 | 凡 `.js` 出现 `require(.../utils/ui)`，对应 `.wxml` 必须含 `<ui-host`，缺失列出文件名 |
| G-5 1x 走查 | `qa/workflow-20261108/shot-issues.json` 的 `overflowPages` 非空则 FAIL；文件不存在标 SKIP（不算 FAIL） |

> 门禁编号以 `ui-gates.py` 为准：原第 6 章的 **G-1 组件样式完整性**仍由 `qa/tools/render/build.js`
> 承担，未纳入本脚本；原 G-4「1 倍像素走查」在本脚本中编号为 **G-5**，并新增 G-4「宿主挂载齐全」。

### 9.4 Skyline 试点与回退

- 试点页面：`pkg-insight/report`、`pkg-insight/stock-flow`，页面 `.json` 加 `"renderer": "skyline"`；
  全局 `app.json` 的 `rendererOptions.skyline` 提供兼容开关。
- 量化门槛：首屏耗时 / 滚动掉帧率 / 内存峰值三项均优于 WebView **30% 以上**才继续。
- 回退方式：**删掉两页 `.json` 的 `renderer` 字段即整包回退**（两页同时删，不留半截）。
- 已知盲区（自定义导航栏 / `web-view` / `editor` / `movable-*` / `page-meta` 部分属性）与
  测量方法详见 [`docs/Skyline灰度试点说明.md`](Skyline灰度试点说明.md)。

### 9.5 最终验收

- 上述状态均为「由并发工作流实施，最终以门禁复跑为准」。
- 主 agent 在全部工作流收口后**全量复跑**：`ui-gates.py`（G-2/G-3/G-4/G-5）+ 既有 9 道门禁 +
  34 页渲染 + 1x 走查；以复跑结果作为 v6.0 的最终验收结论。
- 并发期间门禁出现 FAIL 属预期（各工作流尚未收口），不代表方案失败，不要据此回滚已落地内容。
