# 千摊智脑 · GUI 升级方案 v7「图标与视觉收口」

> **日期**：2026-11-10  
> **前序**：[`小程序UI升级方案-v6-TDesign融合.md`](小程序UI升级方案-v6-TDesign融合.md)（行为层）、[`小程序UI升级方案-v7-核验与增量深挖.md`](小程序UI升级方案-v7-核验与增量深挖.md)（核验）  
> **配套预览**：[`qiantan-gui-upgrade.html`](../qiantan-gui-upgrade.html)  
> **结论**：GUI 能升级，但**只剩最后一公里，且不在配色上**。

---

## 1. 判断：三层机会，只有一层成立

v5.8 已把色彩、字号、圆角、阴影、动效、深浅双主题做到相当完整（12 档字号、195+ 令牌、宋体金额、小票撕边、红印章、hero 灯箱全部落地）。再用两台设计 skill（`frontend-design`、`ui-ux-pro-max`）逐条对照当前截图，能动的只有三处：

| 层             | 内容                       | 感知增益  | 成本    | 结论                         |
| ------------- | ------------------------ | ----- | ----- | -------------------------- |
| **L1 图标系统收口** | 业务页 116 处彩色 emoji → 线描图标 | **高** | 1 天   | ✅ **做**                    |
| L2 纸感纹理叠加     | 45° 纤维 / 网点铺画布           | ≈0    | 0.5 天 | ❌ **不做**（实测不可见，加浓显脏 + 摩尔纹） |
| L3 空间构图破格     | 不对称 / 重叠 / 斜切            | 中     | 3 天+  | ⚠️ 可选（仅分享海报/营销页）           |

### 1.1 为什么 L1 是唯一值得做的

emoji 的问题不是"土"，是**三处硬冲突**：

1. **与线描体系冲突**：`components/icon` 是 24×24 / stroke 2 / 单色 mask，emoji 自带彩色、透视、字重，两者放同一屏必然打架；
2. **跨端不一致**：iOS / Android / PC 微信三套 emoji 字形，同一个 📦 在三个端长得不一样，品牌无法控；
3. **不可换肤**：emoji 是彩色位图语义，深色模式下无法跟随主题，而线描图标用 `background-color` 天然跟随令牌。

### 1.2 为什么 L2 被否掉

做过三档强度实测（45° 纤维 alpha .010/.008、网点 alpha .026、细网格 alpha .012），在 375px 真实视口 × 3 倍像素下截图对照：**三档在页面背景上都几乎不可见**；把 alpha 拉到肉眼可辨的程度，画布立刻显脏，且在真机上会与 2×/3× 屏幕产生摩尔纹。结论：投入产出比不成立，写进"明确不做"。

---

## 2. 已落地的实证（首页试点）

| 位置              | 改造前                             | 改造后                                    |
| --------------- | ------------------------------- | -------------------------------------- |
| 早市晨报圆徽          | 📻 彩色 emoji                     | `broadcast` 线描图标（绿底绿线）                 |
| 时段胶囊文案          | `⚡ / 🌙 / 🌿` 前缀                | 删除（文案已表达时段）                            |
| 动态线索筛选 4 个 chip | `💰 收银` `🚛 进货` `🍂 报损` `📋 记欠` | `coin / truck / leaf / clipboard` + 文字 |
| 时间线节点           | 22rpx 圆点里塞 emoji（糊）             | 纯色点（tone 边框 + 卡片 tag 双重表达类型）           |

**结果**：`pages/index` 的彩色 emoji 从 **7 → 0**；图标库从 **21 → 51** 个。

对照图见 `qa/gui-v7/before-index.png` / `after-index.png`。

---

## 3. 处置结果：116 处全部归位，保留 35 处语义内容

统计口径：`pages/` 与 `pkg-*/` 下 `.wxml` + `.js`（排除 `.test.js`），正则匹配彩色 emoji 区段。

### 3.1 已替换（81 处 / 18 个文件）—— 全部完成

