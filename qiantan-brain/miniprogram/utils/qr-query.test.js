const { describe, it } = require('node:test');
const assert = require('node:assert');
const qrQuery = require('./qr-query');

describe('parseScanQuery（扫普通链接二维码的 q 解析）', () => {
  it('解码整条 URL 后取 ? 子串，取到 code', () => {
    // 微信约定：q = encodeURIComponent(完整 URL)
    const q = encodeURIComponent('https://host.example/c?code=abc123def456');
    assert.equal(qrQuery.parseScanQuery(q).code, 'abc123def456');
  });

  it('URL 未整体编码（直接传明文 URL）也能取到 code', () => {
    assert.equal(qrQuery.parseScanQuery('https://host.example/c?code=abc123').code, 'abc123');
  });

  it('query 值本身带编码时按对解码', () => {
    const q = encodeURIComponent('https://host.example/trace?code=AB%2B12');
    assert.equal(qrQuery.parseScanQuery(q).code, 'AB+12');
  });

  it('多参数均能解析', () => {
    const q = encodeURIComponent('https://host.example/c?code=abc&x=1');
    const params = qrQuery.parseScanQuery(q);
    assert.equal(params.code, 'abc');
    assert.equal(params.x, '1');
  });

  it('无 ? 时按传入即 query 串处理（兼容旧行为）', () => {
    assert.equal(qrQuery.parseScanQuery('code=abc').code, 'abc');
  });

  it('空 / 缺参 / 畸形编码不抛错', () => {
    assert.deepEqual(qrQuery.parseScanQuery(''), {});
    assert.deepEqual(qrQuery.parseScanQuery(undefined), {});
    assert.deepEqual(qrQuery.parseScanQuery('%'), {});
    assert.equal(qrQuery.parseScanQuery('https%3A%2F%2Fhost%2Fc').code, undefined);
  });
});
