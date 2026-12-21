'use strict';
const throughputMetrics = [
  ['output_tokens', '输出'],
  ['reasoning_output_tokens', '推理'],
  ['total_tokens', '总量'],
];
const timingLabels = {
  user_assumed_zero: '按用户决定记零，缺少实测用量',
  measured: '已计时',
  unfinished_turn: '任务尚未完成',
  missing_end: '缺少结束记录',
  missing_turn_bounds: '缺少有效的任务起止时间',
  partial_selection: '筛选只覆盖部分任务，缺少对应耗时',
  missing_response_bounds: '响应缺少完整起止时间',
  no_effective_time: '无有效计速时间',
};
const throughputNumber = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 4});
const throughputRate = (v) => v == null ? '—' : `${throughputNumber.format(v)} tok/s`;
const duration = (v) => v == null ? '—' : `${throughputNumber.format(v)} 秒`;
const throughputTokens = (tokens, key) =>
  tokens.unknown_fields?.includes(key) && !tokens[key] ? '计数缺失' : token(tokens, key);

function rowTiers(row) {
  const names = row.tiers.map(tierLabel).join(' / ');
  return `${row.timing_status === 'partial_selection' ? '筛中' : '记录'}档位 ${names}`;
}

function turnElapsed(row) {
  const value = row.effective_duration_seconds ?? row.duration_seconds;
  if (value == null) return '—';
  if (row.effective_duration_seconds == null) return `全程 ${duration(value)}`;
  return row.timing_status === 'partial_selection' ? `完整任务计速 ${duration(value)}` : duration(value);
}

function turnTimingLines(row) {
  const evidence = row.wait_adjustment;
  const lines = [
    `全程耗时 ${duration(row.duration_seconds)}`,
    `已扣除（去重） ${duration(row.excluded_wait_seconds)}`,
    `计速耗时 ${duration(row.effective_duration_seconds)}`,
  ];
  if (row.timing_status === 'partial_selection') lines.push('以上为整轮耗时，所选部分不计算速度。');
  if (!evidence) return [...lines, '未提供扣除明细。'];
  if (evidence.tool_wait_seconds != null || evidence.request_gap_seconds != null) {
    lines.push(`配对工具等待扣除 ${duration(evidence.tool_wait_seconds)}`,
      `入账请求间隔另扣 ${duration(evidence.request_gap_seconds)} · ${integer(evidence.request_gap_count)} 段`,
      `原生响应计时覆盖 ${integer(evidence.timed_responses)} / ${integer(evidence.total_responses)} 笔（整轮）`);
    if (evidence.request_gap_seconds > 0) lines.push('请求间隔内可能有重试或调度。');
  } else {
    lines.push(evidence.basis === 'matched_tool_call_and_output_timestamps'
      ? '旧版按配对工具调用与返回时间扣除，未提供分项。' : '未提供工具等待和请求间隔分项。');
  }
  if (evidence.reply_wait_seconds > 0) lines.push(`等待用户回复 ${duration(evidence.reply_wait_seconds)}（根据最后活动估算）`);
  if (evidence.gateway_only_spans > 0) lines.push(`保留 ${integer(evidence.gateway_only_spans)} 段仅网关记录的请求耗时，未增加账目 Token。`);
  if (evidence.interrupted_tail_seconds > 0) lines.push(`中断前未入账尾段 ${duration(evidence.interrupted_tail_seconds)}（根据最后活动估算）`);
  if (evidence.matched_calls != null) {
    lines.push(`工具调用配对 ${integer(evidence.matched_calls)} · 缺端点 ${integer(evidence.incomplete_calls)} · 不明确 ${integer(evidence.ambiguous_calls)}`);
  }
  if (evidence.model_overlap_seconds != null) lines.push(`模型重叠保留 ${duration(evidence.model_overlap_seconds)}`);
  return lines;
}

function turnSpeedLines(row) {
  const {peer_poll_seconds: seconds, peer_poll_requests: requests} = row.wait_adjustment ?? {};
  const lines = [];
  if (seconds > 0 || requests > 0) {
    lines.push(`重复检查其他会话且无新进展 · ${integer(requests)} 次请求 · 已扣除 ${duration(seconds)}`);
  }
  if (row.speed_tokens && row.timing_status !== 'partial_selection') {
    const counts = throughputMetrics.map(([key, name]) => `${name} ${throughputTokens(row.speed_tokens, key)}`);
    lines.push(`计速 Token · ${counts.join(' · ')}（用量照常入账）`);
  }
  return lines;
}

function turnDetails(label, row) {
  const lines = [
    `任务 ${shortText(row.turn_id ?? '未知', 120)}`,
    `开始 ${time(row.started_at)}`, `结束 ${time(row.completed_at)}`,
    ...turnTimingLines(row), ...turnSpeedLines(row),
  ];
  if (row.tier_segments?.length) {
    lines.push(row.timing_status === 'partial_selection' ? '筛中的档位分段（按记录顺序）' : '档位分段（按记录顺序）');
    for (const segment of row.tier_segments) {
      lines.push(`${shortText(segment.model ?? '未知模型')} · ${tierLabel(segment.tier)} · ${integer(segment.response_count)} 条请求 · ${token(segment.tokens, 'total_tokens')} Token`);
    }
  }
  // Bound individual labels, not the entire segment list or the prior timing evidence.
  const text = el('pre');
  text.textContent = lines.join('\n');
  return el('details', [el('summary', label), text]);
}

