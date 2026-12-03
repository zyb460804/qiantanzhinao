/**
 * 文档展示页 — 操作指南 / 常见问题 / 隐私政策 / 用户协议
 * 接收 ?type=guide|faq|privacy|terms 参数展示对应文档。
 *
 * 说明：当前四类文档硬编码于本文件（DOCS 对象）。
 * 法律/合规类（privacy、terms）变更需发版审核，存在合规滞后风险。
 * 后续应接入后端 /api/v1/docs?type=xxx 接口下发；在统一接口上线前，
 * 至少给每份文档加 version/effective_date，让 UI 能展示生效时间。
 */
var app = getApp();

var DOCS = {
  guide: {
    title: '操作指南',
    version: '1.0',
    effective_date: '2026-07',
    sections: [
      { h: '一分钟上手', body: '千摊智脑帮你管库存、记流水、看利润。打开首页经营台,今日数据一目了然。' },
      { h: '第一步:记一笔', body: '点底部「记一笔」标签,按住话筒说话(如"进了白菜50斤三毛一斤"),系统自动识别商品、数量、金额,确认后即入库。也支持文字输入。' },
      { h: '第二步:开单收银', body: '点「收银开单」,选商品→输入称重数量→选收款方式(微信/现金/赊账)→确认收款。库存自动扣减,支持挂单和组合支付。' },
      { h: '第三步:看报告', body: '经营报告页展示今日/近7日/近30日的收入、毛利、损耗排行和健康评分,帮你发现经营问题。' },
      { h: '进阶:AI参谋', body: '参谋页根据你的库存、天气、销售数据主动推送建议,比如临期提醒、天气备货调整。点建议卡片可直接跳转处理。' },
      { h: '进阶:拍照识货', body: '进货时拍照,系统自动识别商品并填入入库信息,省去手动输入。识别不准可手动修正。' },
    ],
  },
  faq: {
    title: '常见问题',
    version: '1.0',
    effective_date: '2026-07',
    sections: [
      { h: '断网了还能记账吗?', body: '可以。语音和文字记账会暂存在本地,联网后自动同步到云端,不会丢失。收银订单也会离线暂存。' },
      { h: '数据安全吗?', body: '所有数据加密存储在云端服务器,仅你自己可见。我们不会向第三方分享你的经营数据。详见隐私政策。' },
      { h: '识别不准怎么办?', body: '语音识别后可点「修改」修正商品名;拍照识别可从候选列表选,或手动搜索商品。你的修正会帮助系统学习。' },
      { h: '如何绑定智能秤?', body: '进入设备管理页,点「扫码绑定」扫描设备二维码,或手动注册。绑定后可实现称重数据自动同步。' },
      { h: '多台设备数据同步吗?', body: '是的。同一账号登录,所有数据实时同步。在「我的」页可查看同步状态,手动触发同步。' },
      { h: '如何撤销错误的记录?', body: '在记一笔页的最近记录中,点对应记录可撤销,库存和批次会自动回滚。日结后的历史记录不可直接修改。' },
    ],
  },
  privacy: {
    title: '隐私政策',
    version: '1.0',
    effective_date: '2026-07',
    sections: [
      { h: '信息收集', body: '我们收集以下信息为你提供服务:微信授权的公开信息(昵称)、你主动录入的经营数据(进货、销售、库存、费用)、设备绑定的硬件信息。' },
      { h: '信息使用', body: '收集的信息仅用于:提供经营记录与分析功能、生成智能建议、设备联动、故障排查。我们不会将你的经营数据用于广告投放或出售给第三方。' },
      { h: '信息存储', body: '数据存储在加密的云端服务器,传输使用 HTTPS 加密。本地缓存数据在你主动清除或卸载小程序后删除。' },
      { h: '信息分享', body: '除以下情况外,我们不会分享你的信息:获得你的明确同意;法律法规要求;为维护合法权益(如防范欺诈)。' },
      { h: '你的权利', body: '你有权随时查看、更正、删除你的经营数据。卸载小程序并清除缓存后,本地数据将被删除。云端数据可通过反馈联系我们删除。' },
      { h: '联系方式', body: '如有隐私相关问题,请在「我的-意见反馈」中联系我们,或拨打客服电话。' },
    ],
  },
  terms: {
    title: '用户协议',
    version: '1.0',
    effective_date: '2026-07',
    sections: [
      { h: '服务说明', body: '千摊智脑为小微商户提供经营记录、库存管理、数据分析等工具服务。使用本服务即表示你同意本协议。' },
      { h: '用户责任', body: '你应保证录入的经营数据真实合法,不得利用本服务从事违法违规活动。你对自己录入的数据内容负责。' },
      { h: '知识产权', body: '本小程序的软件、界面、图标等知识产权归开发方所有。你录入的经营数据归你所有,你有权导出和删除。' },
      { h: '服务变更与终止', body: '我们可能随时更新或停止部分功能,并提前通知。若你违反本协议,我们有权限制或终止向你提供服务。' },
      { h: '免责声明', body: '本服务按"现状"提供,我们不对数据的绝对准确性、服务的持续可用性作保证。因系统故障造成的损失,我们在法律允许范围内责任有限。' },
      { h: '协议更新', body: '本协议可能更新,更新后在小程序内公示。继续使用即视为接受更新后的协议。' },
    ],
  },
};

Page({
  data: {
    skinClass: '',
    docTitle: '',
    docVersion: '',
    docEffectiveDate: '',
    sections: [],
    docOpen: 0,   // 默认展开第一条；-1 表示全部收起
    collapseValue: [0],
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function (options) {
    var type = options.type || 'guide';
    var doc = DOCS[type] || DOCS.guide;
    this.setData({
      skinClass: 'skin-' + app.resolveSkin(),
      uiDark: app.globalData.theme === 'dark',
      elderMode: !!app.globalData.elderMode,
      reduce: !!(app.globalData && app.globalData.reduceMotion),
      docTitle: doc.title,
      docVersion: doc.version || '',
      docEffectiveDate: doc.effective_date || '',
      sections: doc.sections,
    });
    wx.setNavigationBarTitle({ title: doc.title });
  },

  onShow: function () {
    this.setData({
      skinClass: 'skin-' + app.resolveSkin(),
      uiDark: app.globalData.theme === 'dark',
      elderMode: !!app.globalData.elderMode,
      reduce: !!(app.globalData && app.globalData.reduceMotion),
    });
  },

  onCollapseChange: function (e) {
    this.setData({ collapseValue: e.detail.value });
  },

  toggleAcc: function (e) {
    var i = Number(e.currentTarget.dataset.i);
    this.setData({ docOpen: this.data.docOpen === i ? -1 : i });
  },
});
