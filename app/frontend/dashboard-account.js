'use strict';
function accountBucketDetails(data) {
  const days = data?.buckets ?? data?.daily_usage;
  const available = Array.isArray(days) && days.length > 0;
  const rows = available ? days.map(day => {
    const total = day.tokens ?? day.totalTokens ?? day.total_tokens;
    return [day.startDate || day.date || day.day || '—', Number.isInteger(total) && total >= 0 ? integer(total) : '—'];
  }) : [];
  return el('details', [
    el('summary', '官方日用量覆盖'),
    data?.snapshot_at != null && el('small', `账户快照 ${time(data.snapshot_at)} · ${integer(data.bucket_count)} 个日桶`),
    el('p', '最近保存的账户日用量独立于所选时段。切日时区和设备归属待核实，未并入本地账本。', 'meta'),
    table(['账户日期', '官方 Token'], rows, '最近快照没有提供账户日用量。'),
  ]);
}

