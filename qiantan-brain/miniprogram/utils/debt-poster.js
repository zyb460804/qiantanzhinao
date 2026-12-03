/**
 * 熟客催款对账小票海报生成引擎 — utils/debt-poster.js
 *
 * 核心特性：
 *   1. 纯前端离线合成规范的「催款账单小票海报」布局描述与 Canvas 2D 绘图指令。
 *   2. 符合「鲜 · 晨光菜市 v5.0」设计系统签名元素：
 *      - 顶端菜场摊位灯箱
 *      - 小票撕边卡折痕 (Dashed Tear Line)
 *      - 醒目的「待结清」红印章 (Red Stamp) 与金额宋体数字排版
 *      - 离线生成的顾客端核销还款小程序二维码 (复用 qr-poster 二值矩阵算法)
 *   3. 零网络依赖，支持一键保存到本地相册或通过微信分享卡片定向发送。
 */

var qrPoster = require('./qr-poster');

/**
 * 构建催款小票海报的结构化绘图指令对象
 * @param {Object} options 催款信息
 * @returns {Object} 包含尺寸、图层、文本、二维码矩阵和颜色
 */
function buildDebtPosterSpec(options) {
  var opt = options || {};
  var width = 640;
  var height = 920;

  var customerName = String(opt.customerName || '熟客').trim().slice(0, 12);
  var stallName = String(opt.stallName || '千摊生鲜摊').trim().slice(0, 16);
  var amount = Number(opt.amount || 0);
  var amountText = '¥' + amount.toFixed(2);
  var dueDate = opt.dueDate || '月底前';
  var dateStr = opt.dateStr || '2026-11-16';
  var remark = opt.remark || '生鲜小本经营，还望海涵并抽空结清';

  // 二维码内容：跳转至催款核销落地页
  var qrPayload = 'https://qiantan.app/debt?name=' + encodeURIComponent(customerName) + '&amt=' + amount.toFixed(2);
  var qrMatrix = qrPoster.createQrMatrix(qrPayload, 2);

  return {
    width: width,
    height: height,
    canvas: {
      width: width,
      height: height,
      background: '#EEF1EB' // --canvas 棚影灰绿画布（v6）
    },
    ticket: {
      x: 36,
      y: 40,
      width: 568,
      height: 840,
      background: '#FFFFFF',
      borderRadius: 24,
      borderColor: '#E2E6DF'
    },
    header: {
      stallName: stallName,
      subTitle: '熟客对账与结清明细单',
      date: dateStr
    },
    debtInfo: {
      label: '应结清款项',
      customerName: customerName,
      amountText: amountText,
      amount: amount,
      dueDate: '约定结算时间: ' + dueDate
    },
    stamp: {
      text: '待结清',
      color: '#CB3122', // --tomato 价签红
      angle: -12
    },
    qrCode: {
      matrix: qrMatrix,
      size: 160,
      label: '扫码直接核销账单 / 微信转账'
    },
    remark: remark,
    colors: {
      primary: '#1B7A44',
      ink: '#17201A',
      muted: '#5E6862',
      danger: '#CB3122',
      paper: '#FFFFFF'
    }
  };
}

/**
 * 格式化催款友好分享文案（支持位置参数或配置对象）
 */
function formatDebtShareMessage(customerNameOrOpts, amount, stallName) {
  var name = customerNameOrOpts;
  var amtVal = amount;
  var stallVal = stallName;
  if (customerNameOrOpts && typeof customerNameOrOpts === 'object') {
    name = customerNameOrOpts.customerName || customerNameOrOpts.name;
    amtVal = customerNameOrOpts.amount != null ? customerNameOrOpts.amount : customerNameOrOpts.balance;
    stallVal = customerNameOrOpts.stallName;
  }
  var cleanName = String(name || '老朋友').trim();
  var amt = (Number(amtVal) || 0).toFixed(2);
  var stall = String(stallVal || '千摊摊位').trim();
  return '【' + stall + ' · 账单温馨提醒】\n' +
         '您好 ' + cleanName + '，您当前在摊位有 ¥' + amt + ' 货款待结清。\n' +
         '生鲜微利经营，还望空闲时微信核销。祝您生活愉快！';
}

/**
 * 熟客微信对账单明细合成（Phase 3 · Round 10）
 * @param {Object} options
 * @returns {string}
 */
