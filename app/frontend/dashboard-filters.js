'use strict';

function titleFor(id) {
  return id ? threadName(threads.get(id) ?? {id}) : '未知会话';
}

function threadLabel(id) {
  const label = el('span', threads.has(id) ? titleFor(id) : `聊天 · ${id.slice(0, 8)}`);
  label.dataset.threadLabel = id;
  return label;
}

async function fillThreadLabels(read, outdated) {
  const labels = [...results.querySelectorAll('[data-thread-label]')].filter(label => !threads.has(label.dataset.threadLabel));
  if (!labels.length) return;
  try {
    const chats = globalChats ?? await fetchChats(read);
    if (outdated()) return;
    globalChats = chats;
    for (const thread of chats) threads.set(thread.id, thread);
    for (const label of labels) label.textContent = titleFor(label.dataset.threadLabel);
  } catch {
    if (outdated()) return;
    for (const label of labels) label.title = '聊天名称暂未加载，可点击「刷新」重试。';
  }
}

function threadName(thread) {
  const name = thread.display_name || thread.title || (thread.thread_kind === 'external' ? '未命名外部任务' : thread.is_subagent ? '未命名子 Agent' : '未命名聊天');
  return `${shortText(name)} · ${thread.id.slice(0, 8)}`;
}

function threadKind(thread) {
  return thread?.thread_kind === 'external' ? `${thread.application_source || '外部应用'}任务`
    : thread?.is_subagent ? '子 Agent' : '主聊天';
}

// Keep only the applied project's label across metadata resets. Draft selection
// and the on-demand list can refer to a different project.
let appliedProject;
function projectFor(id) {
  const saved = appliedProject?.id === id ? appliedProject?.label : null;
  return shortText(projects.get(id)?.label ?? saved ?? id ?? '未归属', 120);
}

function rememberProject() {
  const id = active.project_id;
  if (id !== appliedProject?.id) appliedProject = null;
  const label = projects.get(id)?.label;
  if (label) appliedProject = {id, label};
}

function options(field, values, placeholder, selected = field.value) {
  field.replaceChildren(option(placeholder, ''), ...values.map(([key, label]) => option(label, key)));
  field.value = values.some(([key]) => key === selected) ? selected : '';
  chatPickers.get(field)?.sync(field !== projectField);
}

async function fetchChats(read, projectId) {
  const chats = [];
  for (let offset = 0; ;) {
    const params = {offset, limit: 500};
    if (projectId) params.project_id = projectId;
    const page = await read('/threads', params);
    chats.push(...page.items);
    offset += page.items.length;
    if (!page.items.length || offset >= page.total) return chats;
  }
}

function chatOptions(chats) {
  return chats.map((thread) => {
    const kind = threadKind(thread);
    const history = thread.scope_membership === 'historical_project_records' ? ' · 历史归账' : '';
    return [thread.id, `${kind} · ${threadName(thread)}${history}`];
  });
}

function chatProject() {
  return tab === 'speed' ? active.project_id ?? '' : projectField.value;
}

async function metadata(read) {
  const projectList = await read('/projects');
  const chats = globalChats ?? (chatProject() ? null : await fetchChats(read));
  try {
    const choices = await read('/model-choices');
    return {projectList, chats, tiers: choices.tiers, models: new Set(choices.models), requestedModels: new Set(choices.requested_models)};
  } catch (error) {
    // Pre-upgrade Qt windows reject new paths in their native allowlist.
    if (error.status !== 404 && !(error.status === 400 && error.message === '此视图不支持该请求。')) throw error;
  }
  const models = new Set(), requestedModels = new Set();
  for (let offset = 0; ;) {
    const page = await read('/models', {offset, limit: 100});
    for (const {key} of page.groups) if (key) models.add(key);
    for (const model of page.requested_models ?? []) requestedModels.add(model);
    offset += page.groups.length;
    if (!page.groups.length || offset >= page.groups_total) break;
  }
  return {projectList, chats, models, requestedModels};
}

function installProjects({items, pending_changes}) {
  const selected = projectField.value;
  const next = new Map(items.map(p => [p.id, p]));
  if (selected && !next.has(selected)) {
    next.set(selected, projects.get(selected) ?? {id:selected, name:projectFor(selected)});
  }
  const names = new Map();
  for (const p of next.values()) {
    const name = shortText(p.name || p.id, 80);
    if (!names.has(name)) names.set(name, []);
    names.get(name).push(p.id);
  }
  projects = new Map();
  for (const p of next.values()) {
    const name = shortText(p.name || p.id, 80);
    const ids = names.get(name);
    const tail = p.id.slice(-6);
    const suffix = ids.some(id => id !== p.id && id.endsWith(tail)) ? p.id : tail;
    const label = ids.length > 1 ? `${name} · ${suffix}` : name;
    projects.set(p.id, {...p, label});
  }
  rememberProject();
  pendingChanges = pending_changes ?? [];
  projectField.disabled = false;
  options(projectField, [...projects].map(([id, p]) => [id, p.label]), '全部项目');
}

// Share a slow read across quick reopens. Only the current popup can apply it.
let projectRead, projectsFreshUntil = 0;
async function refreshProjectChoices(isOpen) {
  if (!metadataReady || Date.now() < projectsFreshUntil) return false;
  const signal = renderController.signal;
  if (projectRead?.signal !== signal) {
    projectRead = {signal, result: request('/projects', {}, null, signal)};
  }
  const read = projectRead;
  try {
    const data = await read.result;
    if (signal.aborted || !isOpen()) return false;
    installProjects(data);
    projectsFreshUntil = Date.now() + 1000;
    return true;
  } finally {
    if (projectRead === read) projectRead = null;
  }
}

