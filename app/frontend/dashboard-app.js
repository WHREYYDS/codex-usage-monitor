'use strict';

function formState(form) {
  return Object.fromEntries([...form.elements].filter((field) => field.name).map((field) =>
    [field.name, field.type === 'checkbox' ? field.checked : field.value]));
}

function persistViewState() {
  if (!bridge?.saveState || validateRestoredScope) return;
  bridge.saveState(JSON.stringify({
    version: 1, appliedProject, tab, period, filtersOpen, showQuotaDetails, group, agentGroup, drilledChild, active, speedActive, pages, routingStatus, quotaGroup, quotaWindow, quotaPeriod,
    filters: {...formState(filters), thread_id: draftChat},
    speedFilters: {...formState(speedFilters), thread_id: speedDraftChat},
  }));
}

function restoreViewState(text) {
  let state;
  try { state = JSON.parse(text); } catch { return false; }
  const tabs = ['usage', 'groups', 'settings', 'diagnostics', 'pricing', 'assignment', 'agents', 'routing', 'turn-throughput', 'response-throughput', 'account', 'resources'];
  if (state?.version !== 1 || !tabs.includes(state.tab)) return false;
  const fill = (form, values) => {
    for (const [name, value] of Object.entries(values ?? {})) {
      const field = form.elements[name];
      if (!field) continue;
      if (field.type === 'checkbox') field.checked = Boolean(value);
      else {
        if (field.tagName === 'SELECT' && ![...field.options].some((item) => item.value === value)) {
          field.add(option(value, value));
        }
        field.value = value;
      }
    }
  };
  fill(filters, state.filters);
  fill(speedFilters, state.speedFilters);
  updateRangePrecision(filters);
  updateRangePrecision(speedFilters);
  tab = state.tab;
  group = state.group ?? 'day';
  agentGroup = state.agentGroup ?? 'thread';
  active = state.active ?? {};
  appliedProject = active.project_id && state.appliedProject?.id === active.project_id ? state.appliedProject : null;
  period = Object.hasOwn(periods, state.period) ? state.period : active.from || active.to ? 'custom' : 'today';
  if (!state.filters?.period) filters.elements.period.value = period;
  filtersOpen = Boolean(state.filtersOpen);
  showQuotaDetails = Boolean(state.showQuotaDetails);
  drilledChild = state.drilledChild ?? null;
  speedActive = state.speedActive ?? {};
  pages = state.pages ?? {};
  delete pages.samples;
  draftChat = state.filters?.thread_id ?? '';
  speedDraftChat = state.speedFilters?.thread_id ?? '';
  routingStatus = state.routingStatus ?? '';
  quotaGroup = state.quotaGroup ?? 'thread';
  quotaWindow = state.quotaWindow;
  quotaPeriod = state.quotaPeriod;
  selectTab();
  loadingChats();
  // Only old, unchecked states can contain an unvalidated child selection.
  if (!state.period && active.include_children === 'false' && !drilledChild && (active.thread_id || speedActive.thread_id)) {
    validateRestoredScope = true;
  }
  render({reloadMetadata: true});
  return true;
}

let validateRestoredScope = false;

async function loadChoices() {
  candidateController?.abort();
  if (!pageVisible() || (filters.hidden && speedFilters.hidden)) return;
  const controller = candidateController = new AbortController();
  const outdated = () => controller.signal.aborted;
  const read = (path, params) => request(path, params, null, controller.signal);
  try {
    if (notice.textContent.startsWith('候选读取失败')) notice.textContent = '';
    if (!metadataReady) {
      loadingChats();
      const info = await metadata(read);
      if (outdated()) return;
      installMetadata(info);
    }
    await syncChatChoices(read, outdated);
    if (outdated()) return;
    enhanceControls();
    $('#scope').textContent = usesLedgerFilters() ? usageScope() : '';
    persistViewState();
  } catch (error) {
    if (tab === 'speed' && speedActive.thread_id && !outdated()) throw error;
    if (!outdated()) notice.textContent = '候选读取失败，请重新展开或刷新。' + shortText(error.message);
  }
}

function stopReading() {
  renderController?.abort();
  candidateController?.abort();
  stopAgentActivity?.();
  stopAgentActivity = null;
}

// A1 has neither overview endpoint. Remember a rejection only for this visit,
// so changing groups does not repeat it and refresh can discover a new service.
let legacyPage;