| 文件                         | 数量 | 典型             | 说明                              |
| -------------------------- | -- | -------------- | ------------------------------- |
| `pages/finance`            | 25 | 📋 🏠 👷 💳 📦 | 费用分类图标，WXML 13 + JS 12，需同时改数据字段 |
| `pages/ops`                | 14 | 🍄 💥 🍂 🤏 🍌 | 操作卡图标位                          |
| `pkg-insight/report`       | 9  | 💰 📈 🏆 🤖    | 结论区，WXML 4 + JS 5               |
| `pages/pos`                | 8  | 🔥 🔍 💵 🛒    | 按钮与快捷入口                         |
| `pkg-settings/devices`     | 6  | 🛡 📡 🏷 💡    | 设备状态                            |
| `pages/trace`              | 6  | 🛡 📜 🚨       | 溯源环节                            |
| `pages/catalog`            | 4  | 📷 💡 🔒 📐    | 工具与提示                           |
| `pkg-settings/promo-board` | 3  | 🛡 🖼 📱       | 物料形态                            |
| `pages/credit`             | 3  | 📡 🧾 💬       | 赊账状态                            |
| `pages/preorders`          | 2  | 📡 🧾          | 预订状态                            |
| `pages/stocktake`          | 2  | 🙈 👁          | 盲盘切换                            |
| 其余 7 个文件                   | 7  | 📦 📋 🔁       | 零散                              |

### 3.2 刻意保留（35 处 / 8 个文件）

| 文件                          | 数量 | 为什么留                                  |
| --------------------------- | -- | ------------------------------------- |
| `pages/vision`              | 5  | 🥬🍅🍎🥔🥕 是**识别结果本身**，换线描会丢失"认出了什么菜" |
| `pages/styleguide`          | 14 | 组件演示页，emoji 是演示素材                     |
| `pages/calendar`            | 4  | 🌾🌱🌻 是农事节气内容，属业务语义                  |
| `pages/sandbox`             | 4  | 沙盘演示的天气/庆祝符号                          |
| `pkg-customer/order-status` | 1  | 🧺 顾客端品牌语气，与摊主端不冲突                    |

> 这条边界很重要：**GUI 统一不等于把 emoji 清零**。承载语义内容的 emoji 保留，只收拾"占着图标位的装饰性 emoji"。



---

## 4. 执行步骤

### P6-1 · 图标库补齐 ✅ 已完成

新增 10 个：`truck` `clipboard` `coin` `broadcast` `shield` `receipt` `alert` `close` `star` `wifi-off`。  
全部沿用 24×24 / stroke 2 / round 口径，追加到 `components/icon/icon.wxss`（CSS mask + base64 SVG，零网络请求、跟随主题）。

### P6-2 · 首页试点 ✅ 已完成

见第 2 节。

### P6-3 · 账务与经营页 ✅ 已完成

`finance` 25 处、`ops` 14 处、`report` 9 处 —— 全部清零。  
**注意**：`finance` 与 `report` 的 emoji 有一半在 JS 数据里（`glyph: '🧾'` 形态），改 JS 时要同步改 WXML 的渲染方式（`<text>{{glyph}}</text>` → `<icon name="{{glyph}}" />`），否则会出现"图标名被当文字渲染"。

### P6-4 · 交易与设置页 ✅ 已完成

`pos` 8、`devices` 8、`trace` 9、`catalog` 4、`promo-board` 4、`credit` 3、`preorders` 2、`stocktake` 2，以及 `supplier` / `staff` / `catalog-units` / `inventory` 各 1 —— 全部处理完。

### P7 · 空态插画（可选）

`t-empty` 现在用图标顶替，可升级为 3–4 张定制线描插画（空库存 / 无流水 / 无订单）。成本 1 天，收益中。

### P8 · 标题字体（可选）

`wx.loadFontFace` 引入得意黑做标题（需 https 字体源 + 离线降级）。宋体金额已落地，不缺主角，优先级低于 P6。