function installMetadata({projectList, chats, models, requestedModels, tiers}) {
  installProjects(projectList);
  projectsFreshUntil = 0;
  globalChats = chats;
  threads = new Map((chats ?? []).map((thread) => [thread.id, thread]));
  const installModels = (field, choices) => {
    if (field.value) choices.add(field.value);
    options(field, [...choices].filter(Boolean).map((model) => [model, model]), '全部模型');
  };
  installModels(filters.elements.model, new Set([...models, ...requestedModels]));
  installModels(speedFilters.elements.model, new Set([...models, ...requestedModels]));
  const field = filters.elements.tier;
  tierAvailable = Array.isArray(tiers);
  const keys = new Set([...(tiers ?? []), field.value, active.tier].filter(Boolean));
  field.disabled = !tierAvailable && !active.tier;
  $('#tier-filter').hidden = field.disabled;
  options(field, [...keys].map(key => [key, tierLabel(key)]), '全部档位');
  if (!tierAvailable) {
    if (isTierGroup(group)) { group = 'day'; pages.groups = 0; }
    if (isTierGroup(agentGroup)) { agentGroup = 'thread'; pages.groups = 0; }
  }
  metadataReady = true;
  candidateProject = null;
}

function loadingChats() {
  for (const field of [chatField, speedChat]) {
    field.disabled = true;
    options(field, [], '正在读取聊天…');
  }
  applyFilters.disabled = applySpeedFilters.disabled = true;
}

async function syncChatChoices(read, outdated) {
  const projectId = chatProject();
  if (candidateProject === projectId) {
    updateChatChoices();
    return;
  }
  loadingChats();
  const chats = projectId || !globalChats ? await fetchChats(read, projectId) : globalChats;
  if (outdated()) return;
  if (!projectId) globalChats = chats;
  for (const thread of chats) threads.set(thread.id, thread);
  candidateProject = projectId;
  candidateChats = chats;
  updateChatChoices();
}

function validateHistoryChat() {
  if (candidateProject !== (active.project_id ?? '')) return;
  const valid = id => !id || candidateChats.some(chat =>
    chat.id === id && (active.include_children !== 'false' || !chat.is_subagent));
  if (!valid(speedDraftChat)) speedDraftChat = '';
  if (valid(speedActive.thread_id)) return;
  delete speedActive.thread_id;
  pages.daily = pages.intervals = 0;
}

function updateChatChoices() {
  const projectId = chatProject();
  if (candidateProject !== projectId) return;
  if (tab === 'speed') validateHistoryChat();
  const include = tab === 'speed' ? active.include_children !== 'false' : includeChildren.checked;
  const visible = include ? candidateChats : candidateChats.filter(chat => !chat.is_subagent);
  // An explicit row drill-down targets just that child, never the speed picker.
  const child = drilledChild && drilledChild === active.thread_id &&
    candidateChats.find(chat => chat.id === drilledChild && chat.is_subagent);
  if (tab !== 'speed' && (!child || include)) drilledChild = null;
  const choices = chatOptions(visible);
  const placeholder = projectId && !visible.length ? '此项目暂无符合条件的聊天' : '全部聊天';
  if (tab !== 'speed') {
    const ledgerChoices = drilledChild ? choices.concat(chatOptions([child])) : choices;
    options(chatField, ledgerChoices, drilledChild ? '全部聊天' : placeholder, draftChat);
    draftChat = chatField.value;
  }
  options(speedChat, choices, placeholder, speedDraftChat);
  // Changes in the ledger form preview the options without committing the
  // history draft against a project or child policy that may never be applied.
  if (tab === 'speed') speedDraftChat = speedChat.value;
  $('#speed-chat-scope').textContent = projectId ? `聊天 · ${projectFor(projectId)}` : '聊天';
  chatField.disabled = speedChat.disabled = false;
  for (const picker of chatPickers.values()) picker.sync();
  applyFilters.disabled = applySpeedFilters.disabled = false;
}

function collectorStatus(health) {
  const c = health.collector;
  if (c?.error || health.metadata?.error) return ['采集或元数据同步异常', true];
  if (!c?.complete) return [`本地导入中 · ${integer(c?.files)} / ${integer(c?.total_files)} 文件`, true];
  const warnings = health.diagnostics?.warnings ?? health.issues;
  return warnings ? [`本地扫描完成 · ${integer(warnings)} 条警告`, true] : ['本地扫描完成', false];
}

// Per-form precision is UI state. Persist it with the draft, never send it to the API.
function updateRangePrecision(form, convert = false) {
  const toggle = form.elements.minute_precision;
  if (!toggle) return;
  for (const field of [form.elements.from, form.elements.to]) {
    const minutes = toggle.checked;
    if (convert && field.value) {
      if (minutes && parseCalendar(field.value)) field.value += 'T00:00';
      if (!minutes && parseCalendar(field.value, true)) field.value = field.value.slice(0, 10);
    }
    field.dataset.calendar = minutes ? 'datetime' : 'date';
    field.placeholder = minutes ? 'YYYY-MM-DD HH:mm' : 'YYYY-MM-DD';
    validateCalendar(field);
  }
}

function timeBounds(values) {
  const bounds = {};
  for (const key of ['from', 'to']) {
    const value = values[key];
    if (!value) continue;
    const day = parseCalendar(value);
    const minute = day ? null : parseCalendar(value, true);
    if (!day && !minute) throw new Error('请输入有效的北京时间。');
    bounds[key] = (day ? day.date + 'T00:00' : minute.date) + ':00+08:00';
  }
  if (bounds.from && bounds.to && bounds.from >= bounds.to) throw new Error('结束时间须晚于起始时间。');
  return bounds;
}
