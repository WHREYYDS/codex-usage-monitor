'use strict';

function assignment(changes) {
  if (!changes.length) return null;
  return panel(`待决定的项目移动（${changes.length}）`, ...changes.map((change) => {
    const row = el('form', null, 'inline');
    const mode = select([['all_history', '全部历史转移'], ['from_time', '从指定时刻分段']], 'all_history');
    mode.setAttribute('aria-label', '归账方式');
    const at = el('input');
    at.type = 'text';
    at.dataset.calendar = 'datetime';
    at.setAttribute('aria-label', '分段起点（北京时间）');
    at.hidden = true;
    mode.onchange = () => { at.parentElement.hidden = mode.value !== 'from_time'; at.required = !at.parentElement.hidden; validateCalendar(at); };
    const submit = el('button', '保存归账');
    const feedback = el('small');
    row.append(el('span', `${titleFor(change.thread_id)} · ${projectFor(change.old_project_id)} → ${projectFor(change.new_project_id)} · ${time(change.observed_at)}`),
      mode, at, submit, feedback);
    row.addEventListener('submit', async (event) => {
      event.preventDefault();
      submit.disabled = true;
      try {
        const body = {mode: mode.value, project_id: change.new_project_id, change_id: change.id};
        if (mode.value === 'from_time') {
          body.effective_from = calendarIso(at);
          if (!body.effective_from) { submit.disabled = false; at.focus(); return; }
        }
        await request(`/threads/${encodeURIComponent(change.thread_id)}/assignment`, {}, body);
        await render({reloadMetadata: true});
      } catch (error) {
        feedback.textContent = shortText(error.message, 300);
        submit.disabled = false;
      }
    });
    return row;
  }));
}

function responseDetails(r) {
  const c = r.cost ?? {};
  const lc = c.long_context;
  const basis = {confirmed_by:'最晚确认时间',announced_change:'变更公告时间',
    launch_policy:'发布规则取值起点',archived_rate_card:'历史价卡取值起点',rate_card:'价卡记录时间'};
  return details('用量与来源', [
    `响应 ${r.response_id ?? (r.application_source ? '未返回完整响应ID' : '旧格式累计差量')}`, `任务 ${r.turn_id ?? '—'}`,
    r.application_source && `应用来源 ${r.application_source} · 请求状态 ${r.external_status ?? '未知'} · 官方响应 ${r.external_response_status ?? '未返回'}`,
    r.external_error_code && `请求/校验错误 ${r.external_error_code}`,
    r.user_assumed_zero && '上游用量未知，按用户决定记为 0 Token、$0。',
    `缓存命中率 ${cacheHitRate(r)}`,
    `缓存写入 ${integer(r.cache_write_input_tokens)} · 推理输出 ${integer(r.reasoning_output_tokens)}`,
    c.pricing_basis === 'free_auto_review' && 'ChatGPT 自动安全审查免费。',
    c.pool_from_account_snapshots && '套餐内来源按请求前后相邻的账户快照推定。',
    c.included_only_preference_at && `按本机设置将订阅请求计入套餐内额度（${time(c.included_only_preference_at)} 确认）。`,
    c.pool_confirmed_by_user_at && `用户于 ${time(c.pool_confirmed_by_user_at)} 确认该期间只使用套餐内额度。订阅来源依据：${({
      subscription_request:'请求的订阅来源记录',session_account:'原会话的 ChatGPT 账户标记',same_turn:'同一轮内的订阅用量记录'
    })[c.subscription_evidence] ?? '本机记录'}。`,
    c.pricing_basis && `计价依据 ${({official_subscription:'官方订阅价卡', official_api:'官方 API 价卡',
      free_auto_review:'免费安全审查', user_assumed_zero:'用户确认记零'})[c.pricing_basis] ?? c.pricing_basis}`,
    c.assumed_standard && '速度档位缺失或为自动，按 Standard 估算。',
    c.rate_time_basis && `报价时间依据 ${({
      event_time_snapshot:'按请求时点选择价卡', earliest_reference:'请求早于首张价卡，引用最早报价',
      first_published_reference:'历史缺价，引用首次发布的报价', missing_date:'缺少请求时间',
    })[c.rate_time_basis] ?? c.rate_time_basis}`,
    c.historical_rate_confirmed === false && '请求当时的历史单价未确认。',
    c.pricing_model && `计价型号 ${c.pricing_model} · ${c.tier ?? '—'}`,
    c.reference_only && '仅美元参考，套餐权重缺失。',
    c.amount != null && `原单位用量 ${costTotal(c)}`,
    c.multiplier != null && `${c.unit === 'credits' ? '积分' : '套餐'}倍率 ${c.multiplier}×`,
    lc?.basis === 'unconfirmed' && c.reason !== 'historical_long_context_unconfirmed' &&
      '该请求的长上下文规则未确认。',
    lc && lc.basis !== 'unconfirmed' && `长上下文倍率 · ${[['输入',lc.input],['缓存命中',lc.cached_input],
      ['缓存写入',lc.cache_write],['输出',lc.output]].filter(([,v])=>v!=null).map(([k,v])=>`${k} ${number.format(v)}×`).join(' · ')}`,
    lc?.from != null && `${basis[lc.basis]} ${typeof lc.from === 'number' ? time(lc.from) : time(Date.parse(lc.from)/1000)}（北京时间）`,
    lc?.source && `长上下文规则来源 ${lc.source}`,
    c.rate_card_at && `价卡采集于 ${time(c.rate_card_at)}`,
    c.price_backfill_at && `此前缺价的部分按 ${time(c.price_backfill_at)} 首次采集的报价回算，实际生效时间未确认。`,
    c.source && `官方来源 ${c.source}`,
    c.reason && !c.reference_only && `未计价原因 ${unpricedLabels[c.reason] ?? c.reason}`,
    ...(c.assumptions ?? []).filter(value => value !== 'user_assumed_zero'),
    `来源 ${r.source_path ?? '—'} · ordinal ${r.source_ordinal ?? '—'}`,
    ...modelEvidence(r.model_comparison, r.service_tier),
  ].filter(Boolean).join('\n'));
}