function throughputRow(row, isTurn) {
  const thread = row.thread;
  const title = threadName(thread);
  const kind = thread.is_subagent ? `子 Agent · 父聊天 ${thread.parent_title ?? '未知'}` : threadKind(thread);
  const identity = el('div', [
    button(title, () => drillIntoThread(row.thread_id, thread)),
    el('small', kind),
  ], 'thread-identity');
  const names = row.models.map((name) => name ?? '未知模型').join(' / ');
  const model = row.tiers?.length ? el('div', [el('span', names), el('small', rowTiers(row))], 'model-status') : names;
  const metrics = throughputMetrics.map(([key]) => el('div', [
    el('span', throughputTokens(row.tokens, key)),
    el('small', throughputRate(row.timing_status === 'measured' ? row.tokens_per_second[key] : null)),
  ], 'throughput-values'));
  const basis = {
    task_lifecycle_log_timestamps: '任务起止日志',
    gateway_request_to_response_completed: '采集通道请求至响应完成',
  }[row.time_basis] ?? '缺少完整计时';
  const timing = el('div', [
    el('span', isTurn ? turnElapsed(row) : duration(row.duration_seconds)),
    !isTurn && el('small', basis),
  ], 'throughput-values');
  const state = el('div', [
    el('span', timingLabels[row.timing_status] ?? '计时状态未知'),
    isTurn && el('small', `筛中 ${integer(row.response_count)} / ${integer(row.full_response_count)} 条`),
  ], 'throughput-values');
  const source = isTurn ? turnDetails('查看', row) : details('查看', [
    `响应 ${row.response_id ?? '旧格式记录'}`, `任务 ${row.turn_id ?? '未知'}`,
    `来源 ${row.source_path ?? '未知'} · ordinal ${row.source_ordinal ?? '—'}`,
  ].join('\n'));
  return [time(row.at), identity, model, ...metrics, timing, state, source];
}

async function throughputView(read, scope) {
  const key = `${scope}-throughput`;
  const isTurn = scope === 'turn';
  const params = usageParams();
  const data = await read('/speed/throughput', {...params, scope, limit: pageSize, offset: pages[key] ?? 0});
  const {summary} = data;
  const statuses = Object.entries(summary.timing_counts).map(([status, count]) =>
    `${timingLabels[status] ?? '计时状态未知'} ${integer(count)}`);
  const kind = isTurn ? '任务' : '响应';
  return [
    panel('筛选范围内的加权吞吐',
      el('p', [`${integer(data.total)} ${isTurn ? '轮任务' : '条响应'}`, ...statuses].join(' · '), 'meta'),
      el('div', throughputMetrics.map(([metric, label]) => {
        const weighted = summary.weighted[metric];
        const observed = data.total ? throughputTokens(summary.tokens, metric) : '—';
        const basis = weighted.measured_units
          ? `计速口径 ${integer(weighted.tokens)} Token ÷ ${duration(weighted.duration_seconds)} · ${integer(weighted.measured_units)} ${isTurn ? '轮' : '条'}`
          : '缺少同时具备完整计时和计数的记录';
        return tile(`${label}吞吐`, throughputRate(weighted.tokens_per_second), `筛选范围 ${observed} Token · ${basis}`);
      }), 'tiles'),
      details('测速口径', [isTurn
        ? '表中 Token 为账目用量。仅重复检查其他会话且无新进展的请求照常入账，计速时排除其 Token 和耗时。其余请求保留网络和模型耗时。请求间隔可能包含重试或调度，重叠时段只扣一次。同轮三项速率共用计速耗时。加权速率为全部分页的计速 Token 合计除以对应计速耗时合计。'
        : summary.timing_counts.measured
          ? '已采集完整起止的响应按请求至响应完成计时，包含网络和服务端等待。缺少计时的记录仍显示 Token 数。'
          : '此筛选范围暂无可计时的响应。缺少起止的记录仍可查看 Token 数。',
      '推理 Token 是输出的一部分。总 Token 为输入（含缓存）加输出。日期筛选按用量记录时间。'].join('\n')),
      cache(data)),
    panel(`${kind}吞吐明细`,
      table([isTurn ? '末条记录时间' : '记录时间', '聊天 / Agent / 外部任务', '模型', '输出 Token / 吞吐', '推理 Token / 吞吐',
        '总 Token / 吞吐', isTurn ? '计速耗时' : '耗时与依据', '计时状态', '明细'],
      data.items.map((row) => throughputRow(row, isTurn))),
      pager(key, data.total, data.items.length, data.offset)),
  ];
}