async function overviewPage(read, signal) {
  return dashboardView(read, signal);
}
async function render({reloadMetadata = false} = {}) {
  stopReading();
  if (reloadMetadata || legacyPage?.tab !== tab) legacyPage = null;
  if (reloadMetadata) {
    metadataReady = false;
    candidateProject = globalChats = null;
    pendingChanges = [];
    projects.clear();
  }
  persistViewState();
  if (!pageVisible()) return;
  const controller = renderController = new AbortController();
  const signal = controller.signal;
  const outdated = () => signal.aborted;
  const read = (path, params) => request(path, params, null, signal);
  for (const picker of chatPickers.values()) picker.sync();
  $('#health').hidden = true;
  $('#updated').textContent = '';
  $('#scope').textContent = usesLedgerFilters() ? usageScope() : '';
  if (!filters.hidden) void loadChoices();
  
  results.inert = true;
  results.setAttribute('aria-busy', 'true');
  notice.textContent = '正在读取…';
  try {
    if (validateRestoredScope && (usesLedgerFilters() || tab === 'speed')) {
      const chats = await fetchChats(read, active.project_id);
      if (outdated()) return;
      const valid = new Set(chats.filter(chat => !chat.is_subagent).map(chat => chat.id));
      if (!valid.has(active.thread_id)) delete active.thread_id;
      if (!valid.has(speedActive.thread_id)) delete speedActive.thread_id;
      if (!valid.has(draftChat)) draftChat = '';
      if (!valid.has(speedDraftChat)) speedDraftChat = '';
      validateRestoredScope = false;
      $('#scope').textContent = usesLedgerFilters() ? usageScope() : '';
    }
    // Validate restored history selection against the applied project and child
    // policy before any of the three history queries can capture a stale ID.
    if (tab === 'speed') {
      if (speedActive.thread_id) await loadChoices();
      else void loadChoices();
      if (outdated()) return;
    }
    const content = await {
      usage: () => overviewPage(read, signal),
      groups: () => usage(pendingChanges, read, group, signal),
      agents: () => usage(pendingChanges, read, agentGroup, signal),
      routing: () => routingView(read),
      'turn-throughput': () => throughputView(read, 'turn'),
      'response-throughput': () => throughputView(read, 'response'),
      account: async () => {
        const snap=await read('/compact');
        const pct=v=>v==null?'未记录':v+'%';
        return [panel('日志记录的额度', el('div',[tile('主窗口已用',pct(snap.primary_used_pct)),tile('次窗口已用',pct(snap.secondary_used_pct))],'tiles'),el('p',snap.quota_observed_at?'快照时间：'+new Date(snap.quota_observed_at*1000).toLocaleString():'日志暂无额度快照。'),el('p','不是实时账户查询；无记录不代表额度为零。'))];
      },
      settings: settingsView,
      resources: () => resourcesView(read),
      diagnostics: () => diagnosticsView(read),
      pricing: () => priceView(read, signal),
      assignment: () => assignmentView(read),
    }[tab]();
    if (outdated()) return;
    results.replaceChildren(...content.filter(Boolean));
    enhanceControls();
    if (notice.textContent === '正在读取…') notice.textContent = '';
    persistViewState();
    if (tab === 'analysis' || tab === 'resources' || legacyPage?.tab === 'account') void fillThreadLabels(read, outdated);
  } catch (error) {
    if (outdated()) return;
    results.replaceChildren();
    notice.textContent = error.message === '此视图不支持该请求。' ? '请重新打开独立统计窗口以加载新版接口。' :
      shortText(error.message, 300);
  } finally {
    if (!outdated()) {
      results.inert = false;
      results.removeAttribute('aria-busy');
    }
  }
}

function submitFilters(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (![...form.querySelectorAll('input[data-calendar]')].map(validateCalendar).every(Boolean)) return;
  if (form === filters ? applyFilters.disabled : applySpeedFilters.disabled) return;
  const data = Object.fromEntries(new FormData(form));
  delete data.minute_precision;
  const key = form === filters && (data.from || data.to) ? 'custom' : data.period;
  delete data.period;
  try {
    timeBounds(data);
    if (key === 'custom' && !data.from && !data.to) throw new Error('请选择起止时间，或选择全部历史。');
  } catch (error) {
    notice.textContent = error.message;
    return;
  }
  const selected = Object.fromEntries(Object.entries(data).filter(([, v]) => v));
  if (form === filters) {
    validateRestoredScope = false;
    draftChat = chatField.value;
    if (!tierAvailable && !selected.tier) {
      $('#tier-filter').hidden = true;
      filters.elements.tier.disabled = true;
    }
    period = filters.elements.period.value = key;
    active = {...selected, include_children: String(includeChildren.checked)};
    if (drilledChild && drilledChild !== active.thread_id) updateChatChoices();
    rememberProject();
    validateHistoryChat();
    responseSelection = routingSelection = null;
    filtersOpen = false;
    selectTab();
  } else {
    speedDraftChat = speedChat.value;
    speedActive = selected;
  }
  pages = {};
  render();
}

