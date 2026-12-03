/** WXSS → CSS：rpx 折算、@import 展开、page 选择器映射、组件 :host。 */
const fs = require('fs');
const path = require('path');

const RPX = 0.5; // 375 逻辑宽下 1rpx = 0.5px

function expandImports(css, file, seen = new Set()) {
  return css.replace(/@import\s+["']([^"']+)["']\s*;/g, (_, spec) => {
    const abs = spec.startsWith('/')
      ? path.join(path.resolve(__dirname, '../../../qiantan-brain/miniprogram'), spec)
      : path.resolve(path.dirname(file), spec);
    if (seen.has(abs) || !fs.existsSync(abs)) return '';
    seen.add(abs);
    return expandImports(fs.readFileSync(abs, 'utf8'), abs, seen);
  });
}

function rpx(css) {
  return css.replace(/(-?\d*\.?\d+)rpx/g, (_, num) => {
    const v = parseFloat(num) * RPX;
    return (Math.round(v * 100) / 100) + 'px';
  });
}

function compile(file, opts = {}) {
  if (!fs.existsSync(file)) return '';
  let css = expandImports(fs.readFileSync(file, 'utf8'), file);
  css = css.replace(/\/\*[\s\S]*?\*\//g, '');
  css = rpx(css);
  // page 选择器 → body（渲染根）
  css = css.replace(/(^|[},])\s*page\s*\{/g, '$1 body{');
  css = css.replace(/(^|[},])\s*page\s+([.#a-zA-Z])/g, '$1 body $2');
  if (opts.hostTag) {
    css = css.replace(/(^|[},])\s*:host\s*\{/g, '$1 ' + opts.hostTag + '{');
  }
  return css;
}

const BASE_CSS = `
html,body{margin:0;padding:0;}
body{width:375px;min-height:812px;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",Arial,sans-serif;
  -webkit-font-smoothing:antialiased;color:var(--ink,#17201a);background:var(--canvas,#f3f5f1);
  font-size:14px;line-height:1.5;}
view,scroll-view,swiper,swiper-item,block,form,label,navigator,movable-area,movable-view,cover-view,page-meta{display:block;box-sizing:border-box;}
.__comp-fallback{display:block;padding:24px 16px;text-align:center;font-size:13px;color:var(--muted,#5c665f);line-height:1.6;}
/* t-avatar：TDesign 头像组件的根类 .t-avatar 挂在组件内部节点上，离线 DOM 里
 * 组件宿主标签不带该类，背景规则落空 → 白字压白卡伪报（2026-11-16）。
 * 这里按真实运行时的组件默认给宿主元素兜底（变量链与 avatar.wxss 一致：
 * 默认 brand 淡底 + brand 深字；深底章由页面内联 --td-avatar-* 覆写）。 */
t-avatar{background-color:var(--td-avatar-bg-color,var(--green-100));color:var(--td-avatar-content-color,var(--green-700));}
.__skel-line{display:block;height:14px;margin:10px 16px;border-radius:6px;background:linear-gradient(90deg,#eceee9,#f7f8f5,#eceee9);}
.__skel-line.short{width:55%;}
text{display:inline;}
image{display:inline-block;box-sizing:border-box;}
button{display:block;box-sizing:border-box;font:inherit;color:inherit;background:none;border:0;padding:0;margin:0;text-align:inherit;line-height:inherit;}
button::after{border:0;}
input,textarea{font:inherit;color:inherit;box-sizing:border-box;border:0;background:none;}
input::placeholder,textarea::placeholder{color:var(--muted,#8b968d);opacity:.85;}
input .__ph,textarea .__ph{color:var(--muted,#8b968d);opacity:.85;}
scroll-view{overflow:hidden;}
icon{display:inline-block;}
.component{display:block;}
`;

module.exports = { compile, BASE_CSS, rpx };