function drillIntoThread(id, thread = threads.get(id)) {
  if (!id) return;
  if (thread) threads.set(id, thread);
  // A row belongs to the applied project, never to a different pending draft.
  if (projectField.value !== (active.project_id ?? '')) {
    projectField.value = active.project_id ?? '';
    candidateProject = null;
  }
  if (![...chatField.options].some(option => option.value === id)) chatField.add(option(titleFor(id), id));
  draftChat = chatField.value = id;
  includeChildren.checked = false;
  drilledChild = threads.get(id)?.is_subagent ? id : null;
  active = {...active, thread_id: id, include_children: 'false'};
  validateHistoryChat();
  updateChatChoices();
  responseSelection = routingSelection = null;
  pages = {};
  render();
}

function threadUsageTable(groups, costLabel, costCell = (entry) => groupedCost(entry.cost)) {
  return table(['聊天 / Agent / 外部任务', '所属父聊天', '输入', '缓存输入', '缓存命中率', '输出', '总 Token', '记录数', costLabel],
    groups.map((entry) => {
      const thread = entry.thread ?? threads.get(entry.key);
      const kind = thread ? threadKind(thread) : '身份未知';
      const name = thread ? threadName(thread) : titleFor(entry.key);
      const path = thread?.agent_path && !name.includes(thread.agent_path) ? thread.agent_path : null;
      const available = Boolean(entry.key);
      const label = el('div', [
        available ? button(name, () => drillIntoThread(entry.key, thread)) : el('strong', name),
        el('small', [kind, path].filter(Boolean).join(' · ')),
      ], 'thread-identity');
      const parent = thread?.parent_id
        ? (thread.parent_title && thread.parent_title !== thread.parent_id
          ? `${shortText(thread.parent_title)} · ${thread.parent_id.slice(0, 8)}` : titleFor(thread.parent_id))
        : thread?.is_subagent ? '父聊天未知' : '—';
      return [label, parent, overviewToken(entry.tokens, 'input_tokens'), overviewToken(entry.tokens, 'cached_input_tokens'),
        cacheHitRate(entry.tokens), overviewToken(entry.tokens, 'output_tokens'), overviewToken(entry.tokens, 'total_tokens'), integer(entry.response_count), costCell(entry)];
    }), '此筛选范围暂无已采集的聊天、子 Agent 或外部任务用量。');
}

function usageParams() {
  if (active.tier && metadataReady && !tierAvailable) throw new Error('当前服务不支持档位筛选。请切换到全部档位后应用筛选。');
  const params = {...active};
  delete params.pricing;
  return {...params, ...ledgerBounds()};
}

// Calendar boundaries follow Beijing time even when Qt runs in another timezone.
function ledgerBounds() {
  if (period === 'custom') return timeBounds(active);
  if (period === 'all') return {};
  const day = new Date(Date.now() + 8 * 3600000);
  const iso = () => day.toISOString().slice(0, 10) + 'T00:00:00+08:00';
  if (period === 'week') day.setUTCDate(day.getUTCDate() - (day.getUTCDay() + 6) % 7);
  if (period === 'month') day.setUTCDate(1);
  const from = iso();
  if (period === 'month') day.setUTCMonth(day.getUTCMonth() + 1);
  else day.setUTCDate(day.getUTCDate() + (period === 'week' ? 7 : 1));
  return {from, to: iso()};
}

function usageScope() {
  const chatScope = active.thread_id
    ? `${titleFor(active.thread_id)} · ${active.include_children === 'true' ? '含后代 Agent' : '仅自身'}`
    : active.include_children === 'false' ? '主聊天与外部任务（不含子 Agent）' : '全部聊天与外部任务（含子 Agent）';
  return [period !== 'custom' && periods[period], active.project_id ? projectFor(active.project_id) : '全部项目',
    chatScope, active.model, active.tier && `记录档位 ${tierLabel(active.tier)}`, active.from && `${active.from} 起`, active.to && `${active.to} 前`].filter(Boolean).join(' · ');
}

function selectResponses(selection) {
  responseSelection = selection;
  pages.responses = 0;
  render();
}