for (const form of [filters, speedFilters]) {
  form.elements.minute_precision.onchange = () => {
    closePagePopup();
    updateRangePrecision(form, true);
  };
  for (const field of [form.elements.from, form.elements.to]) {
    const change = () => {
      if (form === filters) {
        filters.elements.period.value = filters.elements.from.value || filters.elements.to.value ? 'custom' : 'today';
        chatPickers.get(filters.elements.period)?.sync();
      }
      persistViewState();
    };
    field.addEventListener('input', change);
    field.addEventListener('change', change);
  }
  form.addEventListener('submit', submitFilters);
  form.addEventListener('change', persistViewState);
}
filters.elements.period.onchange = () => {
  if (filters.elements.period.value !== 'custom') {
    for (const field of [filters.elements.from, filters.elements.to]) {
      field.value = '';
      validateCalendar(field);
    }
  }
};
chatField.onchange = () => { draftChat = chatField.value; };
speedChat.onchange = () => { speedDraftChat = speedChat.value; };
includeChildren.onchange = () => {
  drilledChild = null;
  updateChatChoices();
};
projectField.onchange = () => {
  drilledChild = null;
  candidateProject = null;
  if (!projectField.value) globalChats = null;
  loadingChats();
  void loadChoices();
};
$('#refresh').onclick = () => {
  if ((tab === 'analysis' || legacyPage?.tab === 'account') && quotaPeriod?.preset !== 'custom') {

  }
  render({reloadMetadata:true});
};

function parentPage() {
  if (tab === 'analysis') return 'account';
  return ['settings','diagnostics','pricing','assignment','resources','speed','routing'].includes(tab) ? 'settings' : tab === 'account' ? 'account' : 'usage';
}

function selectTab() {
  closePagePopup();
  for (const picker of chatPickers.values()) picker.close();
  const parent = parentPage();
  for (const item of document.querySelectorAll('.masthead [data-tab]')) item.setAttribute('aria-pressed', String(item.dataset.tab === parent));
  $('#toolbar').hidden = parent === tab && !usesLedgerFilters();
  $('#back').hidden = parent === tab;
  $('#back').textContent = '‹ ' + {usage:'用量统计', account:'账户额度', settings:'设置与诊断'}[parent];
  $('#filter-toggle').hidden = !usesLedgerFilters();
  $('#filter-toggle').setAttribute('aria-expanded', String(filtersOpen));
  filters.hidden = !usesLedgerFilters() || !filtersOpen;
  $('#ledger-model-label').textContent = tab === 'routing' ? '申请型号' : '模型';
  speedFilters.hidden = tab !== 'speed';
  $('#agent-activity').hidden = true;
}

function navigate(key) {
  if (!key || key === tab) return;
  if (key === 'groups' || key === 'agents') pages.groups = 0;
  tab = key;
  responseSelection = routingSelection = null;
  showBaselines = showRoutingDiagnostics = showQuotaDetails = false;
  if (key === 'analysis' && quotaPeriod?.preset !== 'custom') {

  }
  filtersOpen = false;
  selectTab();
  results.replaceChildren();
  render();
}
$('.masthead').addEventListener('click', event => navigate(event.target.dataset.tab));
$('#back').onclick = () => navigate(parentPage());
$('#filter-toggle').onclick = () => {
  filtersOpen = !filtersOpen;
  selectTab();
  if (filtersOpen) void loadChoices();
  else candidateController?.abort();
  persistViewState();
};

chatPickers.set(chatField, chatPicker(chatField, $('#usage-chat-picker')));
chatPickers.set(speedChat, chatPicker(speedChat, $('#speed-chat-picker')));
enhanceControls();

if (window.qt?.webChannelTransport) {
  new QWebChannel(qt.webChannelTransport, (channel) => {
    bridge = channel.objects.usage;
    bridge.response.connect(receive);
    nativeVisible = bridge.windowVisible !== false;
    let visible = pageVisible();
    const visibility = () => {
      if (visible === pageVisible()) return;
      visible = pageVisible();
      if (visible) render();
      else { closePagePopup(); stopReading(); }
    };
    bridge.windowVisibilityChanged?.connect(value => { nativeVisible = value; visibility(); });
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', stopReading, {once:true});
    const showThread = (thread) => {
      filters.reset();
      speedFilters.reset();
      updateRangePrecision(filters);
      updateRangePrecision(speedFilters);
      drilledChild = null;
      draftChat = speedDraftChat = thread;
      appliedProject = null;
      active = thread ? {thread_id: thread, include_children: 'true'} : {};
      speedActive = thread ? {thread_id: thread} : {};
      pages = {};
      routingStatus = '';
      responseSelection = routingSelection = null;
      filtersOpen = showBaselines = showRoutingDiagnostics = showQuotaDetails = false;
      validateRestoredScope = false;
      tab = 'usage';
      period = 'today';
      selectTab();
      candidateProject = null;
      loadingChats();
      results.replaceChildren();
      render({reloadMetadata: true});
    };
    bridge.threadChanged.connect(showThread);
    if (!restoreViewState(bridge.viewState)) showThread(bridge.initialThread);
  });
} else {
  notice.textContent = '请从 Codex 左侧的「用量统计」入口或桌面启动命令打开此窗口。';
}
