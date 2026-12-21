'use strict';

const $ = (selector) => document.querySelector(selector);
const filters = $('#filters');
const speedFilters = $('#speed-filters');
const projectField = filters.elements.project_id;
const chatField = filters.elements.thread_id;
const speedChat = speedFilters.elements.thread_id;
const includeChildren = filters.elements.include_children;
const applyFilters = filters.querySelector('button[type=submit]');
const applySpeedFilters = speedFilters.querySelector('button[type=submit]');
const results = $('#results');
const notice = $('#notice');
const number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
const date = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'medium', hour12: false,
});
const integer = (v) => v == null ? '—' : number.format(v);
const time = (v) => v == null ? '—' : date.format(v * 1000);
const percent = (v) => v == null ? '—' : `${integer(v)}%`;
const bytes = (v) => v == null ? '—' : `${integer(v / 1048576)} MiB`;
const usd = (v) => v == null ? '未知' : new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', maximumFractionDigits: 6,
}).format(v);
const speed = (v) => v == null ? '—' : `${integer(v)} tok/s`;
const token = (tokens, key) => `${integer(tokens[key])}${tokens.unknown_fields?.includes(key) ? '（已知小计）' : ''}`;
const overviewToken = (tokens, key) =>
  !tokens[key] && tokens.unknown_fields?.includes(key) ? '—' : integer(tokens[key]);
const estimateDollars = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'});

function cacheHitRate(tokens) {
  const input = tokens?.input_tokens, cached = tokens?.cached_input_tokens;
  if (['input_tokens', 'cached_input_tokens'].some(key => tokens?.unknown_fields?.includes(key)) ||
      !Number.isFinite(input) || !Number.isFinite(cached) || input <= 0 || cached < 0 || cached > input) return '—';
  // Ratios of complete totals also work for old/raw responses without a rate field.
  return percent(cached / input * 100);
}

const tierNames = {standard:'默认', fast:'快速', ultrafast:'极速', auto:'自动',
  batch:'批处理', flex:'弹性', unknown:'未记录', other:'其他'};
const tierGroups = [['tier', '按档位'], ['model_tier', '模型 × 档位']];
const isTierGroup = key => key === 'tier' || key === 'model_tier';
let tierAvailable = false;
function tierLabel(raw) {
  const key = typeof raw === 'string' ? raw.trim().toLowerCase() || 'unknown' : 'unknown';
  if (key === 'default') return tierNames.standard;
  if (key === 'priority') return tierNames.fast;
  return Object.hasOwn(tierNames, key) ? tierNames[key] : tierNames.other;
}

function groupLabel(grouping, key) {
  if (grouping === 'tier') return tierLabel(key);
  if (grouping === 'model_tier') return `${key?.[0] ?? '未知模型'} · ${tierLabel(key?.[1])}`;
  return key ?? '未知模型';
}

const unpricedLabels = {
  rate_history_unavailable: '历史价卡不可用',
  historical_long_context_unconfirmed:'该模型在请求当时的长上下文倍率未确认',
  unknown_billing_source:'扣费来源未确认', unknown_subscription_pool:'套餐内或另购 credits 未确认',
  historical_promotion_unconfirmed:'历史促销价未确认',no_official_rate:'官方价卡未列此模型',
  missing_date:'缺少计价时间',missing_long_context_price:'缺少长上下文报价',holiday_schedule_unknown:'节假日时段未确认',
  no_price_for_model_and_date: '型号或日期缺价',
  missing_token_breakdown: '缺少 Token 明细',
  unpriced_service_tier: '服务档位缺价',
  missing_cache_write_count: '缺少缓存写入计数',
  missing_cache_write_price: '缺少缓存写入价格',
  cache_components_exceed_input: '缓存计数超过输入',
};

let requestId = 0;
const pending = new Map();
const chatPickers = new Map();
let bridge, tab = 'usage', group = 'day', agentGroup = 'thread', active = {}, speedActive = {}, pages = {};
let renderController, candidateController;
let filtersOpen = false, nativeVisible = true;
const pageVisible = () => nativeVisible && !document.hidden;
const periods = {today: '今日', week: '本周', month: '本月', all: '全部历史', custom: '自定义'};
let period = 'today';
let stopAgentActivity;
let projects = new Map(), threads = new Map();
let globalChats = null, pendingChanges = [], metadataReady = false;
let candidateProject = null, candidateChats = [], drilledChild = null;
let draftChat = '', speedDraftChat = '';
const pageSize = 20;
const throughputTabs = {'turn-throughput': 'turn', 'response-throughput': 'response'};
const usesLedgerFilters = () => ['usage', 'groups', 'agents', 'routing'].includes(tab) || Boolean(throughputTabs[tab]);
let routingStatus = '', routingSelection = null, showRoutingDiagnostics = false;
let quotaGroup = 'thread', quotaWindow, quotaPeriod, showQuotaDetails = false;
let responseSelection = null, showBaselines = false;
