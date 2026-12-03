# Skyline 灰度试点说明

> 千摊智脑 · v6.0 · 2026-11-10
> 适用范围：`qiantan-brain/miniprogram/`
> 关联方案：[`小程序UI升级方案-v6-TDesign融合.md`](小程序UI升级方案-v6-TDesign融合.md) 第 5 章 P3、第 9 章
> 试点性质：**灰度评估，不是整站切换**。只有量化门槛全部达标才继续扩大范围。

> ⚠️ **2026-11-14 回退记录（试点暂停）**：本文件最初声称「三个字段缺一不可」却漏掉了
> Skyline 的硬性要求 `"navigationStyle": "custom"`，且「其余 32 页不受影响」的说法与
> 真实微信开发者工具实测矛盾——缺 navigationStyle 时报
> 「页面 renderer 为 skyline，页面配置 navigationStyle 需设置为 custom」，**模拟器
> 整体启动失败（全部 34 页不可用）**，而非单页降级。另发现 report.json 被顺手删掉
> `enablePullDownRefresh: true`、stock-flow.json 新文件也未声明，导致两页既有的
> `onPullDownRefresh` 处理器（含 A1-07 无条件兜底）变成死代码。当日已回退两页的
> `renderer` / `componentFramework` 字段并恢复下拉刷新配置；重新灰度前必须：
> ①补 `navigationStyle: custom` 并为两页自绘导航（navigateTo 子页无返回按钮会困住用户）；
> ②在真实微信开发者工具内完成模拟器启动验证（此前 12 轮 QA 全跑在自研离线渲染管线
> qa/tools/render 上，从未在真实工具内启动，故 P0 一直未被发现）。本文其余章节保留
> 作为灰度方法论，字段清单以本记录为准。

---

## 1. 试点范围

只开两页，且都在 `pkg-insight` 子包内：

| 页面 | 页面路径 | 页面 `.json` | 选择理由 |
|---|---|---|---|
| 经营报告 | `pkg-insight/report/report` | `qiantan-brain/miniprogram/pkg-insight/report/report.json` | 纯展示 + 趋势长列表，无自定义导航、无输入类组件 |
| 商品进销存 | `pkg-insight/stock-flow/stock-flow` | `qiantan-brain/miniprogram/pkg-insight/stock-flow/stock-flow.json` | 长列表 + 分组滚动，最能验证 `list-view` / `sticky-section` 收益 |

两页的 `.json` 需增加页面级开关（**三个字段缺一不可**）：

```json
{
  "navigationBarTitleText": "经营报告",
  "renderer": "skyline",
  "componentFramework": "glass-easel",
  "usingComponents": {
    "icon": "/components/icon/icon",
    "mascot": "/components/mascot/mascot"
  }
}
```

> `"renderer": "skyline"` 是**页面级**字段，只影响声明它的页面；其余 32 页仍走 WebView，
> 不受影响。两页必须同时开启，避免只开一页造成「半截」对比样本。

### 1.1 `componentFramework` 不是可选项

Skyline 全量跑在 **glass-easel**（微信新一代组件框架，2026-08-12 全面开放，基础库 ≥ 3.8.12
覆盖约 98% 用户）上。少写 `"componentFramework": "glass-easel"` 时，不同基础库版本对
默认框架的处理不一致，会出现「同一份代码，部分机型组件不渲染」的隐性差异，因此显式声明。

> 全站其余 32 页**不启用** `"glassEaselWebview": true`。该字段在 WebView 后端仍属灰度，
> 34 页布局回归成本高于收益，等 Skyline 试点出量化结论后再评估。

### 1.2 `enablePullDownRefresh` 必须移除

Skyline **不支持**原生下拉刷新（内置组件行为与 WebView 不同）。两页原 `.json` 里的
`"enablePullDownRefresh": true` 已移除，下拉刷新改由页面内 `t-pull-down-refresh` 承接：

```xml
<t-pull-down-refresh value="{{refreshVisible}}" bind:refresh="onRefresh">
  <!-- 原有的 scroll-view / 列表内容 -->
</t-pull-down-refresh>
```

组件已在 `app.json` 全局注册（`t-pull-down-refresh`）。**这一步在真机验收时必须逐页确认**，
否则用户下拉没有反馈，会误判成「页面卡死」。

试点期在这两页重点验证 Skyline 的 `list-view` 虚拟列表、`sticky-section` 分组吸顶与
`grid-view` 宫格复用池，不引入本文第 4 节列出的盲区组件。

---

## 2. app.json 的 `rendererOptions.skyline` 配置

全局配置位于 `qiantan-brain/miniprogram/app.json`，已就位：

```json
"rendererOptions": {
  "skyline": {
    "defaultDisplayBlock": true,
    "defaultContentBox": true,
    "tagNameStyleIsolation": "legacy"
  }
}
```

三个开关都是**「让 Skyline 的默认布局行为向 WebView 对齐」**的兼容项，用来降低引擎切换带来的样式漂移：

| 字段 | 作用 |
|---|---|
| `defaultDisplayBlock` | 统一自定义组件根节点的默认 `display`，避免 Skyline 与 WebView 默认行内/块级行为不一致导致排版错位 |
| `defaultContentBox` | 统一默认盒模型（`box-sizing`），避免宽高计算口径不同造成尺寸漂移 |
| `tagNameStyleIsolation` | 取 `legacy`，让标签名选择器的样式隔离行为贴近 WebView，兼容既有 WXSS 写法 |

