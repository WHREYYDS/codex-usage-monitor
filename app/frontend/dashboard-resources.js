'use strict';

async function resourcesView(read) {
  const storage = await read('/storage');
  const notice = el('small');
  const clear = button('清除派生查询缓存', async () => {
    clear.disabled = true;
    try {
      await request('/cache/clear', {}, {});
      notice.textContent = '派生缓存已清除；历史账本保留。';
    } catch (error) {
      notice.textContent = shortText(error.message, 300);
    } finally {
      clear.disabled = false;
    }
  });
  return [panel('本地存储', el('div', [
    tile('派生查询缓存', integer(storage.query_cache.entries), bytes(storage.query_cache.payload_bytes)),
    tile('长期关键区间', integer(storage.speed_history.interval_summaries)),
  ], 'tiles'), el('div', [clear, notice], 'inline'))];
}

function settingsView() {
  const actions = [
    ['diagnostics', '采集与连接', '本地账本与采集状态'],
    ['pricing', '计价依据', '随包参考价卡与覆盖情况'],
    ['resources', '本地存储', '数据库与派生缓存维护'],
    ['routing', '路由异常', '按申请型号与上游证据核对'],
    ['assignment', '项目归属', '查看并处理待决定的项目移动'],
  ];
  return [el('h2', '设置与诊断'), el('div', actions.map(([key, title, note]) => {
    const action = navButton(key, title);
    action.append(el('small', note));
    return action;
  }), 'settings-grid')];
}

async function diagnosticsView(read) {
  const health=await read('/health'); const [label,warn]=collectorStatus(health);
  return [panel('本地采集',tile('版本',health.version),el('p',label,warn?'warn':'meta'),el('p','仅索引本机用量日志，不读取在线账户或客户端进程状态。'))];
}
async function priceView(read) {
  const status = await read('/pricing/status');
  return [panel('计价依据', el('p', '本桌面版使用随包参考价卡，不更新网络报价。美元参考与实际额度分开核对。'),
    el('pre', pricingStatusText(status) || '暂无参考价卡。'))];
}

async function assignmentView(read) {
  installProjects(await read('/projects'));
  return [assignment(pendingChanges) ?? panel('项目归属', el('p', '暂无待决定的项目移动。', 'meta'))];
}