---

## 5. 验收

```bash
# 图标类完整性：每个新增 name 在 icon.wxss 里有对应 mask
python qiantan-brain/scripts/ui-gates.py        # G-2/3/4/5 全 PASS
python qa/tools/icon-audit.py                   # 待清理必须为 0，保留项逐条列出理由
python qa/tools/verify-v6.py                    # V-1..V-9 无 ERROR
node qa/tools/ui-selftest.js                    # 19 项运行时自测

# 视觉回归
cd qa/tools/render && node build.js && node shot.js
# 逐页确认：图标与文字基线对齐、深色模式下图标跟随反白、chip 激活态图标变白
```

**逐页检查要点**：

1. `icon` 与文字同一行时基线是否对齐（`.chip` 用 `align-items:center` 已保证）；
2. 深色模式下图标是否跟随（`background-color` 默认 `--ink-2`，`.ui-dark` 已覆写）；
3. chip 激活态图标是否反白（`.chip.active .ui-icon { background-color: var(--white) }`）；
4. 图标尺寸档位：`24 / 26 / 28 / 30 / 34` rpx，不要混用 `sm/md/lg` 与数字档。

---

## 6. 明确不做

1. **不做纸感纹理**（第 1.2 节，实测无效）；
2. **不做全站破格布局**（与"稳、快、不出错"的摊主场景相悖）；
3. **不清零全部 emoji**（第 3.2 节，语义内容保留）；
4. **不引入图标字体或第三方图标库**（现有 mask 方案零请求、可换肤、体积可控）。

---

## 7. 证据索引

| 结论             | 复现                                                 |
| -------------- | -------------------------------------------------- |
| 首页 emoji 7 → 0 | `python -c` 正则扫描 `pages/index/index.{wxml,js}`     |
| 业务页剩余 116 处    | 扫描 `pages/` + `pkg-*/` 的 `.wxml/.js`（排除 test）      |
| 图标 21 → 31     | `grep -c "^\.ui-icon--" components/icon/icon.wxss` |
| 纸纹三档实测         | `.scratch/tex-{0-base,A,B,C}.png`                  |
| 前后对照           | `qa/gui-v7/before-index.png` vs `after-index.png`  |

---

## 8. 执行记录（2026-11-10）

| 批次 | 范围 | 结果 |
|---|---|---|
| P6-1 | 图标库 | 21 → **51** 个（新增 30：truck/clipboard/coin/broadcast/shield/receipt/alert/close/star/wifi-off/home/users/card/download/lock/ruler/image/phone/eye/eye-off/fire/trend/bot/bolt/settings/tag/scale/clock/heart/thumb） |
| P6-2 | `pages/index` | 7 → 0 |
| P6-3 | `finance` / `ops` / `report` | 48 → 0 |
| P6-4 | 其余 15 个业务文件 | 33 → 0 |

**两个执行中的判断**：

1. **分享文案里的 emoji 不换成图标，而是删掉**。`finance.js` / `report.js` / `staff.js` 的「对账小纸条 / 经营战报 / 交接班交割单」是**复制到剪贴板的纯文本**，那里没有图标概念，保留彩色 emoji 反而不够专业。共清理 18 处字符串前缀。
2. **报损原因、状态前缀这类「文字 + emoji」形态，直接删 emoji，不改结构**。`ops` 的 5 个报损原因 chip（🍄腐烂 / 💥碰伤 / 🍂脱水 / 🤏挑拣 / 🍌过熟）如果换成线描图标，五个图标都要表达"损失"，反而语义重复；文字本身已经说清，删掉最干净。

**新增常驻门禁** `qa/tools/icon-audit.py`：把「待清理」与「刻意保留」分开统计，保留项必须写明理由。避免下一个人无脑全删。

> 踩过的坑：Python `re` 字符类里连续写多段 `\uXXXX-\uXXXX` 会出现静默失配，曾把 45 处误报成 0 处。脚本已改为逐段 `join` 构造 pattern。