> 该配置只描述「如何渲染 Skyline 页面」，对未声明 `renderer` 的 WebView 页面无副作用。
> 字段语义以微信官方 Skyline 文档为准；改动 `app.json` 由其独占工作流统一处理。

---

## 3. 量化门槛（三项全过才继续）

在**同一机型、同一数据集、同一网络与缓存状态**下，分别与 WebView 基线对比，三项指标**均**要
优于 WebView **30% 以上**（即 Skyline ≤ WebView × 0.7）才允许把灰度扩大到更多页面；
任意一项不达标即按第 5 节整包回退。

| 指标 | 口径 | 达标判定 |
|---|---|---|
| 首屏渲染耗时 | 路由 `navigationStart`（或 `onLoad`）→ 首屏内容可见 / `onReady` 打点 | 中位数 ≤ WebView 基线 × 0.7 |
| 滚动掉帧率 | 匀速滚动长列表期间，帧间隔 > 16.7ms 的帧占比 | 掉帧率 ≤ WebView 基线 × 0.7 |
| 内存峰值 | 页面驻留并滚动期间的进程内存峰值 | 峰值 ≤ WebView 基线 × 0.7 |

补充要求：

- 不掉功能、不改视觉：两页在 Skyline 下必须通过既有 34 页渲染门禁与 375×812 @1x 走查（无折行、无横向溢出）。
- 交互不回归：`ui-host` 弹层正常；下拉刷新已由 `t-pull-down-refresh` 承接（Skyline 不支持原生 `enablePullDownRefresh`）。
- 三项指标必须**同时**达标，不允许用「两项大优 + 一项略差」折中。

---

## 4. 已知盲区（试点期必须规避）

Skyline 当前不支持 / 部分不支持以下能力，试点两页不得引入：

| 盲区 | 说明 |
|---|---|
| 自定义导航栏 | `"navigationStyle": "custom"` 下导航栏相关能力受限；两页继续使用原生导航栏配置 |
| `web-view` | 不支持 |
| `editor` | 不支持 |
| `movable-*` | `movable-view` / `movable-area` 不支持 |
| `page-meta` | 部分属性失效 |
| 其他 | 部分 WXSS 选择器、CSS 属性与标签名样式隔离存在差异；这也是 `tagNameStyleIsolation: "legacy"` 存在的原因 |

> 这两页是「纯展示 + 长列表」，恰好绕开上述盲区；若后续要把灰度扩到含输入、
> 拖拽、自定义导航的页面，必须先逐项验证，不能沿用本结论。

---

## 5. 回退步骤（整包回退，不留半截）

Skyline 是页面级开关，**回退不需要改任何业务代码**：

1. 删除两页 `.json` 中的 `"renderer": "skyline"` 字段：
   - `qiantan-brain/miniprogram/pkg-insight/report/report.json`
   - `qiantan-brain/miniprogram/pkg-insight/stock-flow/stock-flow.json`
2. **两页必须同时删除**，只删一页会留下半截状态，禁止。
3. 字段删除后，两页自动回到 WebView 渲染，即为**整包回退**。
   `app.json` 的 `rendererOptions.skyline` 是全局兼容配置，对未声明 `renderer` 的页面不生效，
   保留它不构成半截状态；如需彻底清理，由 `app.json` 独占工作流统一处理，不要单方面改动。
4. 回退后重跑门禁（尤其组件样式完整性、34 页渲染、1x 走查），确认两页视觉与 WebView 基线一致。

> 不引入任何「运行时动态判断引擎」的兼容分支 —— 那会让代码库长期留半截。

---

## 6. 测量方法建议

### 6.1 工具

- 微信开发者工具：性能面板 / Trace 面板采集首屏与帧率；
- 真机：`wx.getPerformance()` 打点 + 开发者工具真机调试；Android 可辅以 `adb` / Perfetto / Systrace；
- 内存：开发者工具 Memory 面板、真机 `wx.onMemoryWarning` 监听，取页面生命周期内峰值。

### 6.2 采样口径

- **首屏**：在 `onLoad` 与 `onReady` 打点，取 `navigationStart → onReady` 耗时；
  同一页每引擎连续跑 ≥ 5 次，去掉首次冷启动后取中位数。
- **滚动掉帧**：用固定脚本匀速滚动两页的主长列表（报告趋势区、进销存明细），
  采样逐帧间隔，统计 > 16.7ms 的帧占比；滚动距离、速度、数据集在两引擎下保持一致。
- **内存峰值**：进入页面 → 滚动到底 → 静置 → 退出，取区间内最大驻留值。
- **样本量**：≥ 3 台机型（含至少 1 台中低端 Android），每台每页每引擎 ≥ 5 次，预热后取中位数。

### 6.3 记录与判定

- 先固化 **WebView 基线**（当前引擎下同一口径的测量值），再测 Skyline，避免无基线对比。
- 把结果写入 `qa/` 下的试点记录（建议 `qa/workflow-20261108/` 或新建 `skyline-*` 目录），
  至少包含：机型 / 微信版本 / 数据集标识 / 三项指标的 WebView 值与 Skyline 值 / 差值百分比 /
  结论（继续灰度 / 回退）。
- 与 1x 走查联动：Skyline 下重新跑一遍 375×812 @1x，确认 `shot-issues.json` 的
  `overflowPages` 为空（对应门禁 G-5）。
- 最终验收：**以主 agent 全量复跑门禁为准**，本说明中的门槛与步骤不构成自动放行。