function formatCustomerStatementText(options) {
  var opt = options || {};
  var customerName = String(opt.customerName || '熟客').trim();
  var stallName = String(opt.stallName || '千摊生鲜摊').trim();
  var balance = Number(opt.balance != null ? opt.balance : 0) || 0;
  var totalCharge = Number(opt.totalCharge != null ? opt.totalCharge : balance) || 0;
  var totalRepay = Number(opt.totalRepay != null ? opt.totalRepay : 0) || 0;
  var records = Array.isArray(opt.items) ? opt.items : (Array.isArray(opt.records) ? opt.records : []);

  var lines = [];
  lines.push('【' + stallName + ' · 熟客往来对账单】');
  lines.push('客户：' + customerName);
  lines.push('------------------------');
  lines.push('累计赊账：¥' + totalCharge.toFixed(2));
  lines.push('累计回款：¥' + totalRepay.toFixed(2));
  lines.push('当前待结：¥' + balance.toFixed(2));

  if (records.length > 0) {
    lines.push('------------------------');
    lines.push('最近往来明细（前 ' + Math.min(records.length, 8) + ' 笔）：');
    records.slice(0, 8).forEach(function (r, idx) {
      var isRepay = r.direction === 'repay';
      var tag = isRepay ? '[回款]' : '[赊账]';
      var sign = isRepay ? '-' : '+';
      var amt = (Number(r.amount) || 0).toFixed(2);
      var timeText = r.created_at_text || r.created_at || '';
      var noteText = r.note ? (' (' + r.note + ')') : '';
      lines.push((idx + 1) + '. ' + tag + ' ' + sign + '¥' + amt + (timeText ? ' · ' + timeText : '') + noteText);
    });
  }

  lines.push('------------------------');
  lines.push('核对无误后可随时微信转账结清，多谢老主顾照顾生意！');
  return lines.join('\n');
}

/**
 * 熟客账龄与授信健康度评估（Phase 3 · Round 10）
 * @param {Object} params
 * @returns {Object}
 */
function evaluateDebtHealth(params) {
  var p = params || {};
  var balance = Math.max(0, Number(p.balance) || 0);
  var limit = p.creditLimit != null && p.creditLimit !== '' ? Number(p.creditLimit) : null;
  var overdueDays = Math.max(0, Number(p.overdueDays) || 0);
  var isOverdue = !!p.isOverdue || overdueDays > 30;
  var isBlocked = !!p.isBlocked;

  var utilizationPct = (limit != null && isFinite(limit) && limit > 0)
    ? Math.round((balance / limit) * 100)
    : 0;

  if (isBlocked) {
    return {
      level: 'blocked',
      label: '已停赊',
      utilizationPct: utilizationPct,
      advice: '该客户已暂停赊账权限，建议结清历史欠款后再恢复'
    };
  }
  if (balance <= 0) {
    return {
      level: 'healthy',
      label: '已结清',
      utilizationPct: 0,
      advice: '往来账目已结清，信用良好'
    };
  }
  if (isOverdue) {
    return {
      level: 'high_risk',
      label: '逾期高危',
      utilizationPct: utilizationPct,
      advice: '账期已逾期' + (overdueDays > 0 ? ' ' + overdueDays + ' 天' : '') + '，建议发送微信对账单优先催收'
    };
  }
  if (limit != null && isFinite(limit) && limit > 0 && balance > limit) {
    return {
      level: 'over_limit',
      label: '超授信额度',
      utilizationPct: utilizationPct,
      advice: '当前欠款已超授信额度（' + utilizationPct + '%），建议先回款部分再记新账'
    };
  }
  if (overdueDays > 7 || utilizationPct >= 80) {
    return {
      level: 'follow_up',
      label: '需跟进',
      utilizationPct: utilizationPct,
      advice: '建议近期顺路提醒或发送月末抹零话术温和回款'
    };
  }
  return {
    level: 'healthy',
    label: '周转正常',
    utilizationPct: utilizationPct,
    advice: '账期与额度均在健康范围内'
  };
}

module.exports = {
  buildDebtPosterSpec: buildDebtPosterSpec,
  formatDebtShareMessage: formatDebtShareMessage,
  formatCustomerStatementText: formatCustomerStatementText,
  evaluateDebtHealth: evaluateDebtHealth
};
