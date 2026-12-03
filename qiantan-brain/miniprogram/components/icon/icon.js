/**
 * 千摊智脑 · 主题化线描图标组件
 * 通过 CSS mask 渲染 SVG，颜色跟随父级/传入 color（默认跟随 --ink-2）。
 * 用法：<icon name="leaf" size="md" color="var(--green-700)"/>
 *
 * v8.1 无障碍：图标是纯装饰性 view，读屏默认读不出任何内容。
 * 原来 aria-label 直接绑英文 name（如 "cart"），中文用户听到的是无意义音节。
 * 这里把 51 个图标名映射成中文业务描述；调用方也可用 label 属性覆盖
 * （例如同一个 cart 图标在「加购」和「查看购物车」两处语义不同）。
 */
var LABELS = {
  info: '说明', leaf: '生鲜', mic: '语音输入', bulb: '提示', camera: '拍照', box: '库存',
  mirror: '对照', spark: '智能建议', calendar: '日历', trophy: '销冠', chart: '图表',
  scan: '扫码', check: '已完成', cart: '购物车', refresh: '刷新', plus: '新增',
  search: '搜索', book: '账本', help: '帮助', edit: '编辑', chat: '对话', doc: '单据',
  truck: '进货', clipboard: '清单', coin: '金额', broadcast: '播报', shield: '保障',
  receipt: '小票', alert: '警告', close: '关闭', star: '收藏', 'wifi-off': '离线',
  home: '首页', users: '人员', card: '银行卡', download: '下载', lock: '锁定',
  ruler: '规格', image: '图片', phone: '手机', eye: '显示', 'eye-off': '隐藏',
  fire: '热销', trend: '趋势', bot: '智能参谋', bolt: '快捷', settings: '设置',
  tag: '价签', scale: '称重', clock: '时间', heart: '已赞', thumb: '点赞',
};

Component({
  properties: {
    name: { type: String, value: '' },
    size: { type: String, value: 'md' },   // sm | md | lg | 数字(24/28/30/40 rpx)
    color: { type: String, value: '' },
    label: { type: String, value: '' },    // 语义覆盖（同一图标不同场景）
    decorative: { type: Boolean, value: false }, // 纯装饰：从读屏树里隐藏
  },

  data: {
    iconLabel: '',
    ariaHidden: false,
  },

  observers: {
    'name, label, decorative': function (name, label, decorative) {
      this.setData({
        iconLabel: label || LABELS[name] || name || '图标',
        ariaHidden: !!decorative,
      });
    },
  },
});