function responsesPanel(data, selection, costLabel) {
  return panel(selection.turn_id ? '本轮响应明细' : '响应明细',
    el('div', [selection.turn_id && el('span', titleFor(selection.thread_id), 'meta'),
      button('关闭响应明细', () => selectResponses(null)), cache(data)], 'inline'),
    table(['时间', '聊天或任务 / 项目', '申请型号', '实际型号（上游报告）', '输入 / 缓存', '缓存命中率', '输出', '合计', costLabel, '详情'],
      data.items.map((r) => [time(r.at), `${titleFor(r.thread_id)} / ${projectFor(r.project_id)}`,
        requestedModelCell(r.model_comparison, r.configured_model, r.service_tier), reportedModel(r.model_comparison),
        `${integer(r.input_tokens)} / ${integer(r.cached_input_tokens)}`, cacheHitRate(r), integer(r.output_tokens), integer(r.total_tokens),
        groupedCost(r.cost), responseDetails(r)])),
    pager('responses', data.total, data.items.length, data.offset));
}

const reconciliationLabels = {
  matched: '已匹配', ledger_only: '仅账本', gateway_only: '仅网关', conflict: '冲突', partial: '计数不全',
};

function reconciliationEvidence(item) {
  const fields = {
    input_tokens: '输入', cached_input_tokens: '缓存命中', cache_write_input_tokens: '缓存写入',
    output_tokens: '输出', reasoning_output_tokens: '推理', total_tokens: '合计',
  };
  const reasons = {...fields, gateway_replay: '网关重放', identity: '身份冲突', reported_model: '报告型号'};
  const differences = (item.differences ?? []).map(key => reasons[key] ?? key);
  return details(differences.join('、') || '查看', [
    item.user_assumed_zero && '账本按用户决定记零',
    item.gateway_at != null && `网关时间 ${time(item.gateway_at)} · ${item.gateway_status ?? '状态未知'}`,
    item.thread_id && `聊天 ${item.thread_id}`, item.turn_id && `轮次 ${item.turn_id}`,
    ...Object.entries(fields).map(([key, name]) =>
      `${name} · 账本 ${integer(item.ledger_tokens?.[key])} · 网关 ${integer(item.gateway_tokens?.[key])}`),
  ].filter(Boolean).join('\n'));
}

function reconciliationDetails(bounds, signal) {
  const filter = select([['', '全部状态'], ...Object.entries(reconciliationLabels)], '');
  filter.setAttribute('aria-label', '对账状态');
  const body = el('div', null, 'reconciliation-body');
  const view = el('details', [
    el('summary', '网关与账本对账'),
    el('p', '按所选时段核对全局记录。仅网关记录不计入账本总量。', 'meta'),
    el('div', filter, 'inline'), body,
  ]);
  let current;
  const cancel = () => current?.abort();
  signal.addEventListener('abort', cancel, {once: true});
  async function load(offset) {
    cancel();
    if (signal.aborted || !view.open) return;
    const controller = new AbortController();
    current = controller;
    const params = {...bounds, limit: pageSize, offset};
    if (filter.value) params.status = filter.value;
    body.textContent = '正在读取对账记录…';
    try {
      const data = await request('/reconciliation', params, null, controller.signal);
      if (controller.signal.aborted || !view.open) return;
      const counts = Object.entries(reconciliationLabels).map(([key, name]) =>
        `${name} ${integer(data.counts[key])}`);
      const missing = data.gateway_only_missing_totals;
      const gatewayTokens = integer(data.gateway_only_tokens);
      const rows = data.items.map(item => [
        reconciliationLabels[item.status] ?? '未知', time(item.at), item.response_id ?? '—',
        item.source ?? '—', integer(item.ledger_tokens?.total_tokens), integer(item.gateway_tokens?.total_tokens),
        reconciliationEvidence(item),
      ]);
      const previous = button('上一页', () => load(Math.max(0, offset - pageSize)));
      const next = button('下一页', () => load(offset + pageSize));
      previous.disabled = offset === 0;
      next.disabled = offset + rows.length >= data.total;
      const pagination = el('div', [previous, `${integer(offset + (rows.length ? 1 : 0))}–${integer(offset + rows.length)} / ${integer(data.total)}`, next], 'pager');
      body.replaceChildren(
        el('p', counts.join(' · ')),
        el('small', `仅网关已知小计 ${gatewayTokens} Token${missing ? ` · ${integer(missing)} 条缺少总量` : ''}`),
        ...(data.official_daily ? [accountBucketDetails(data.official_daily)] : []),
        table(['核对状态', '记录时间', '响应 ID', '来源', '账本 Token', '网关 Token', '说明'], rows, '该条件下暂无对账记录。'),
        ...(data.total > pageSize || offset ? [pagination] : []));
    } catch (error) {
      if (!controller.signal.aborted) {
        const text = error.status === 404 ? '当前服务暂不支持对账。' : shortText(error.message, 200);
        body.replaceChildren(el('span', text, 'warn'), button('重试', () => load(offset)));
      }
    }
  }
  filter.onchange = () => load(0);
  view.ontoggle = () => view.open ? load(0) : cancel();
  return view;
}

