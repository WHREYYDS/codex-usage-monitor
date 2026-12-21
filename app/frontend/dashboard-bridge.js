'use strict';

function request(path, params = {}, body = null, signal) {
  if (signal?.aborted) return Promise.reject(signal.reason);
  const query = new URLSearchParams(params).toString();
  return new Promise((resolve, reject) => {
    const id = ++requestId;
    const cleanup = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
    };
    const fail = (error) => {
      if (!pending.delete(id)) return;
      cleanup();
      reject(error);
      if (body == null) bridge.cancel?.(id);
    };
    const abort = () => fail(signal.reason);
    const completion = path === '/dashboard' && params.complete === 'true';
    const timer = setTimeout(() => fail(new Error(completion ? '完整汇总读取超时。' : '查询超时，可点击「刷新」重试。')),
      completion ? 62000 : 10000);
    pending.set(id, {resolve, reject, cleanup});
    signal?.addEventListener('abort', abort, {once: true});
    try {
      bridge.request(id, `${path}${query ? '?' + query : ''}`, body == null ? '' : JSON.stringify(body));
    } catch (error) {
      fail(error);
    }
  });
}

function receive(id, text) {
  if (!pending.has(id)) return;
  const {resolve, reject, cleanup} = pending.get(id);
  pending.delete(id);
  cleanup();
  try {
    const {status, data} = JSON.parse(text);
    if (status >= 200 && status < 300) resolve(data);
    else reject(Object.assign(new Error(status === 429 || status === 503 ? '后端达到资源上限，请稍后刷新。' :
      data?.error?.message || data?.error?.code || '监控后端不可达。'), {status}));
  } catch (error) {
    reject(error);
  }
}

function cache(data) {
  const c = data._cache;
  return c ? details('查询诊断', `${c.hit ? '预设缓存命中' : c.stored ? '重新计算并缓存' : '现场计算'} · ${time(c.computed_at)}`) : null;
}
