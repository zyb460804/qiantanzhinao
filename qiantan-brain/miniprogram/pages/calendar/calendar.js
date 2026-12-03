/**
 * 经营日历 — 时令 + 星期策略 + 二十四节气七十二候生鲜物候罗盘 (v3.0 深度升级)
 * 对接 /env/solar-term 节气接口 + /env/forecast 天气预报，融合农时饮食与社群营销。
 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var haptic = require('../../utils/haptic');
var storage = require('../../utils/storage');

var WEEK_LABELS = ['一', '二', '三', '四', '五', '六', '日'];
var WEEK_NAMES = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

var PENTADS = {
  '立春': { phenology: '一候东风解冻，二候蛰虫始振，三候鱼陟负冰', proverb: '春雨惊春清谷天，春分韭菜正当鲜', festival: '迎春·咬春', heroDiet: '春笋·荠菜·香椿·早韭' },
  '雨水': { phenology: '一候獭祭鱼，二候鸿雁来，三候草木萌动', proverb: '雨水春雨贵如油，嫩芽荠菜绿盈头', festival: '接寿·回娘家', heroDiet: '春笋·菠菜·荠菜' },
  '惊蛰': { phenology: '一候桃始华，二候仓庚鸣，三候鹰化为鸠', proverb: '春雷响，万物长，豆芽春韭炒一盘', festival: '祭白虎·吃梨', heroDiet: '春笋·雪梨·豆芽·韭菜' },
  '春分': { phenology: '一候玄鸟至，二候雷乃发声，三候始电', proverb: '春分麦起身，一刻值千金', festival: '吃春菜·立蛋', heroDiet: '香椿·春笋·马兰头·野葱' },
  '清明': { phenology: '一候桐始华，二候田鼠化为鴽，三候虹始见', proverb: '清明前后种瓜豆，艾草青团香满市', festival: '踏青·青团', heroDiet: '艾草·青团·马兰头·春笋' },
  '谷雨': { phenology: '一候萍始生，二候鸣鸠拂羽，三候戴胜降桑', proverb: '谷雨三朝看牡丹，黄瓜莴笋抢早尝', festival: '品谷雨茶·走谷雨', heroDiet: '黄瓜·莴笋·荠菜·春茶' },
  '立夏': { phenology: '一候蝼蝈鸣，二候蚯蚓出，三候王瓜生', proverb: '立夏尝三鲜，蚕豆炒饭香，樱桃红如玛瑙', festival: '尝三鲜·秤人', heroDiet: '蚕豆·立夏蛋·番茄·黄瓜' },
  '小满': { phenology: '一候苦菜秀，二候靡草死，三候麦秋至', proverb: '小满小满，麦粒渐满，苦菜降火正当时', festival: '祭蚕神·吃苦菜', heroDiet: '苦瓜·苦菜·番茄·黄瓜' },
  '芒种': { phenology: '一候螳螂生，二候鵙始鸣，三候反舌无声', proverb: '芒种忙忙栽，西瓜满园排', festival: '送花神·煮梅', heroDiet: '西瓜·番茄·杨梅·青梅' },
  '夏至': { phenology: '一候鹿角解，二候蝉始鸣，三候半夏生', proverb: '冬至饺子夏至面，新麦凉面配黄瓜', festival: '夏至凉面·祭地', heroDiet: '新麦面·西瓜·黄瓜·番茄' },
  '小暑': { phenology: '一候温风至，二候蟋蟀居宇，三候鹰始鸷', proverb: '小暑大暑，上蒸下煮，绿豆西瓜消暑渴', festival: '吃藕·食新', heroDiet: '西瓜·绿豆·毛豆·番茄·鲜藕' },
  '大暑': { phenology: '一候腐草为萤，二候土润溽暑，三候大雨时行', proverb: '大暑伏天，热在三伏，冬瓜排骨消暑毒', festival: '饮伏茶·晒伏姜', heroDiet: '冬瓜·西瓜·毛豆·苦瓜' },
  '立秋': { phenology: '一候凉风至，二候白露生，三候寒蝉鸣', proverb: '立秋啃秋瓜，贴秋膘防秋凉', festival: '贴秋膘·啃秋', heroDiet: '西瓜·甜玉米·毛豆·秋茄' },
  '处暑': { phenology: '一候鹰乃祭鸟，二候天地始肃，三候禾乃登', proverb: '处暑送暑气，秋梨润燥秋藕甜', festival: '吃鸭子·放河灯', heroDiet: '莲藕·酥梨·板栗·冬瓜' },
  '白露': { phenology: '一候鸿雁来，二候玄鸟归，三候群鸟养羞', proverb: '白露秋分夜，一夜凉一夜，甘薯白露正香甜', festival: '收清露·白露茶', heroDiet: '蜜薯·秋梨·鲜菱角·莲藕' },
  '秋分': { phenology: '一候雷始收声，二候蛰虫坯户，三候水始涸', proverb: '秋分秋风秋意浓，红薯芋艿大丰收', festival: '中国农民丰收节·吃秋菜', heroDiet: '红薯·芋头·鲜菱角·蜜梨' },
  '寒露': { phenology: '一候鸿雁来宾，二候雀入大水为蛤，三候菊有黄华', proverb: '寒露柿子红，萝卜青菜赛参茸', festival: '饮菊花酒·吃花糕', heroDiet: '鲜柿·沙窝萝卜·芋头·板栗' },
  '霜降': { phenology: '一候豺乃祭兽，二候草木黄落，三候蛰虫咸俯', proverb: '霜降吃丁柿，不会流鼻涕，羊肉炖萝卜暖脾胃', festival: '赏菊·吃柿子', heroDiet: '白萝卜·羊肉·蜜柿·红薯·老南瓜' },
  '立冬': { phenology: '一候水始冰，二候地始冻，三候雉入大水为蜃', proverb: '立冬补冬，补嘴空，北方水饺南方鸡鸭', festival: '立冬饺子·酿黄酒', heroDiet: '大白菜·沙窝萝卜·排骨·大葱' },
  '小雪': { phenology: '一候虹藏不见，二候天气上升地气下降，三候闭塞而成冬', proverb: '小雪腌菜，大雪腌肉，冬笋炒肉分外鲜', festival: '腌腊肉·品糍粑', heroDiet: '大白菜·冬笋·白萝卜·腊肉食材' },
  '大雪': { phenology: '一候鹖鴠不鸣，二候虎始交，三候荔挺出', proverb: '大雪半溶何所苦，羊肉温补好过冬', festival: '进补·赏雪', heroDiet: '冬笋·羊肉·芋头·大白菜' },
  '冬至': { phenology: '一候蚯蚓结，二候麋角解，三候水泉动', proverb: '冬至大如年，家家包汤圆饺子鲜', festival: '冬至饺子·九九消寒', heroDiet: '羊肉·包馅大葱·猪五花·白萝卜' },
  '小寒': { phenology: '一候雁北乡，二候鹊始巢，三候雉始雊', proverb: '小寒大寒，冻成一团，热气腾腾羊肉锅', festival: '吃腊八粥·补冬', heroDiet: '羊肉·冬笋·白萝卜·大白菜' },
  '大寒': { phenology: '一候鸡始乳，二候征鸟厉疾，三候水泽腹坚', proverb: '大寒到顶点，日后天渐暖，备年货迎新春', festival: '备年货·除旧布新', heroDiet: '年货时鲜·冬笋·羊肉·白菜' }
};

Page({
  behaviors: [skinBehavior],
  stopMaskTap: function () {},

  data: {
    skin: 'noon',
    loading: true,
    solarTerm: '--',
    termRange: '',
    inSeason: '',
    inSeasonProducts: [],
    weekdayText: '',
    week: [],
    termAdvice: [],
    plans: [],
    hasError: false,

    // 二十四节气七十二候物候拓展
    phenology: '',
    proverb: '',
    festival: '',
    heroDiet: '',

    // 当令生鲜分级矩阵
    hotSeasonList: [],
    freshSeasonList: [],
    clearanceList: [],
    activeMatrixTab: 'hot', // hot | fresh | clearance

    // 营销文案弹窗
    showMarketingModal: false,
    marketingCopyText: '',
  },

  onShow: function () {
    this.applySkin(app.resolveSkin());
    this.buildWeek();
    this.loadData();
  },

  onPullDownRefresh: function () {
    this.loadData().then(function () {
      wx.stopPullDownRefresh();
    }).catch(function () {
      wx.stopPullDownRefresh();
    });
  },

  loadData: function () {
    var self = this;
    this.setData({ loading: true, hasError: false });

    // 并行请求: 节气数据 + 天气预报
    return Promise.all([
      app.request({ url: '/env/solar-term', auth: false }).catch(function () { return null; }),
      // BUG-031：与 /env/today 保持一致传 city，否则后端按默认城市出预报
      app.request({ url: '/env/forecast?days=4&city=' + encodeURIComponent(app.getCity()) }).catch(function () { return null; }),
    ]).then(function (results) {
      var term = results[0];
      var forecast = results[1];

      // 节气数据
      if (term) {
        var sTerm = term.solar_term || '霜降';
        var pInfo = PENTADS[sTerm] || PENTADS['霜降'];

        // N7 F-06：当令矩阵取后端 /env/solar-term 真实下发的 in_season_product_list
        // （字符串数组），不再写死「98 分 / 备货系数 1.35x / 毛利 42%」等虚构指标；
        // 后端未下发过季/清仓清单，换季出清梯队如实留空。
        var realProducts = (Array.isArray(term.in_season_product_list) && term.in_season_product_list.length)
          ? term.in_season_product_list.map(function (n) {
              return typeof n === 'string' ? n : ((n && n.name) || String(n));
            })
          : String(pInfo.heroDiet || '').split('·').filter(function (x) { return !!x; });
        var mkSeasonItem = function (name, tag, advice, trend) {
          return { name: name, tag: tag, score: '—', advice: advice, priceTrend: trend,
            trendDir: 'flat', desc: '节令当令商品（来自节气接口真实列表），指标以实际经营记录为准' };
        };
        var hotList = realProducts.slice(0, 2).map(function (n) {
          return mkSeasonItem(n, '当令在售', '以实际库存为准', '以当日批发价为准');
        });
        var freshList = realProducts.slice(2, 4).map(function (n) {
          return mkSeasonItem(n, '当令在售', '暂无数据', '以当日批发价为准');
        });
        var clearanceList = [];

        self.setData({
          solarTerm: sTerm,
          termRange: term.term_range || '10.23 ~ 11.06',
          inSeason: term.in_season_products || pInfo.heroDiet,
          inSeasonProducts: Array.isArray(term.in_season_product_list) && term.in_season_product_list.length
            ? term.in_season_product_list
            : pInfo.heroDiet.split('·'),
          termAdvice: (term.advice || []).map(function (a) {
            return {
              label: a.label || '',
              icon: a.icon || 'leaf',
              tone: a.tone || 'info',
              text: a.text || '',
            };
          }),
          phenology: pInfo.phenology,
          proverb: pInfo.proverb,
          festival: pInfo.festival,
          heroDiet: pInfo.heroDiet,
          hotSeasonList: hotList,
          freshSeasonList: freshList,
          clearanceList: clearanceList
        });
      }

      // 天气预报 → plans
      var plans = [];
      if (forecast && Array.isArray(forecast) && forecast.length > 0) {
        plans = forecast.slice(0, 4).map(function (fc) {
          var dateRaw = String(fc.date || '').trim();
          var d = /^\d{4}-\d{2}-\d{2}$/.test(dateRaw) ? new Date(dateRaw.replace(/-/g, '/')) : new Date(dateRaw);
          var validDate = !isNaN(d.getTime());
          var dow = validDate ? d.getDay() : -1;
          var weekLabel = validDate ? ['日', '一', '二', '三', '四', '五', '六'][dow] : '—';
          var tempHigh = fc.temp_high;
          // 温度缺失/非数值时如实显示 '--'，不再按假 25° 生成「高温天」提示
          //（与 MOD-21 晨报 / MOD-08 盘点损益的去虚构口径一致）；提示只依赖
          // 降雨/周末等仍可靠的信号
          var hasTemp = tempHigh !== undefined && tempHigh !== null && tempHigh !== ''
            && isFinite(Number(tempHigh));
          var temp = hasTemp ? Math.round(Number(tempHigh)) : null;
          var isHot = hasTemp && temp >= 32;
          var weatherType = fc.weather_type || '晴';
          var rain = fc.rainfall_prob || 0;

          var tip = '';
          if (rain > 50) {
            tip = '降雨概率高，客流减少，叶菜减量 15%，多备耐储品。';
          } else if (isHot && (dow === 0 || dow === 6)) {
            tip = '周末高温，家庭采购旺，备足水果和叶菜，早市加人。';
          } else if (isHot) {
            tip = '高温天，午后叶菜易损，早市多摆、晚市清货。';
          } else if (dow === 0 || dow === 6) {
            tip = '周末家庭采购，按常规量上浮 20%，主推套餐组合。';
          } else if (!hasTemp) {
            tip = '当日温度数据缺失，按常规补货，主推根茎耐储类。';
          } else {
            tip = '平稳日，按常规补货，主推根茎耐储类。';
          }

          return {
            day: validDate ? d.getDate() : '--',
            week: validDate ? ('周' + weekLabel) : '—',
            weather: weatherType,
            temp: hasTemp ? (temp + '°') : '--',
            hot: isHot,
            tip: tip,
            rain: rain > 50,
          };
        });
      }

      var bothFailed = !term && !forecast;
      self.setData({ plans: plans, loading: false, hasError: bothFailed });
      if (bothFailed) {
        app.logError('calendar/loadData', '加载节气/天气数据失败', { silent: true });
        return null;
      }
      return results;
    }).catch(function (err) {
      self.setData({ loading: false, hasError: true });
      app.logError('calendar/loadData', (err && err.message) || '加载节气/天气数据失败', { silent: true });
      return null;
    });
  },

  buildWeek: function () {
    var now = new Date();
    var jsDay = now.getDay();
    var mondayOffset = (jsDay + 6) % 7;
    var monday = new Date(now);
    monday.setDate(now.getDate() - mondayOffset);
    var cells = [];
    for (var i = 0; i < 7; i++) {
      var d = new Date(monday);
      d.setDate(monday.getDate() + i);
      var isWeekend = (i === 5 || i === 6);
      var isToday = (d.getDate() === now.getDate() && d.getMonth() === now.getMonth() && d.getFullYear() === now.getFullYear());
      cells.push({
        d: WEEK_LABELS[i],
        tag: isWeekend ? '休' : '',
        today: isToday,
        hot: isWeekend,
      });
    }
    this.setData({
      week: cells,
      weekdayText: WEEK_NAMES[(jsDay + 6) % 7],
    });
  },

  switchMatrixTab: function (e) {
    var tab = e.currentTarget.dataset.tab;
    haptic.selection();
    this.setData({ activeMatrixTab: tab });
  },

  retry: function () {
    this.loadData();
  },

  // 顺时而食：社群文案生成器
  openMarketingModal: function () {
    haptic.selection();
    var term = this.data.solarTerm;
    var proverb = this.data.proverb;
    var diet = this.data.heroDiet;
    var merchant = (app.globalData && app.globalData.merchantName) || '千摊智脑示范生鲜摊';

    // N7 F-06：去掉「批批快检、农残阴性」等无真实快检汇总支撑的合规承诺，
    // 保留节气 / 当令等真实信息，改为中性、可核验的表述。
    var copyText = '🌾【' + merchant + ' · 顺时而食今日菜市微刊】\n' +
      '今日【' + term + '】节气，俗话说：“' + proverb + '”。\n' +
      '🌱 当令精选直采：' + diet + ' 已新鲜到摊！\n' +
      '🛒 欢迎街坊邻居微信订菜或到摊位选购，菜品以当日实际到摊为准，明码标价、缺斤短两即时赔。';

    this.setData({
      showMarketingModal: true,
      marketingCopyText: copyText
    });
  },

  closeMarketingModal: function () {
    this.setData({ showMarketingModal: false });
  },

  copyMarketingText: function () {
    var self = this;
    haptic.success();
    wx.setClipboardData({
      data: this.data.marketingCopyText,
      success: function () {
        wx.showToast({ title: '文案已复制', icon: 'success' });
        self.setData({ showMarketingModal: false });
      }
    });
  },

  // 一键生成采购清单并带入当令建议
  addToPurchase: function () {
    haptic.selection();
    var products = Array.isArray(this.data.inSeasonProducts) && this.data.inSeasonProducts.length
      ? this.data.inSeasonProducts.slice()
      : (this.data.inSeason || '').split('·').filter(Boolean);
    if (!products.length) { wx.showToast({ title: '暂无当令商品', icon: 'none' }); return; }

    var draftKey = storage.purchaseDraftKey(app.getMerchantId());
    var draft = wx.getStorageSync(draftKey) || [];
    var added = 0;
    products.forEach(function (product) {
      var productId = product && typeof product === 'object' ? (product.product_id || product.sku_id || '') : '';
      var name = String(product && typeof product === 'object' ? (product.name || '') : product).trim();
      if (!name) return;
      var normalizedName = name.replace(/\s+/g, '').toLowerCase();
      var exists = draft.some(function (d) {
        if (productId && (d.product_id === productId || d.sku_id === productId)) return true;
        return String(d.name || '').replace(/\s+/g, '').toLowerCase() === normalizedName;
      });
      if (!exists) {
        draft.push({ name: name, product_id: productId || undefined, qty: 15, unit: '斤', from: '节气物候经营建议', is_suggestion: true });
        added++;
      }
    });

    wx.setStorageSync(draftKey, draft);
    haptic.success();
    ui.confirm({
      title: '时令备货建议',
      content: added > 0
        ? '已将 ' + added + ' 个【' + this.data.solarTerm + '】当令爆款加入采购清单（默认推荐基准量 15斤）。'
        : '该节气【' + this.data.solarTerm + '】当令商品已在采购清单中，是否前往查看？',
      confirmText: '去查看', cancelText: '稍后'
    }).then(function (ok) {
      if (!ok) return;
      wx.navigateTo({ url: '/pages/purchase/purchase' });
    });
  },

  addSeasonalToPurchase: function (e) {
    return this.addToPurchase(e);
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },
});