function externalSourceSummary(data) {
  if (data.external_sources != null) return Object.entries(data.external_sources)
    .map(([source, count]) => `${shortText(source, 80)} ${integer(count)}`).join(' · ');
  // Older backends expose record kinds but no application-name grouping.
  const total = Object.entries(data.record_sources ?? {})
    .filter(([kind]) => !['response', 'legacy'].includes(kind))
    .reduce((sum, [, count]) => sum + count, 0);
  return total ? `合计 ${integer(total)}` : '';
}

async function usage(changes, read, groupBy, signal) {
  const offset = pages.groups ?? 0;
  const params = usageParams();
  const reportParams = {...params, group_by: groupBy, limit: pageSize, offset};
  const data = await read('/usage', reportParams);
  let projectWarning;
  if (groupBy === 'project' && data.groups.some(g => g.key && !projects.has(g.key))) {
    try {
      const list = await read('/projects');
      if (signal?.aborted) return [];
      installProjects(list);
    } catch (error) {
      if (signal?.aborted) throw error;
      projectWarning = el('small', '项目名称暂不可用，未匹配项显示 ID，可点击刷新重试。', 'warn');
    }
  }
  if (signal?.aborted) return [];
  for (const entry of data.groups) {
    const id = groupBy === 'thread' ? entry.key : entry.thread_id;
    if (id && entry.thread?.id === id) threads.set(id, entry.thread);
  }
  const selection = responseSelection;
  const responses = selection ? await read('/responses', {
    ...params, ...selection, ...(selection.turn_id && {include_children: 'false'}),
    limit: pageSize, offset: pages.responses ?? 0,
  }) : null;
  const t = data.tokens, c = data.cost;
  const costLabel = '美元参考估值';
  const agentPage = tab === 'agents';
  const groups = agentPage ? [['thread','按聊天 / Agent']] :
    [['day','按日'],['project','按项目'],['thread','按聊天'],['model','按模型'],['turn','按回合']];
  const grouping = select([...groups, ...(!metadataReady || tierAvailable ? tierGroups : [])], groupBy);
  grouping.setAttribute('aria-label', '分组方式');
  grouping.onchange = () => {
    if (agentPage) agentGroup = grouping.value;
    else group = grouping.value;
    pages.groups = 0;
    render();
  };
  const byTier = isTierGroup(groupBy);
  const byThread = groupBy === 'thread';
  const max = Math.max(1, ...data.groups.map((g) => g.tokens.total_tokens));
  const costCard = costTile(c, costLabel, signal);
  const costCell = (entry) => groupedCost(entry.cost);
  const groupRows = byThread ? [] : data.groups.map((g) => {
    const bar = el('progress');
    bar.value = g.tokens.total_tokens;
    bar.max = max;
    bar.setAttribute('aria-label', '本页相对 Token 量');
    const identity = threads.has(g.thread_id) ? titleFor(g.thread_id)
      : g.thread_id ? '聊天 · ' + g.thread_id : '未知会话';
    const key = groupBy === 'project' ? projectFor(g.key) : byTier ? groupLabel(groupBy, g.key)
      : groupBy === 'turn' ? el('div', [g.turn_id ?? g.usage_id ?? g.key ?? '未知', el('small', identity)], 'thread-identity')
      : g.key ?? '未知';
    return [key, el('div', [overviewToken(g.tokens, 'total_tokens'), bar]), cacheHitRate(g.tokens),
      integer(g.response_count), ...(byTier ? tierAmounts(g.cost) : [costCell(g)])];
  });
  const groupTable = byThread ? threadUsageTable(data.groups, costLabel, costCell)
    : table(['分组', 'Token', '缓存命中率', '记录', ...(byTier ? ['套餐额度参考值', '美元参考'] : [costLabel])], groupRows);
  const baselines = data.historical_baselines;
  const hasRecords = data.response_count > 0;
  const externalSources = externalSourceSummary(data);
  return [
    assignment(changes),
    el('div', [
      tile('明细 Token 总量', hasRecords ? overviewToken(t, 'total_tokens') : '—', hasRecords ? `${integer(data.response_count)} 条请求/响应记录${externalSources ? ` · 外部任务：${externalSources}` : ''}` : '此范围暂无已采集记录'),
      tile('输入 Token', hasRecords ? overviewToken(t, 'input_tokens') : '—'),
      cacheHitTile(t, data.response_count),
      tile('输出 Token', hasRecords ? overviewToken(t, 'output_tokens') : '—', hasRecords ? `其中推理 ${overviewToken(t, 'reasoning_output_tokens')}` : null),
      costCard,
    ], 'tiles'),
    el('div', [
      !agentPage && navButton('agents', '聊天与 Agent'),
      !responses && button('查看响应明细', () => selectResponses({})),
      button(showBaselines ? '收起历史基线与对账' : '查看历史基线与对账', () => {
        showBaselines = !showBaselines;
        render();
      }),
    ], 'inline'),
    responses && responsesPanel(responses, selection, costLabel),
    signal && reconciliationDetails(ledgerBounds(), signal),
    panel(byThread ? '聊天 / Agent / 外部任务用量' : '分组统计',
      el('div', [!agentPage || tierAvailable ? grouping : null, cache(data)], 'inline'),
      el('p', byThread
        ? '每行统计该聊天自身的记录，后代单列。点击名称查看自身响应，保留当前筛选范围。'
        : byTier ? '按记录档位归组，未记录与自动分列。套餐额度参考值仅含套餐内用量。'
        : '顶部总量覆盖筛选范围。条形按本页最大值缩放。模型字段来自日志观测或配置。', 'meta'),
      projectWarning, groupTable,
      pager('groups', data.groups_total, data.groups.length, data.group_offset)),
    showBaselines && panel('历史基线与对账', el('p', '历史基线单列，未进入明细总量。无日期或模型依据的差额仅在相应无筛选范围显示。', 'meta'),
      table(['聊天', '快照时间', '状态', '基线 Token'], baselines.map((b) => [
        titleFor(b.thread_id), time(b.snapshot_at), b.status === 'unattributed_history' ? '无逐响应明细' : '累计计数低于已观察明细', integer(b.tokens?.total_tokens),
      ]))),
  ];
}

