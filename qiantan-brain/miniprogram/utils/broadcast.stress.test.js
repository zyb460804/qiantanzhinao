/**
 * broadcast.stress.test.js
 * Adversarial stress harness for Audio Mutex Queue & Multi-Tier Fallback (Feature 2)
 */

const { describe, it, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert');

const TTS = require('./tts');
const haptic = require('./haptic');
const storage = require('./storage');

function loadFreshBroadcast() {
  delete require.cache[require.resolve('./broadcast')];
  return require('./broadcast');
}

describe('broadcast adversarial stress · concurrent blast & priority mutex', () => {
  let originalSetTimeout;
  let originalSpeak;
  let originalIsAvailable;
  let originalVibrate;

  beforeEach(() => {
    originalSetTimeout = global.setTimeout;
    originalSpeak = TTS.speak;
    originalIsAvailable = TTS.isAvailable;

    // Mock wx global storage and vibration
    const store = {};
    global.wx = {
      getStorageSync: (k) => store[k],
      setStorageSync: (k, v) => { store[k] = v; },
      vibrateShort: () => {},
    };
  });

  afterEach(() => {
    global.setTimeout = originalSetTimeout;
    TTS.speak = originalSpeak;
    TTS.isAvailable = originalIsAvailable;
  });

  it('handles concurrent blast of 50 mixed-priority calls with strict preemption and no leak', async () => {
    // Accelerate timer: 350ms throttle delay executes in 1ms
    global.setTimeout = (fn, ms) => originalSetTimeout(fn, 1);

    const spokenHistory = [];
    TTS.isAvailable = () => true;
    // 显式放行门：首条播报的 speak promise 挂起，由测试在 blast 入队完成后手动
    // resolve —— 用确定性信号占住 _isPlaying 锁，替代「0ms 定时器先于 2ms
    // speak resolve」的时序假设（Windows 计时器精度 ~15ms，调度抖动下该假设
    // 曾以 ~10% 概率翻转：锁提前释放时 blast 首个 announceBriefing 会被同步
    // drain 占住队首，优先级排序断言偶红）。测试与调度器不再竞速。
    let releaseInitialSpeak;
    const initialSpeakGate = new Promise((resolve) => { releaseInitialSpeak = resolve; });
    TTS.speak = (text) => {
      spokenHistory.push({
        text: text,
        time: Date.now(),
      });
      if (text.includes('初始早报')) return initialSpeakGate;
      // Simulate small speech processing duration
      return new Promise((resolve) => originalSetTimeout(() => resolve(true), 2));
    };

    const broadcast = loadFreshBroadcast();
    broadcast.setAudioEnabled(true);

    const visualEvents = [];
    const unsubscribe = broadcast.onBroadcast((evt) => {
      visualEvents.push(evt);
    });

    // 1. Initial call: 1 DAILY_BRIEFING (priority 3) starts playback immediately
    //    （speak 被门挂起 —— _isPlaying 锁被确定性持有）
    const initialPromise = broadcast.announceBriefing('初始早报：开市准备就绪');

    // 2. Blast remaining 49 calls concurrently in an intentionally inverted / interleaved order:
    //    - 15 PAYMENT_RECEIVED (priority 1)
    //    - 15 TARGET_ACHIEVED (priority 2)
    //    - 10 CUSTOMER_ORDER (priority 2)
    //    - 9 DAILY_BRIEFING (priority 3)
    const blastPromises = [];

    // Flood with low priority first
    for (let i = 0; i < 9; i++) {
      blastPromises.push(broadcast.announceBriefing(`暮市早报 #${i + 1}`));
    }
    // Flood with medium priority
    for (let i = 0; i < 15; i++) {
      blastPromises.push(broadcast.announceTarget(1000 + i * 100));
    }
    for (let i = 0; i < 10; i++) {
      blastPromises.push(broadcast.announceOrder({ orderId: `O-${i}` }));
    }
    // Flood with high priority last
    for (let i = 0; i < 15; i++) {
      blastPromises.push(broadcast.announcePayment(10 + i * 5));
    }

    assert.strictEqual(blastPromises.length, 49);

    // 放行首条播报：此刻 49 项已全部入队并按优先级排序完成，
    // drain 链从严格有序队列取项 —— 断言与调度时序解耦
    releaseInitialSpeak(true);

    // Wait for all 50 calls to completely resolve
    const allResults = await Promise.all([initialPromise, ...blastPromises]);

    unsubscribe();

    // 1. Verification of completion
    assert.strictEqual(allResults.length, 50, 'All 50 calls must resolve');
    assert.strictEqual(spokenHistory.length, 50, 'All 50 calls must have been spoken');
    assert.strictEqual(visualEvents.length, 50, 'All 50 visual callbacks must have triggered');

    // 2. Verification of strict priority preemption
    // Item 0: Initial low-priority call that was already active
    assert.ok(
      spokenHistory[0].text.includes('初始早报'),
      'Item 0 must be the initial briefing that started before the blast'
    );

    // Items 1 through 15: ALL 15 items MUST be Priority 1 (PAYMENT_RECEIVED: "本店收款...元")
    for (let i = 1; i <= 15; i++) {
      assert.ok(
        spokenHistory[i].text.includes('本店收款'),
        `Item ${i} must be Priority 1 (PAYMENT_RECEIVED), but was: "${spokenHistory[i].text}"`
      );
    }

    // Items 16 through 40 (25 items): ALL 25 items MUST be Priority 2 (TARGET_ACHIEVED or CUSTOMER_ORDER)
    for (let i = 16; i <= 40; i++) {
      const isTarget = spokenHistory[i].text.includes('达成经营目标');
      const isOrder = spokenHistory[i].text.includes('顾客自助点单');
      assert.ok(
        isTarget || isOrder,
        `Item ${i} must be Priority 2, but was: "${spokenHistory[i].text}"`
      );
    }

    // Items 41 through 49 (9 items): ALL remaining 9 items MUST be Priority 3 (DAILY_BRIEFING)
    for (let i = 41; i < 50; i++) {
      assert.ok(
        spokenHistory[i].text.includes('暮市早报'),
        `Item ${i} must be Priority 3 (DAILY_BRIEFING), but was: "${spokenHistory[i].text}"`
      );
    }

    // 3. Verification of no memory leak / lock:
    // Fire one more call after queue drain to verify engine is idle and immediately available
    const followUp = await broadcast.announcePayment(88.8);
    assert.strictEqual(followUp.spoken, true);
    assert.strictEqual(followUp.text, '本店收款88.8元');
  });

  it('demonstrates dynamic mid-stream preemption when high priority arrives during low priority stream', async () => {
    global.setTimeout = (fn, ms) => originalSetTimeout(fn, 1);

    const spokenHistory = [];
    TTS.isAvailable = () => true;
    // 显式放行门（同上一用例）：p1 的 speak promise 挂起占住 _isPlaying 锁，
    // 消除「1ms 定时器先于 5ms p1 resolve」的桶序假设
    let releaseP1Speak;
    const p1SpeakGate = new Promise((resolve) => { releaseP1Speak = resolve; });
    TTS.speak = (text) => {
      spokenHistory.push(text);
      if (text === '低优先级消息 1') return p1SpeakGate;
      return new Promise((resolve) => originalSetTimeout(() => resolve(true), 5));
    };

    const broadcast = loadFreshBroadcast();
    broadcast.setAudioEnabled(true);

    // Enqueue 3 low priority briefings（p1 播报被门挂起，锁确定性持有）
    const p1 = broadcast.announceBriefing('低优先级消息 1');
    const p2 = broadcast.announceBriefing('低优先级消息 2');
    const p3 = broadcast.announceBriefing('低优先级消息 3');

    // p1 仍在播放（持锁）——突发高优先级到队
    const urgentPayment = broadcast.announcePayment(99.0);

    // 放行 p1 → drain 按优先级抢占：urgent 先于 p2/p3
    releaseP1Speak(true);

    await Promise.all([p1, p2, p3, urgentPayment]);

    assert.strictEqual(spokenHistory.length, 4);
    assert.strictEqual(spokenHistory[0], '低优先级消息 1');
    assert.strictEqual(spokenHistory[1], '本店收款99元', 'Urgent payment must preempt messages 2 and 3');
    assert.strictEqual(spokenHistory[2], '低优先级消息 2');
    assert.strictEqual(spokenHistory[3], '低优先级消息 3');
  });
});

describe('broadcast adversarial stress · fallback resilience', () => {
  let originalSetTimeout;
  let originalSpeak;
  let originalIsAvailable;

  beforeEach(() => {
    originalSetTimeout = global.setTimeout;
    originalSpeak = TTS.speak;
    originalIsAvailable = TTS.isAvailable;
    const store = {};
    global.wx = {
      getStorageSync: (k) => store[k],
      setStorageSync: (k, v) => { store[k] = v; },
      vibrateShort: () => {},
    };
  });

  afterEach(() => {
    global.setTimeout = originalSetTimeout;
    TTS.speak = originalSpeak;
    TTS.isAvailable = originalIsAvailable;
  });

  it('recovers gracefully under total TTS failure (error injection) across 50 calls', async () => {
    global.setTimeout = (fn, ms) => originalSetTimeout(fn, 1);

    // Force TTS failure on every call
    TTS.isAvailable = () => true;
    let ttsCallCount = 0;
    TTS.speak = () => {
      ttsCallCount++;
      return Promise.reject(new Error('TTS_CRASH_OR_NETWORK_TIMEOUT'));
    };

    let vibrateCount = 0;
    global.wx.vibrateShort = () => { vibrateCount++; };

    const broadcast = loadFreshBroadcast();
    broadcast.setAudioEnabled(true);

    const visualEvents = [];
    broadcast.onBroadcast((evt) => {
      visualEvents.push(evt);
    });

    const calls = [];
    for (let i = 0; i < 50; i++) {
      if (i % 3 === 0) {
        calls.push(broadcast.announcePayment(10 + i));
      } else if (i % 3 === 1) {
        calls.push(broadcast.announceTarget(500 + i * 10));
      } else {
        calls.push(broadcast.announceBriefing(`简报 #${i}`));
      }
    }

    const results = await Promise.all(calls);

    assert.strictEqual(results.length, 50);
    assert.strictEqual(ttsCallCount, 50, 'All 50 calls attempted TTS');
    assert.strictEqual(visualEvents.length, 50, 'Level 3 visual banner executed for all 50');
    assert.strictEqual(vibrateCount, 50, 'Level 2 haptic vibration executed for all 50');

    for (const res of results) {
      assert.strictEqual(res.spoken, false, 'Spoken must be false on TTS failure');
      assert.strictEqual(res.vibrated, true, 'Vibrated must be true via haptic fallback');
      assert.ok(typeof res.text === 'string' && res.text.length > 0, 'Text must be formatted');
    }
  });

  it('executes reliably in headless environment (TTS unavailable) without exceptions', async () => {
    TTS.isAvailable = () => false;

    let vibrateCount = 0;
    global.wx.vibrateShort = () => { vibrateCount++; };

    const broadcast = loadFreshBroadcast();
    broadcast.setAudioEnabled(true);

    const visualEvents = [];
    broadcast.onBroadcast((evt) => {
      visualEvents.push(evt);
    });

    const calls = [];
    for (let i = 0; i < 50; i++) {
      calls.push(broadcast.announcePayment(20.5 + i));
    }

    const results = await Promise.all(calls);

    assert.strictEqual(results.length, 50);
    assert.strictEqual(visualEvents.length, 50);
    assert.strictEqual(vibrateCount, 50);

    for (const res of results) {
      assert.strictEqual(res.spoken, false);
      assert.strictEqual(res.vibrated, true);
    }
  });

  it('executes reliably when audio is explicitly toggled off by vendor', async () => {
    TTS.isAvailable = () => true;
    let ttsCalled = false;
    TTS.speak = () => {
      ttsCalled = true;
      return Promise.resolve(true);
    };

    let vibrateCount = 0;
    global.wx.vibrateShort = () => { vibrateCount++; };

    const broadcast = loadFreshBroadcast();
    broadcast.setAudioEnabled(false);
    assert.strictEqual(broadcast.isAudioEnabled(), false);

    const res = await broadcast.announcePayment(55.0);

    assert.strictEqual(ttsCalled, false, 'TTS must NOT be called when audio toggle is disabled');
    assert.strictEqual(res.spoken, false);
    assert.strictEqual(res.vibrated, true, 'Haptic feedback must still operate');
    assert.strictEqual(vibrateCount, 1);
  });

  it('handles adversarial malformed payloads without unhandled exceptions', async () => {
    TTS.isAvailable = () => false;
    const broadcast = loadFreshBroadcast();

    const malformedCases = [
      () => broadcast.announcePayment(null),
      () => broadcast.announcePayment(undefined),
      () => broadcast.announcePayment(-100),
      () => broadcast.announcePayment('invalid_number'),
      () => broadcast.announcePayment(NaN),
      () => broadcast.announcePayment(Infinity),
      () => broadcast.announceTarget(null),
      () => broadcast.announceTarget(undefined),
      () => broadcast.announceOrder(null),
      () => broadcast.announceBriefing(null),
      () => broadcast.broadcast(null, null, null),
      () => broadcast.broadcast('UNKNOWN_EVENT_TYPE', { amount: 10, text: 'custom' }),
    ];

    for (const fn of malformedCases) {
      await assert.doesNotReject(async () => {
        const res = await fn();
        assert.ok(res !== null && typeof res === 'object');
      });
    }
  });

  it('safely manages high-volume listener subscriptions without leaking', async () => {
    TTS.isAvailable = () => false;
    const broadcast = loadFreshBroadcast();

    const unsubscribers = [];
    let receivedCount = 0;

    // Register 100 listeners
    for (let i = 0; i < 100; i++) {
      unsubscribers.push(
        broadcast.onBroadcast(() => {
          receivedCount++;
        })
      );
    }

    // Fire 1 event -> 100 listeners receive it
    await broadcast.announcePayment(10);
    assert.strictEqual(receivedCount, 100);

    // Unsubscribe all 100 listeners
    for (const unbind of unsubscribers) {
      unbind();
    }

    // Fire another event -> 0 listeners should receive it
    await broadcast.announcePayment(20);
    assert.strictEqual(receivedCount, 100, 'Unsubscribed listeners must not receive events');
  });

  it('isolates faulty listeners that throw exceptions without aborting broadcast', async () => {
    TTS.isAvailable = () => false;
    const broadcast = loadFreshBroadcast();

    let healthyListenerCalled = false;

    // Bad listener throws an error
    broadcast.onBroadcast(() => {
      throw new Error('Exploding listener');
    });

    // Good listener
    broadcast.onBroadcast(() => {
      healthyListenerCalled = true;
    });

    // Broadcast should succeed and healthy listener should still run
    const res = await broadcast.announcePayment(33.0, () => {
      throw new Error('Exploding onVisual callback');
    });

    assert.strictEqual(res.text, '本店收款33元');
    assert.strictEqual(healthyListenerCalled, true, 'Healthy listener must still execute');
  });
});
