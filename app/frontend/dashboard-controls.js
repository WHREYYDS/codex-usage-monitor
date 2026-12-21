'use strict';

function shortText(value, limit = 80, singleLine = true) {
  const text = String(value ?? '');
  const head = text.slice(0, limit).replace(/[\uD800-\uDBFF]$/, '');
  return (singleLine ? head.replace(/\s+/gu, ' ').trim() : head) + (text.length > limit ? '…' : '');
}

function option(label, value) {
  return new Option(shortText(label, 120), value);
}

let activePopup = null, controlId = 0;

function closePagePopup(focus = false) {
  activePopup?.close(focus);
}

function positionPagePopup(trigger, popup, width) {
  const rect = trigger.getBoundingClientRect();
  const available = document.documentElement.clientWidth;
  popup.style.width = `${Math.min(width, available - 24)}px`;
  popup.style.left = `${Math.max(12, Math.min(rect.left, available - Math.min(width, available - 24) - 12))}px`;
  popup.style.top = '0';
  popup.hidden = false;
  const height = popup.getBoundingClientRect().height;
  const below = innerHeight - rect.bottom - 12;
  popup.style.top = `${Math.max(12, below >= height || below >= rect.top - 12 ? rect.bottom + 4 : rect.top - height - 4)}px`;
  popup.style.maxHeight = `${innerHeight - parseFloat(popup.style.top) - 12}px`;
}

function chatPicker(field, container, searchable = true) {
  const trigger = container.querySelector('.chat-trigger');
  const popup = container.querySelector('.chat-popup');
  const search = container.querySelector('.chat-search');
  const list = container.querySelector('.chat-options');
  const count = container.querySelector('.chat-count');
  field.hidden = true;
  field.tabIndex = -1;
  field.dataset.pagePicker = 'true';
  search.hidden = !searchable;
  count.hidden = !searchable;
  let entries = [], matched = [], activeIndex = 0;
  const focusTarget = searchable ? search : list;
  list.tabIndex = -1;

  function close(focus = false) {
    popup.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    focusTarget.removeAttribute('aria-activedescendant');
    list.replaceChildren();
    entries = matched = [];
    if (activePopup?.popup === popup) activePopup = null;
    if (focus) trigger.focus();
  }

  function sync(reset = false) {
    if (reset || field.disabled) close();
    trigger.disabled = field.disabled;
    const label = shortText(field.selectedOptions[0]?.textContent ?? '请选择', 120);
    trigger.firstElementChild.textContent = label;
    trigger.title = label;
    const name = field.getAttribute('aria-label') || document.querySelector(`label[for="${trigger.id}"]`)?.firstChild?.textContent || '选择';
    trigger.setAttribute('aria-label', `${name.trim()} · ${label}`);
  }

  function activate(index) {
    activeIndex = Math.max(0, Math.min(index, matched.length - 1));
    [...list.children].forEach((node, i) => node.classList.toggle('is-active', i === activeIndex && matched.length > 0));
    const node = list.children[activeIndex];
    if (node && matched.length) {
      focusTarget.setAttribute('aria-activedescendant', node.id);
      node.scrollIntoView({block: 'nearest'});
    } else focusTarget.removeAttribute('aria-activedescendant');
  }

  function choose(index) {
    const item = matched[index];
    if (!item) return;
    field.value = item.value;
    sync();
    close(true);
    field.dispatchEvent(new Event('change', {bubbles: true}));
  }

  function filter(highlight = field.value) {
    const query = search.value.trim().toLocaleLowerCase();
    matched = entries.filter((item) => !query || item.search.includes(query));
    const fragment = document.createDocumentFragment();
    matched.forEach((item, index) => {
      const node = button(item.label, () => choose(index));
      node.id = `${list.id}-${index}`;
      node.className = 'chat-option';
      node.setAttribute('role', 'option');
      node.setAttribute('aria-selected', String(item.value === field.value));
      node.tabIndex = -1;
      fragment.append(node);
    });
    if (!matched.length) fragment.append(el('span', '没有匹配选项', 'chat-empty'));
    list.replaceChildren(fragment);
    count.textContent = `${matched.filter((item) => item.value).length} 个聊天`;
    activate(query ? 0 : Math.max(0, matched.findIndex(item => item.value === highlight)));
  }

  function readOptions() {
    entries = [...field.options].filter((item) => !item.disabled).map((item) => {
      const label = shortText(item.textContent, 120);
      return {value: item.value, label, search: `${label} ${item.value}`.toLocaleLowerCase()};
    });
  }

  async function updateProjects(opened) {
    const isOpen = () => activePopup === opened;
    count.hidden = true;
    try {
      const updated = await refreshProjectChoices(isOpen);
      if (!updated || !isOpen()) return;
      const highlighted = matched[activeIndex]?.value;
      const previous = entries;
      readOptions();
      if (entries.length === previous.length && entries.every((item, i) =>
        item.value === previous[i].value && item.label === previous[i].label)) return;
      filter(entries.some(item => item.value === highlighted) ? highlighted : field.value);
      positionPagePopup(trigger, popup, 300);
    } catch {
      if (!isOpen()) return;
      count.textContent = '项目更新失败，保留原列表。重新展开可重试。';
      count.hidden = false;
    }
  }

  function open() {
    if (field.disabled) return;
    closePagePopup();
    readOptions();
    search.value = '';
    search.maxLength = 160;
    list.style.maxHeight = `${Math.max(80, Math.min(260, innerHeight - 150))}px`;
    popup.hidden = false;
    filter();
    positionPagePopup(trigger, popup, searchable ? 420 : 300);
    activePopup = {popup, container, close};
    trigger.setAttribute('aria-expanded', 'true');
    focusTarget.focus();
    if (field === projectField) void updateProjects(activePopup);
  }

  trigger.onclick = () => popup.hidden ? open() : close(true);
  trigger.onkeydown = (event) => {
    if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(event.key)) {
      event.preventDefault();
      open();
    }
  };
  popup.onkeydown = (event) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      activate(activeIndex + (event.key === 'ArrowDown' ? 1 : -1));
    } else if (event.key === 'Home' || event.key === 'End') {
      if (!searchable || event.target !== search) {
        event.preventDefault();
        activate(event.key === 'Home' ? 0 : matched.length - 1);
      }
    } else if (event.key === 'Enter') {
      event.preventDefault();
      choose(activeIndex);
    } else if (event.key === 'Tab') close();
  };
  search.oninput = () => filter();
  field.addEventListener('change', () => sync());
  sync();
  return {sync, close};
}