const routingLabels = {
  confirmed_same: '已确认相同',
  confirmed_different: '已确认不同',
  unconfirmed: '未确认',
};
const routingReasons = {
  missing_requested_model: '缺少申请型号',
  upstream_model_not_reported: '缺少逐响应上游报告',
  conflicting_upstream_reports: '上游型号声明存在冲突',
};
const reportedModel = (model) => model?.reported_model ?? '未确认';

function requestedModelCell(model, fallback, recorded = model?.configured_service_tier) {
  return el('div', [
    el('span', model?.requested_model ?? fallback ?? '未记录'),
    recorded !== undefined && el('small', `记录档位 ${tierLabel(recorded)}`),
    model?.wire_request_differs_from_configuration && el('small', `实际发出 ${model.wire_requested_model ?? '型号不同'}`),
  ], 'model-status');
}

function modelEvidence(model, recorded = model?.configured_service_tier) {
  const location = (entry) =>
    `${time(entry.at)} · ${entry.source_path ?? '来源未记录'} · ordinal ${entry.source_ordinal ?? '—'}`;
  const lines = (model?.evidence ?? []).map((entry) => entry.kind === 'upstream_response'
    ? `原始上游响应 · ${entry.field ?? '字段未知'} · ${entry.transport ?? '传输未知'} · ${entry.upstream ?? '上游未知'} · ${time(entry.at)}`
    : `${entry.kind === 'response_model' ? '逐响应型号报告' : entry.kind} · ${location(entry)}`);
  if (model?.requested_model) {
    const basis = model.request_model_basis?.endsWith('_request_metadata') ? `${shortText(model.application_source || '外部', 80)}请求元数据`
      : model.request_model_basis === 'upstream_request_body' ? '原始请求' : '聊天配置';
    lines.unshift(`申请型号来源 ${basis}`);
  }
  if (model?.configured_model) lines.push(`配置型号 ${model.configured_model}`);
  const wire = model?.wire_service_tier, reported = model?.reported_service_tier;
  if (recorded !== undefined || wire !== undefined || reported !== undefined) {
    lines.push(`记录档位 ${recorded || '未记录'} · 实际发出档位 ${wire || '未知'} · 上游报告档位 ${reported || '未知'}`);
    if (model?.tier_evidence_conflict) {
      lines.push('档位证据冲突，无法确认实际执行档位。');
    } else if (new Set([recorded, wire, reported].filter(Boolean)).size > 1) {
      lines.push('档位标识不同，无法据此确认实际执行档位。');
    }
  }
  for (const [key, label] of [['configured_vs_wire', '配置与发出'], ['wire_vs_reported', '发出与报告'],
                              ['configured_vs_reported', '配置与报告']]) {
    if (model?.[key]) lines.push(`${label} · ${routingLabels[model[key]] ?? '未确认'}`);
  }
  if (model?.wire_requested_model) lines.push(`实际发出型号 ${model.wire_requested_model}`);
  if (model?.turn_reroute) {
    const notice = model.turn_reroute;
    lines.push(`整轮改道通知 · ${notice.from_model ?? '未知'} → ${notice.to_model}`,
      `此通知仅对应整轮任务 · ${location(notice)}`);
    if (notice.reason) lines.push(`通知原因 ${notice.reason}`);
  }
  return lines;
}

function routingCapturePanel() {return el('p','本机日志未报告的路由信息显示为未知。');}

function routingState(model) {
  return el('div', [
    el('span', routingLabels[model.status] ?? '未确认'),
    model.unconfirmed_reason && el('small', routingReasons[model.unconfirmed_reason] ?? '证据不足'),
    model.turn_reroute && el('small', '有整轮改道通知'),
  ], 'model-status');
}

function selectRoutingResponses(selection) {
  routingSelection = selection;
  pages.routingResponses = 0;
  render();
}

function orderedSegments(items) {
  const turns = new Map();
  for (const row of items) {
    const key = JSON.stringify([row.thread_id, row.turn_id ?? row.id]);
    if (!turns.has(key)) turns.set(key, []);
    turns.get(key).push(row);
  }
  return [...turns.values()].flatMap((rows) => rows.sort((a, b) => a.segment_index - b.segment_index));
}

