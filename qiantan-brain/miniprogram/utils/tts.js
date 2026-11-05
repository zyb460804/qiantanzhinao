/**
 * 语音播报（可选能力）— 文本转语音播报封装。
 *
 * 依赖「微信同声传译」插件（provider wx069ba97219f66d99，官方免费）做 TTS。
 * 插件必须在小程序后台添加并 app.json 声明后才能使用：本模块不做任何
 * app.json/后台配置改动，运行时探测 —— 未配置时 isAvailable() 返回 false，
 * 调用方（语音页问经营答案卡）据此隐藏「播报」入口，功能整体优雅降级，
 * 不影响任何既有链路。
 *
 * 与工程先例一致（index 页 MOD-53：移除无 TTS 实现的伪装「点击朗读」），
 * 这里只封装真实可用的播报：插件可用 → textToSpeech 取 mp3 →
 * InnerAudioContext 播放；全程 try-catch，任何失败以 reject 交付调用方提示。
 */

// 「微信同声传译」插件 provider（微信官方，TTS 每次调用 content 上限 150 字）
var WECHAT_SI_PROVIDER = 'wx069ba97219f66d99';
var MAX_SPEECH_CHARS = 150;

var _plugin = null;
var _probed = false;
var _audio = null;

/**
 * 运行时探测插件是否可用（未在后台添加/未声明 app.json 时 requirePlugin 抛错）。
 * 探测结果缓存；旧基础库无 wx.requirePlugin 时按不可用处理。
 */
function isAvailable() {
  if (_probed) return !!_plugin;
  _probed = true;
  try {
    if (typeof wx.requirePlugin !== 'function') return false;
    _plugin = wx.requirePlugin(WECHAT_SI_PROVIDER);
  } catch (e) {
    _plugin = null;
  }
  return !!_plugin;
}

/**
 * 播报一段文本。返回 Promise：resolve=已开始播放；reject=插件不可用/转写失败。
 * 超长文本按插件上限截断（答案卡场景播「研判+策略」摘要在 150 字内即可）。
 */
function speak(text) {
  return new Promise(function (resolve, reject) {
    if (!isAvailable()) { reject(new Error('tts_unavailable')); return; }
    var content = String(text || '').trim().slice(0, MAX_SPEECH_CHARS);
    if (!content) { reject(new Error('tts_empty')); return; }
    _plugin.textToSpeech({
      lang: 'zh_CN',
      tts: true,
      content: content,
      success: function (res) {
        if (!res || !res.filename) { reject(new Error('tts_no_audio')); return; }
        try {
          // 复用同一播放器：先停上一次，避免连播叠音
          if (!_audio) _audio = wx.createInnerAudioContext();
          _audio.stop();
          _audio.src = res.filename;
          _audio.play();
          resolve(true);
        } catch (e) {
          reject(e);
        }
      },
      fail: function (err) { reject(err || new Error('tts_fail')); },
    });
  });
}

module.exports = {
  isAvailable: isAvailable,
  speak: speak,
};