function enhanceSelect(field) {
  const container = el('div', null, 'chat-picker');
  const id = `page-select-${++controlId}`;
  container.innerHTML = `<button id="${id}" class="chat-trigger" type="button" role="combobox" aria-expanded="false" aria-haspopup="listbox" aria-controls="${id}-list"><span></span><span aria-hidden="true">⌄</span></button><div class="chat-popup" hidden><input class="chat-search" type="search" aria-label="搜索选项" autocomplete="off"><div id="${id}-list" class="chat-options" role="listbox"></div><small class="chat-count"></small></div>`;
  field.replaceWith(container);
  container.prepend(field);
  const label = container.closest('label');
  if (label) label.htmlFor = id;
  const picker = chatPicker(field, container, false);
  chatPickers.set(field, picker);
}

function parseCalendar(value, withTime = false) {
  const match = (withTime ? /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})$/ : /^(\d{4})-(\d{2})-(\d{2})$/).exec(value);
  if (!match) return null;
  const [, year, month, day, hour = '00', minute = '00'] = match;
  const y = +year, m = +month, d = +day, h = +hour, min = +minute;
  if (y < 1 || m < 1 || m > 12 || d < 1 || h > 23 || min > 59) return null;
  const date = new Date(0);
  date.setUTCFullYear(y, m - 1, d);
  date.setUTCHours(h, min, 0, 0);
  if (date.getUTCFullYear() !== y || date.getUTCMonth() !== m - 1 || date.getUTCDate() !== d) return null;
  return {year: y, month: m, day: d, hour: h, minute: min, date: value.replace(' ', 'T')};
}

function validateCalendar(field) {
  const valid = !field.value ? !field.required : Boolean(parseCalendar(field.value, field.dataset.calendar === 'datetime'));
  const message = valid ? '' : field.value ? (field.dataset.calendar === 'datetime' ? '请输入有效的北京时间：YYYY-MM-DD HH:mm。' : '请输入有效日期：YYYY-MM-DD。') : '请选择日期和时间。';
  field.setCustomValidity(message);
  field.setAttribute('aria-invalid', String(!valid));
  const error = field.parentElement.querySelector('.date-error');
  if (error) { error.textContent = message; error.hidden = valid; }
  return valid;
}