function routingResponses(data, selection) {
  return panel('本轮模型响应',
    el('div', [el('span', titleFor(selection.thread_id), 'meta'),
      button('关闭本轮模型响应', () => selectRoutingResponses(null))], 'inline'),
    table(['时间', '申请型号', '实际型号（上游报告）', '核对状态', '证据与来源'],
      data.items.map((row) => {
        const model = row.model_comparison;
        const source = [`响应 ${row.response_id ?? '未记录'}`, `任务 ${row.turn_id ?? '未记录'}`,
          `账目来源 ${row.source_path ?? '—'} · ordinal ${row.source_ordinal ?? '—'}`, ...modelEvidence(model)];
        return [time(row.at), requestedModelCell(model), reportedModel(model),
          routingState(model), details('查看', source.join('\n'))];
      })),
    pager('routingResponses', data.total, data.items.length, data.offset));
}

async function routingView(read) {
  const params = usageParams();
  if (routingStatus) params.routing_status = routingStatus;
  const data = await read('/routing', {...params, scope: 'turn', limit: pageSize, offset: pages.routing ?? 0});
  const selection = routingSelection;
  const responses = selection ? await read('/routing', {...params, ...selection, include_children: 'false',
    scope: 'response', limit: pageSize, offset: pages.routingResponses ?? 0}) : null;
  let capture;
  if (showRoutingDiagnostics) {
    try { capture = routingCapturePanel(); }
    catch (error) { capture = panel('原始响应采集', el('p', shortText(error.message), 'warn')); }
  }
  const {summary, evidence_availability: evidence} = data;
  const evidenceNote = !summary.response_count ? '此账目范围暂无响应记录。'
    : evidence.status === 'not_reported' ? '当前范围尚无逐响应型号证据。'
    : `${integer(evidence.reported_records)} 条响应有上游型号证据。`;
  const status = select([['', '全部核对状态'], ...Object.entries(routingLabels).map(([key, label]) =>
    [key, key === 'confirmed_different' ? '仅看型号不同' : label])], routingStatus);
  status.setAttribute('aria-label', '模型核对状态');
  status.onchange = () => {
    routingStatus = status.value;
    pages.routing = pages.routingResponses = 0;
    render();
  };
  return [
    panel('模型核对概况',
      el('div', Object.entries(routingLabels).map(([key, label]) =>
        tile(label, integer(summary.segment_status_counts[key] ?? 0), '段')), 'tiles'),
      el('p', `${integer(summary.turn_count)} 轮任务 · ${integer(summary.segment_count)} 段 · ${integer(summary.response_count)} 条响应 · ${evidenceNote}`, 'meta'),
      el('div', [button(capture ? '收起采集诊断' : '查看采集诊断', () => {
        showRoutingDiagnostics = !showRoutingDiagnostics;
        render();
      }), cache(data)], 'inline')),
    panel('任务型号分段',
      el('div', [status, el('small', `当前状态筛中 ${integer(data.total)} 段`)], 'inline'),
      table(['任务 / 聊天', '型号段', '申请型号', '实际型号（上游报告）', '核对状态', '响应数', '明细'],
        orderedSegments(data.items).map((row) => {
          const thread = row.thread;
          const identity = el('div', [el('span', shortText(thread.display_name || thread.title || '未命名聊天')),
            el('small', threadKind(thread))], 'thread-identity');
          const segment = el('div', [el('span', `第 ${integer(row.segment_index)} 段`),
            el('small', time(row.first_response_at))], 'model-status');
          return [identity, segment, requestedModelCell(row.model_comparison),
            reportedModel(row.model_comparison), routingState(row.model_comparison), integer(row.response_count),
            row.turn_id ? button('查看本轮响应', () => selectRoutingResponses({thread_id: row.thread_id, turn_id: row.turn_id}))
              : details('查看证据', modelEvidence(row.model_comparison).join('\n') || '暂无逐响应型号证据。')];
        }), '此核对状态暂无任务段。'),
      pager('routing', data.total, data.items.length, data.offset)),
    responses && routingResponses(responses, selection),
    capture,
  ];
}

function navButton(key, label) {
  const node = button(label, () => navigate(key));
  node.dataset.tab = key;
  return node;
}

function selectPeriod(key) {
  period = filters.elements.period.value = key;
  delete active.from;
  delete active.to;
  filters.elements.from.value = filters.elements.to.value = '';
  updateRangePrecision(filters);
  pages = {};
  render();
}

function periodCard(key, data) {
  const node = button('', () => { if (key !== period) selectPeriod(key); });
  node.className = 'period-card';
  node.setAttribute('aria-pressed', String(period === key));
  node.append(el('span', periods[key]),
    el('strong', data ? token(data.tokens, 'total_tokens') : '—'),
    el('small', data ? 'Token · 美元参考 ' + groupedCost(data.cost) +
      (data.cost?.reference_unpriced_records ? '（已知小计）' : '') : '暂无小计'));
  return node;
}

