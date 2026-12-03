/**
 * 千摊智脑 · 品牌空态插画（鲜·晨光菜市）
 * 4 种语义：basket 空清单 / receipt 暂无流水账单 / search 搜索无结果 / offline 加载失败·断网
 * 纯 CSS mask + base64 内联 SVG 线描（48×48 / stroke 2 / round），
 * 颜色只取 app.wxss L1 令牌：--green-50 极浅底、--green-600 线条。
 * 用法：<empty-illust variant="basket" size="md"/>
 * 不依赖 observers：variant 用 wx:if 静态 class 分支，离线渲染器可直接解析。
 */
Component({
  properties: {
    variant: { type: String, value: 'basket' }, // basket | receipt | search | offline
    size: { type: String, value: 'md' },       // sm=120 / md=160 / lg=200 rpx
  },
});