function calendarIso(field) {
  if (!validateCalendar(field)) return null;
  const parsed = parseCalendar(field.value, true);
  return parsed ? `${parsed.date}:00+08:00` : null;
}

function datePicker(field) {
  let withTime = field.dataset.calendar === 'datetime';
  const container = el('div', null, 'date-control');
  container.hidden = field.hidden;
  field.hidden = false;
  field.type = 'text';
  field.autocomplete = 'off';
  field.placeholder = withTime ? 'YYYY-MM-DD HH:mm' : 'YYYY-MM-DD';
  field.maxLength = 32;
  field.dataset.pagePicker = 'true';
  const id = `page-date-${++controlId}`;
  const trigger = button('▦', () => popup.hidden ? open() : close(true));
  trigger.className = 'date-trigger';
  trigger.setAttribute('aria-label', `打开${field.getAttribute('aria-label') || field.closest('label')?.textContent || '日期'}日历`);
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.setAttribute('aria-expanded', 'false');
  trigger.setAttribute('aria-controls', id);
  const popup = el('div', null, 'calendar-popup');
  popup.id = id;
  popup.hidden = true;
  popup.setAttribute('role', 'dialog');
  popup.setAttribute('aria-label', withTime ? '选择北京时间' : '选择日期');
  const error = el('small', null, 'date-error');
  error.id = `${id}-error`;error.hidden = true;error.setAttribute('role', 'alert');
  field.setAttribute('aria-describedby', error.id);
  field.replaceWith(container);
  container.append(field, trigger, error, popup);
  const pad = (n) => String(n).padStart(2, '0');
  const dateValue = (y, m, d) => `${String(y).padStart(4, '0')}-${pad(m)}-${pad(d)}`;
  let year, month, chosen, hour, minute;
  function close(focus = false) {
    popup.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (activePopup?.popup === popup) activePopup = null;
    if (focus) trigger.focus();
  }
  function commit(value) {
    field.value = value;
    validateCalendar(field);
    close(true);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function drawCalendar() {
    const previous = button('‹', () => move(-1)), next = button('›', () => move(1));
    previous.setAttribute('aria-label', '上个月');next.setAttribute('aria-label', '下个月');
    const heading = el('input');
    heading.type = 'text';heading.value = `${String(year).padStart(4, '0')}-${pad(month)}`;
    heading.maxLength = 7;heading.setAttribute('aria-label', '日历年月 YYYY-MM');
    const jump = () => {
      if (!/^\d{4}-\d{2}$/.test(heading.value) || !parseCalendar(heading.value + '-01')) { heading.setAttribute('aria-invalid','true'); return; }
      [year, month] = heading.value.split('-').map(Number);drawCalendar();
    };
    heading.onkeydown = (event) => { if (event.key === 'Enter') { event.preventDefault();jump(); } };
    const header = el('div', [previous, heading, button('转到', jump), next], 'calendar-header');
    const grid = el('div', null, 'calendar-grid');
    for (const day of ['一','二','三','四','五','六','日']) grid.append(el('small', day));
    const first = new Date(0);first.setUTCFullYear(year, month - 1, 1);
    for (let i = 0; i < (first.getUTCDay() + 6) % 7; i++) grid.append(el('span'));
    for (let day = 1; day <= 31 && parseCalendar(dateValue(year, month, day)); day++) {
      const value = dateValue(year, month, day);
      const cell = button(String(day), () => { if (!withTime) commit(value);else { chosen = value;drawCalendar(); } });
      cell.dataset.date = value;cell.setAttribute('aria-label', value);
      cell.setAttribute('aria-pressed', String(chosen === value));
      cell.onkeydown = (event) => {
        const offset = {ArrowLeft:-1,ArrowRight:1,ArrowUp:-7,ArrowDown:7}[event.key];
        if (!offset) return;
        event.preventDefault();
        const target = new Date(`${value}T00:00:00Z`);target.setUTCDate(target.getUTCDate() + offset);
        const targetValue = target.toISOString().slice(0,10);
        if (!parseCalendar(targetValue)) return;
        year = target.getUTCFullYear();month = target.getUTCMonth()+1;drawCalendar();
        popup.querySelector(`[data-date="${targetValue}"]`)?.focus();
      };
      grid.append(cell);
    }
    popup.replaceChildren(header, grid);
    if (withTime) {
      const timeInput = (label, value, update) => {
        const input = el('input');input.type='text';input.inputMode='numeric';input.maxLength=2;
        input.value=value;input.setAttribute('aria-label',label);input.oninput=()=>update(input.value);
        return el('label',[label,input]);
      };
      const apply = button('应用时间', () => {
        const value = `${chosen}T${pad(hour)}:${pad(minute)}`;
        if (!/^\d{1,2}$/.test(hour) || !/^\d{1,2}$/.test(minute) || !parseCalendar(value,true)) {
          popup.querySelector('.calendar-time-error').textContent='小时须为 00–23，分钟须为 00–59。';return;
        }
        commit(value);
      });
      popup.append(el('div',[timeInput('时（北京）',hour,(v)=>hour=v),timeInput('分',minute,(v)=>minute=v),apply],'calendar-time'),el('small','','calendar-time-error'));
      popup.querySelector('.calendar-time').onkeydown = (event) => {
        if (event.key === 'Enter') { event.preventDefault(); apply.click(); }
      };
    }
    popup.append(el('div', [button('清空', () => commit('')),button('关闭',()=>close(true))], 'inline'));
  }
  function move(offset) {
    const index = (year - 1) * 12 + month - 1 + offset;
    if (index < 0 || index >= 9999 * 12) return;
    year = Math.floor(index / 12) + 1;month = index % 12 + 1;drawCalendar();
  }
  function open() {
    closePagePopup();
    withTime = field.dataset.calendar === 'datetime';
    popup.setAttribute('aria-label', withTime ? '选择北京时间' : '选择日期');
    const now = new Date(Date.now()+8*3600000).toISOString().slice(0,16);
    const parsed = parseCalendar(field.value, withTime) || parseCalendar(now, true);
    if (!field.value && field.name) parsed.hour = parsed.minute = 0;
    year=parsed.year;month=parsed.month;chosen=dateValue(year,month,parsed.day);hour=pad(parsed.hour);minute=pad(parsed.minute);
    drawCalendar();positionPagePopup(trigger,popup,310);
    activePopup={popup,container,close};trigger.setAttribute('aria-expanded','true');
    popup.querySelector(`[data-date="${chosen}"]`)?.focus();
  }
  field.addEventListener('input',()=>validateCalendar(field));
  field.addEventListener('change',()=>{ if(validateCalendar(field)) field.value=field.value.replace(' ','T'); });
  field.addEventListener('invalid',(event)=>{event.preventDefault();validateCalendar(field);});
  field.addEventListener('keydown',(event)=>{if(event.altKey&&event.key==='ArrowDown'){event.preventDefault();open();}});
}

function enhanceControls() {
  document.querySelectorAll('form').forEach((form) => { form.noValidate = true; });
  for (const [field, picker] of chatPickers) {
    if (!field.isConnected) { picker.close();chatPickers.delete(field); }
    else picker.sync();
  }
  document.querySelectorAll('select:not([data-page-picker])').forEach(enhanceSelect);
  document.querySelectorAll('input[data-calendar]:not([data-page-picker])').forEach(datePicker);
}

document.addEventListener('pointerdown',(event)=>{
  if(activePopup&&!activePopup.container.contains(event.target))closePagePopup();
},true);
document.addEventListener('keydown',(event)=>{
  if(event.key==='Escape'&&activePopup){event.preventDefault();event.stopPropagation();closePagePopup(true);}
},true);
document.addEventListener('focusin',(event)=>{
  if(activePopup&&!activePopup.container.contains(event.target))closePagePopup();
});
window.addEventListener('resize',()=>closePagePopup());
document.addEventListener('scroll',(event)=>{
  if(activePopup&&!activePopup.popup.contains(event.target))closePagePopup();
},true);

function el(tag, content, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  for (const child of [content].flat()) {
    if (child != null && child !== false) node.append(child instanceof Node ? child : shortText(child, 4096, false));
  }
  return node;
}

function button(label, action) {
  const node = el('button', label);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

function select(options, value) {
  const node = el('select');
  node.hidden = true;
  for (const [key, label] of options) node.add(option(label, key));
  node.value = value ?? '';
  return node;
}

function panel(title, ...content) {
  return el('section', [el('h2', title), ...content], 'panel');
}

function tile(label, value, detail) {
  return el('div', [el('small', label), el('strong', value), el('small', detail)], 'tile');
}

function cacheHitTile(tokens, recordCount) {
  const known = tokens?.cache_hit_known;
  const rate = known
    ? known.included_records > 0 && known.input_tokens > 0 ? percent(known.percent) : '—'
    : cacheHitRate(tokens);
  const partial = known?.excluded_records > 0 && rate !== '—';
  let detail, exact;
  if (!recordCount || known?.total_records === 0) {
    detail = '此范围暂无已采集记录。';
  } else if (known) {
    const coverage = `基于 ${integer(known.included_records)}/${integer(known.total_records)} 条计数完整记录，${integer(known.excluded_records)} 条未知未参与`;
    if (!known.included_records) {
      detail = `${coverage}；没有输入与缓存计数均完整的记录，无法计算。`;
    } else if (known.input_tokens === 0) {
      detail = `${coverage}；计数完整记录的输入为 0，无法计算。`;
    } else {
      const compact = new Intl.NumberFormat('zh-CN', {notation: 'compact', maximumFractionDigits: 1});
      const scope = known.excluded_records > 0 ? '已知部分' : '完整记录';
      detail = `${coverage}；${scope}输入 ${compact.format(known.input_tokens)} / 缓存 ${compact.format(known.cached_input_tokens)}`;
      exact = `${coverage}；${scope}输入 ${integer(known.input_tokens)} / 缓存 ${integer(known.cached_input_tokens)} Token`;
    }
  } else if (rate !== '—') {
    detail = `${token(tokens, 'cached_input_tokens')} 缓存命中 Token`;
  } else if (['input_tokens', 'cached_input_tokens'].some(key => tokens?.unknown_fields?.includes(key)) ||
      tokens?.input_tokens == null || tokens?.cached_input_tokens == null) {
    detail = '部分记录缺少输入或缓存计数，尚无可单独计算的完整记录统计。';
  } else {
    detail = '没有有效的输入 Token，无法计算命中率。';
  }
  const card = el('div', [el('small','缓存命中率'), el('strong',partial ? `约${rate}` : rate),
    details('计数明细',detail)], 'tile');
  card.title = exact ?? detail;
  return card;
}

function details(label, value) {
  return el('details', [el('summary', label), el('pre', value)]);
}

function costTotal(c) {
  if (!c || c.status === 'no_records') return '—';
  const amounts = c.amounts ?? (c.amount != null ? {[c.unit]: c.amount} : {});
  const text = Object.entries(amounts).map(([unit,value]) => unit === 'usd' ? usd(value) :
    unit === 'zero' ? '0' : `${number.format(value)} ${unit === 'credits' ? 'credits' : '额度参考值'}`).join(' · ');
  if (c.status === 'unpriced' || (!text && !c.priced_records)) return '未计价';
  return (text || '0') + (c.unpriced_records ? '（已知小计）' : '');
}

function groupedCost(cost) {
  const value = cost?.reference_usd ?? (cost?.unit === 'zero' ? 0 : cost?.usd);
  if (!Number.isFinite(value)) return '—';
  return value > 0 && value < 0.01 ? '<$0.01' : estimateDollars.format(value);
}

function tierAmounts(cost, intervalSeconds = null) {
  const value = cost?.amounts?.allowance_reference;
  const format = n => n == null ? '—' : n > 0 && n < 0.0001 ? '<0.0001' : throughputNumber.format(n);
  const allowance = format(value);
  const reference = cost?.reference_usd == null ? '—' : usd(cost.reference_usd);
  const note = (text, missing) => missing > 0
    ? el('div', [el('span', text), el('small', `${integer(missing)} 笔缺价`)], 'cost-breakdown') : text;
  const lines = [note(allowance, cost?.unpriced_records)];
  const speed = cost?.included_speed;
  if (speed?.accelerated_records > 0) {
    const multipliers = speed.multipliers.map(n => `${n}×`).join(' / ');
    lines.push(el('small', `${multipliers} · 比默认多 ${format(speed.extra_reference)}`));
  }
  if (speed?.assumed_standard_records) lines.push(el('small', `${integer(speed.assumed_standard_records)} 笔按默认估算`));
  const basis = cost?.rate_time_bases;
  if (speed && (basis?.earliest_reference || basis?.first_published_reference || basis?.missing_date)) {
    lines.push(el('small', '含历史参考价，生效日未确认'));
  }
  if (speed && intervalSeconds > 0 && value != null) {
    lines.push(el('small', `同期 ${format(value * 3600 / intervalSeconds)} / 小时`));
  }
  return [lines.length === 1 ? lines[0] : el('div', lines, 'cost-breakdown'), note(reference, cost?.reference_unpriced_records)];
}

function sourceCost(part, total) {
  const value = part.reference_usd;
  const known = Number.isFinite(value) && value >= 0;
  const share = known && Number.isFinite(total) && total > 0 && value <= total
    ? `（占已知美元参考 ${percent(value / total * 100)}）` : '';
  return [part.source, known ? `美元参考 ${usd(value)}${share}` : '美元参考 —',
    `原单位 ${costTotal(part)}`,
    part.user_zero_records && `${part.user_zero_records} 笔人工记零`,
    part.free_reviews && `${part.free_reviews} 笔免费安全审查`,
    part.unpriced_records && `${part.unpriced_records} 笔原单位未计价`].filter(Boolean).join(' · ');
}

function pricingStatusText(state) {
  const errors = state.errors ?? {};
  const unavailable = state.available === false || Object.values(errors).includes('rate_history_unavailable');
  const sources = {subscription:'订阅', personal:'个人套餐', api:'API', deepseek:'DeepSeek',
    api_long:'API 长上下文', context:'长上下文规则'};
  const lines = [
    state.running && '正在检查官方价卡…',
    unavailable && '历史价卡不可用，缺价记录无法折算。',
    !unavailable && state.recovery === 'last_good' && '已恢复最近一次有效价卡。',
    state.checked_at && `最近检查 ${time(state.checked_at)}`,
    state.updated_at && `规则更新 ${time(state.updated_at)}`,
  ];
  const warnings = state.coverage_warnings ?? {};
  for (const [name, entries] of Object.entries(warnings)) {
    if (Array.isArray(entries) && entries.length) {
      const label = sources[name] ?? name;
      const gap = /[a-z]$/i.test(label) ? ' ' : '';
      lines.push(`${label}${gap}价卡覆盖不全，以下型号或档位沿用旧报价或缺价：${entries.join('、')}`);
    }
  }
  const failed = Object.keys(errors).filter(name => errors[name] !== 'rate_history_unavailable' &&
    !(errors[name] === 'missing_rows' && warnings[name]?.length));
  if (failed.length) lines.push(`未能更新：${failed.map(name => sources[name] ?? name).join('、')}`);
  return lines.filter(Boolean).join('\n');
}

function costTile(c, label, signal) {
  const lines = (c.sources ?? []).map(part => sourceCost(part, c.reference_usd));
  if (c.reference_unpriced_records) lines.unshift(`美元估值仅含可折算记录，${integer(c.reference_unpriced_records)} 笔未折算。`);
  if (c.unconfirmed_long_context_records) lines.push(`未折算记录中，${integer(c.unconfirmed_long_context_records)} 笔无法确认当时适用的长上下文规则。`);
  for (const [reason,count] of Object.entries(c.unpriced_reasons ?? {})) {
    lines.push(`${unpricedLabels[reason] ?? reason} · ${integer(count)} 笔`);
  }
  lines.push('套餐额度参考值以标准 credits 权重和套餐倍率估算。实际额度变化见额度页。');
  if (c.reference_usd != null) lines.unshift('美元参考估值 ' + usd(c.reference_usd));
  const pricing = el('details', [el('summary', '计价明细'), el('pre', lines.join('\n'))]);
  const status = el('pre');
  pricing.append(status);
  pricing.ontoggle = async () => {
    if (!pricing.open || signal?.aborted || status.textContent) return;
    try { status.textContent = pricingStatusText(await request('/pricing/status', {}, null, signal)); }
    catch { status.textContent = '官方价卡状态暂不可用。'; }
  };
  return el('div', [el('small', label + (c.reference_unpriced_records ? '（已知小计）' : '')), el('strong', groupedCost(c)), pricing], 'tile');
}

function table(head, rows, empty = '此范围暂无记录') {
  if (!rows.length) return el('p', empty, 'meta');
  const body = el('tbody', rows.map((row) => el('tr', row.map((v) => el('td', v)))));
  return el('div', el('table', [el('thead', el('tr', head.map((v) => {
    const th = el('th', v);
    th.scope = 'col';
    return th;
  }))), body]), 'scroll');
}

function pager(key, total, length, offset) {
  if (total <= pageSize && !offset) return null;
  const move = (delta) => () => {
    pages[key] = Math.max(0, offset + delta);
    render();
  };
  const prev = button('上一页', move(-pageSize));
  const next = button('下一页', move(pageSize));
  prev.disabled = offset === 0;
  next.disabled = offset + length >= total;
  return el('div', [prev, `${length ? offset + 1 : 0}–${offset + length} / ${integer(total)}`, next], 'pager');
}