function turnResponseTable(data, routing, timing) {
  // Only join witnessed rows by ledger id. Page positions can shift on a late write.
  const lookup = report => new Map(report.items.filter(r => r.id != null).map(r => [r.id, r]));
  const models = lookup(routing), clocks = lookup(timing);
  return table(['时间', '申请型号', '实际发出', '上游报告', '核对', '响应耗时', '输入 / 缓存', '输出', '美元参考', '详情'],
    data.items.map(r => {
      const model = models.get(r.id)?.model_comparison ?? r.model_comparison;
      const clock = clocks.get(r.id);
      const elapsed = clock?.timing_status === 'measured' ? duration(clock.duration_seconds)
        : timingLabels[clock?.timing_status] ?? '缺少计时';
      return [time(r.at), requestedModelCell(model, r.configured_model, r.service_tier),
        model?.wire_requested_model ?? '未知', reportedModel(model), routingState(model ?? {}),
        elapsed, integer(r.input_tokens) + ' / ' + integer(r.cached_input_tokens),
        integer(r.output_tokens), groupedCost(r.cost), responseDetails({...r, model_comparison: model})];
    }));
}

function historyRow(row, signal) {
  const name = row.thread?.display_name || row.thread?.title || row.thread_id;
  const state = {active:'进行中', running:'进行中', completed:'已完成', failed:'失败',
    aborted:'已中断', interrupted:'已中断', missing_end:timingLabels.missing_end}[row.turn_status] ?? '状态未知';
  const rates = row.turn_status !== 'missing_end' && ['measured', 'in_progress'].includes(row.timing_status)
    ? row.tokens_per_second : null;
  const tags = [state, row.routing_alert && '路由异常',
    !rates && row.turn_status !== 'missing_end' && (timingLabels[row.timing_status] ?? '计时未知')].filter(Boolean);
  const models = (row.models ?? []).map(m => m ?? '未知模型').join(' / ') || '未知模型';
  const heading = el('summary', [
    el('span', [el('strong', shortText(name)), el('small', time(row.at) + ' · ' + threadKind(row.thread))]),
    el('span', [el('span', models), el('small', row.tiers?.length ? rowTiers(row) : '档位未记录')]),
    el('span', [token(row.tokens, 'total_tokens') + ' Token', el('small', tags.join(' · '), row.routing_alert ? 'warn' : '')]),
    el('span', [throughputRate(rates?.output_tokens), el('small', '输出速度')]),
    el('span', [groupedCost(row.cost), el('small', row.cost?.reference_unpriced_records ? '美元已知小计' : '美元参考')]),
  ]);
  const detail = el('div', null, 'turn-detail');
  const disclosure = el('details', [heading, detail], 'history-row');
  let controller;
  const abort = () => controller?.abort();
  async function load(offset) {
    if (signal.aborted || !disclosure.open) return;
    abort();
    controller = new AbortController();
    const page = controller.signal;
    const params = {thread_id:row.thread_id, include_children:'false', limit:pageSize, offset,
      ...(row.turn_id ? {turn_id:row.turn_id} : {usage_id:row.id})};
    const target = el('div', '正在读取本轮响应…');
    const selected = integer(row.response_count) + ' / ' + integer(row.full_response_count);
    detail.replaceChildren(
      el('div', [turnDetails('计时与档位分段', row), el('small', '耗时 ' + turnElapsed(row)),
        ...throughputMetrics.map(([key, label]) => el('small',
          label + ' ' + throughputTokens(row.tokens, key) + ' Token · ' + throughputRate(rates?.[key])))], 'inline'),
      el('small', '筛中 ' + selected + ' 条响应。下表按本聊天整轮核对，含筛选范围外的响应。'), target);
    if (!row.thread_id || (!row.turn_id && row.id == null)) {
      target.textContent = '缺少唯一记录标识，无法核对响应。';
      return;
    }
    const scoped = {...params, scope:'response'};
    try {
      const data = await request('/responses', params, null, page);
      const routing = await request('/routing', scoped, null, page);
      const timing = await request('/speed/throughput', scoped, null, page);
      if (page.aborted) return;
      const prev = button('上一页', () => load(offset - pageSize));
      const next = button('下一页', () => load(offset + pageSize));
      prev.disabled = !offset;
      next.disabled = offset + data.items.length >= data.total;
      target.replaceChildren(turnResponseTable(data, routing, timing));
      if (offset || !next.disabled) target.append(el('div', [prev, '共 ' + integer(data.total) + ' 条', next], 'pager'));
    } catch (error) {
      if (!page.aborted) target.replaceChildren(shortText(error.message), button('重试', () => load(offset)));
    }
  }
  signal.addEventListener('abort', abort, {once:true});
  disclosure.ontoggle = () => {
    if (disclosure.open) void load(0);
    else { abort(); detail.replaceChildren(); }
  };
  return disclosure;
}

function dashboardSummary(summary, data, signal, status) {
  $('#updated').textContent = '更新于 ' + time(data.as_of);
  if (data.health) {
    const [label, warn] = collectorStatus(data.health);
    $('#health').hidden = !warn;
    $('#health').textContent = label;
    $('#health').classList.toggle('warn', warn);
  }
  const current = data.usage, t = current?.tokens;
  const source = current && externalSourceSummary(current);
  summary.replaceChildren(...[
    data.stale && el('p', '当前为缓存结果，可稍后手动刷新。', 'warn'),
    el('div', ['today','week','month'].map(key => periodCard(key, data.periods?.[key])), 'periods'),
    status,
    t && el('div', [
      tile('范围总 Token', token(t, 'total_tokens'), integer(current.response_count) + ' 条响应'),
      tile('输入', token(t, 'input_tokens')), tile('输出', token(t, 'output_tokens')),
      tile('其中推理', token(t, 'reasoning_output_tokens')), cacheHitTile(t, current.response_count),
      costTile(current.cost ?? {}, '美元参考估值', signal),
    ], 'tiles current-usage'),
    source && el('small', '总量已含外部任务 · ' + source),
  ].filter(Boolean));
}

function dashboardHistory(data, signal) {
  const recent = data.recent;
  const offset = recent?.offset ?? 0;
  const move = delta => () => { pages.history = Math.max(0, offset + delta); render(); };
  const limit = recent?.limit ?? 5;
  const prev = button('上一页', move(-limit)), next = button('下一页', move(limit));
  prev.disabled = !offset;
  next.disabled = !recent?.has_more;
  for (const row of recent?.items ?? []) {
    if (row.thread_id && row.thread?.id === row.thread_id) threads.set(row.thread_id, row.thread);
  }
  if (active.thread_id) $('#scope').textContent = usageScope();
  const range = data.range;
  const bounds = range && (range.from != null || range.to != null)
    ? (range.from == null ? '最早' : time(range.from)) + (range.to == null ? ' 至今' : ' 至 ' + time(range.to) + ' 前') : periods[period];
  return el('section', [
    el('div', [el('h2', offset ? '轮次历史' : '最近 5 轮'), el('small', bounds),
      el('div', [navButton('groups', '分组统计'), navButton('turn-throughput', '任务吞吐'),
        navButton('response-throughput', '响应吞吐')], 'inline')], 'panel-head'),
    ...(recent?.items ?? []).map(row => historyRow(row, signal)),
    !recent?.items?.length && el('p', recent ? '此范围暂无任务记录。' : '轮次准备中。', 'meta'),
    el('div', [button('全部历史', () => { if (period !== 'all' || offset) selectPeriod('all'); }),
      (offset || recent?.has_more) && el('div', [prev, '第 ' + (offset / limit + 1) + ' 页', next], 'pager')], 'panel-head'),
  ], 'panel history');
}

function waitForRollup(delay, signal) {
  return new Promise(resolve => {
    function done() {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    }
    const timer = setTimeout(done, delay);
    signal.addEventListener('abort', done, {once:true});
  });
}

async function completeDashboard(read, params, signal) {
  const started = Date.now();
  let data;
  try {
    data = await read('/dashboard', {...params, complete:'true'});
  } catch (error) {
    // A running pre-upgrade Qt bridge still aborts transfers after eight seconds.
    // Check for a ready snapshot once without restarting the expensive request.
    if (signal.aborted || !pageVisible() || error.status !== 0) throw error;
    const elapsed = Date.now() - started;
    if (elapsed >= 58000) throw new Error('完整汇总读取超时。');
    if (elapsed < 7500) throw error;
    data = await read('/dashboard', params);
    if (data.pending && data.version !== '0.2.0') {
      throw new Error('完整汇总读取超时，请重新打开独立统计窗口后重试。');
    }
  }
  // 0.2.0 ignores complete and fills its cache in a background worker.
  for (const delay of [1000, 3000, 8000, 16000]) {
    if (data.pending !== true || data.version !== '0.2.0' || signal.aborted) break;
    await waitForRollup(delay, signal);
    if (signal.aborted || !pageVisible()) return;
    data = await read('/dashboard', params);
  }
  if (data.pending || !data.usage || !['today','week','month'].every(key => data.periods?.[key])) {
    throw new Error('完整汇总暂不可用。');
  }
  return data;
}

async function dashboardView(read, signal) {
  const params = usageParams();
  if (period === 'today') { delete params.from; delete params.to; }
  if (period === 'all') params.all_time = 'true';
  if (pages.history) params.offset = pages.history;
  const data = await read('/dashboard', params);
  if (signal.aborted) return [];
  const summary = el('div', null, 'dashboard-summary');
  const history = dashboardHistory(data, signal);
  const status = data.pending === true ? el('div', null, 'inline') : null;
  dashboardSummary(summary, data, signal, status);
  if (status) {
    status.setAttribute('role', 'status');
    const complete = async () => {
      if (signal.aborted || !pageVisible()) return;
      status.textContent = '汇总准备中，完成后自动显示。';
      try {
        const full = await completeDashboard(read, params, signal);
        if (signal.aborted || !pageVisible()) return;
        dashboardSummary(summary, full, signal);
        // Keep the exact disclosure nodes, including response pagination and in-flight reads.
        if (history.querySelector('.history-row[open]')) {
          history.querySelector('.panel-head small').append(' · 轮次读取于 ' + time(data.as_of));
        } else {
          history.replaceWith(dashboardHistory(full, signal));
        }
      } catch (error) {
        if (signal.aborted) return;
        status.replaceChildren(el('span', '汇总未完成。' + shortText(error.message, 180), 'warn'),
          button('重试汇总', complete));
      }
    };
    void complete();
  }
  return [summary, history];
}
