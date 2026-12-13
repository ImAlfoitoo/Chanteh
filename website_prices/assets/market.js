'use strict';
const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const make = (tag, css, text) => {
  const node = document.createElement(tag);
  if (css) node.className = css;
  if (text !== undefined) node.textContent = text;
  return node;
};
const number = (n, digits = 2) => Number.isFinite(n) ? n.toLocaleString('fa-IR', { maximumFractionDigits: digits }) : '—';
const price = n => number(n, n < 1 ? 8 : n < 10 ? 4 : 2);
const stamp = (time, options = { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' }) =>
  time && Number.isFinite(new Date(time).getTime()) ? new Date(time).toLocaleString('fa-IR', { timeZone: 'Asia/Tehran', ...options }) : '';
const normalize = s => s.toLowerCase().replace(/ي/g, 'ی').replace(/ك/g, 'ک').replace(/[\s‌-]/g, '');
const icons = { BTC: '₿', ETH: '♦', USDT: '₮', USD: '$', SOL: '≋', BNB: '◈', GOLD18: '◆', EMAMI: '◉', EUR: '€', DOGE: 'Ð', ADA: '₳' };
let rows = [], selected, view = 'all', days = 7, sort = '', direction = 1, historyId = 0;
let saved = new Set(), unit = 'toman', page = 'overview';
const label = () => unit === 'toman' ? 'تومان' : 'دلار';
const quote = row => unit === 'toman' && row.toman >= 1 ? number(row.toman,0) : price(row[unit]);
try { saved = new Set(JSON.parse(localStorage.getItem('chanteh-market') || '[]')); } catch { /* Storage is optional. */ }

function icon(row) {
  const span = make('span', 'icon', icons[row.code] || row.code[0]);
  span.dataset.code = row.code;
  span.setAttribute('aria-hidden', 'true');
  return span;
}
function change(row) {
  const n = row.change;
  if (!Number.isFinite(n)) return make('span', 'change missing', '—');
  const badge = make('span', n < 0 ? 'change down' : 'change');
  badge.textContent = Number.isFinite(n) ? `${n < 0 ? '↘ −' : n > 0 ? '↗ +' : ''}${number(Math.abs(n))}٪` : '—';
  return badge;
}
function spark(values) {
  if (!Array.isArray(values) || values.length < 2 || !values.every(Number.isFinite)) return '';
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const line = document.createElementNS(svg.namespaceURI, 'polyline');
  const min = Math.min(...values), span = Math.max(...values) - min;
  svg.setAttribute('viewBox', '0 0 130 36');
  svg.setAttribute('aria-hidden', 'true');
  line.setAttribute('points', values.map((v,i) => `${i * 130 / (values.length - 1)},${span ? 33 - (v - min) * 30 / span : 18}`).join(' '));
  line.setAttribute('fill', 'none');
  line.setAttribute('stroke', values.at(-1) < values[0] ? '#ce3355' : '#07996d');
  line.setAttribute('stroke-width', '1.8');
  svg.append(line);
  return svg;
}
function highlights() {
  const codes = ['crypto-BTC', 'iran-USD', 'iran-GOLD18', 'crypto-ETH'];
  const items = codes.map(id => rows.find(row => row.id === id)).filter(Boolean);
  for (const row of rows) if (items.length < 4 && !items.includes(row)) items.push(row);
  $('#highlights').replaceChildren(...items.map(row => {
    const tile = make('button', 'tile');
    const identity = make('span', 'identity');
    identity.append(icon(row), row.name);
    const amount = make('strong', '', quote(row));
    amount.append(make('small', '', ` ${label()}${row.stale ? ' · ذخیره‌شده' : row.simulated ? ' · نمونه' : ''}`));
    tile.append(identity, amount, change(row), spark(row.spark));
    tile.setAttribute('aria-pressed', String(row === selected));
    tile.onclick = () => {
      $('#query').value = '';
      setView('all', row);
      revealChart(true);
    };
    return tile;
  }));
}
function star(button, row) {
  const active = saved.has(row.id);
  button.textContent = active ? '★' : '☆';
  button.setAttribute('aria-pressed', String(active));
  button.setAttribute('aria-label', `${active ? 'حذف از منتخب‌ها' : 'افزودن به منتخب‌ها'}، ${row.name}`);
  button.onclick = event => {
    event.stopPropagation();
    if (active) saved.delete(row.id); else saved.add(row.id);
    try { localStorage.setItem('chanteh-market', JSON.stringify([...saved])); } catch { /* Keep in memory. */ }
    const index = all('.star').indexOf(button);
    renderList();
    star($('#save'), selected);
    if (index >= 0) (all('.star')[index] || all('.star').at(-1) || $('#query')).focus({ preventScroll: true });
  };
}
function matches(row) {
  return view === 'all' || row.group === view || (view === 'saved' && saved.has(row.id));
}
function renderList() {
  const term = normalize($('#query').value);
  const visible = rows.filter(row => matches(row) && normalize(row.name + row.code).includes(term));
  if (sort) visible.sort((a,b) => {
    if (!Number.isFinite(a[sort])) return Number.isFinite(b[sort]) ? 1 : 0;
    return Number.isFinite(b[sort]) ? direction * (a[sort] - b[sort]) : -1;
  });
  $('tbody').replaceChildren(...visible.map(row => {
    const tr = make('tr', row === selected ? 'selected' : '');
    const identity = make('button', 'identity');
    const name = make('span', '', row.name);
    name.append(make('small', '', row.code));
    identity.append(icon(row), name);
    identity.setAttribute('aria-pressed', String(row === selected));
    tr.onclick = () => {
      const index = all('tbody .identity').indexOf(identity);
      select(row);
      all('tbody .identity')[index]?.focus({ preventScroll: true });
      revealChart();
    };
    const amount = make('div');
    amount.append(make('bdi', '', quote(row)), make('small', '', label() + (row.stale ? ' · ذخیره‌شده' : row.simulated && !marketFeed.demo ? ' · نمونه' : '')));
    const button = make('button', 'star');
    star(button, row);
    for (const element of [identity, amount, change(row), button]) tr.insertCell().append(element);
    return tr;
  }));
  $('#empty').hidden = visible.length > 0;
  $('#empty').textContent = term ? 'نام یا نماد دیگری را امتحان کنید.' : view === 'saved' ? 'برای افزودن به منتخب‌ها، ستارهٔ کنار نام دارایی را بزنید.' : 'نرخی برای این بازار دریافت نشد.';
}
function revealChart(moveFocus = false) {
  if (moveFocus || matchMedia('(max-width:900px)').matches || $('#detail').getBoundingClientRect().top < 0) {
    $('#detail').focus({ preventScroll: true });
    $('#detail').scrollIntoView({ block: 'nearest' });
  }
}
function setView(next, row) {
  view = next;
  all('[data-view]').forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.view === view)));
  select(row || rows.find(matches) || selected || rows[0]);
}
function select(row) {
  if (!row) return;
  selected = row;
  highlights();
  renderList();
  $('#name').replaceChildren(icon(row), row.name);
  $('#symbol').textContent = row.code;
  star($('#save'), row);
  $('#value').replaceChildren(quote(row), make('small', '', ` ${label()}`));
  $('#delta').replaceChildren(change(row), make('small', '', '۲۴ ساعت'));
  $('#unit').textContent = `به ${label()}`;
  $('#source').textContent = [row.simulated ? 'نمونهٔ آموزشی' : row.source, row.stale ? 'ذخیره‌شده' : '', stamp(row.time), row.unit !== label() ? 'معادل با نرخ تبدیل فعلی' : ''].filter(Boolean).join(' · ');
  loadChart();
}

const canvas = $('canvas');
let points = [], cursor = -1, min, max, plotWidth;
async function loadChart() {
  const id = ++historyId;
  canvas.tabIndex = -1;
  canvas.setAttribute('aria-label', `نمودار ${selected.name}`);
  cursor = -1;
  points = [];
  $('#message').textContent = 'در حال دریافت نمودار…';
  $('#low').textContent = $('#high').textContent = '—';
  $('#readout').textContent = '';
  draw();
  let result;
  try { result = await marketFeed.history(selected, days); } catch { result = []; }
  if (id !== historyId) return;
  if (!Number.isFinite(selected[unit]) || result.length < 2 || result.at(-1)[0] <= result[0][0]) {
    $('#message').textContent = 'نمودار این دارایی در این بازه در دسترس نیست.';
    return;
  }
  points = result.map(([t,v]) => [t,v * (selected[unit] / selected.price)]);
  const values = points.map(p => p[1]);
  min = Math.min(...values);
  max = Math.max(...values);
  $('#low').textContent = price(min);
  $('#high').textContent = price(max);
  $('#message').textContent = '';
  canvas.tabIndex = 0;
  canvas.setAttribute('aria-label', `نمودار ${selected.name} در ${number(days)} روز، بررسی با کلیدهای جهت‌نما`);
  draw();
}
function draw() {
  const w = canvas.clientWidth, h = canvas.clientHeight, dpr = window.devicePixelRatio || 1;
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  if (!points.length || !w) return;
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.font = '12px Vazirmatn, Tahoma';
  ctx.fillStyle = getComputedStyle(canvas).getPropertyValue('--muted').trim();
  ctx.textAlign = 'right';
  const start = points[0][0], duration = points.at(-1)[0] - start;
  const pad = (max - min || max * .01) * .1;
  const top = max + pad, span = max - min + 2 * pad;
  const labels = Array.from({length: 5}, (_,i) => price(top - i * span / 4));
  plotWidth = w - Math.max(...labels.map(label => ctx.measureText(label).width)) - 20;
  const bottom = h - 34, height = bottom - 15;
  const x = t => 6 + (t - start) / duration * plotWidth;
  const y = n => 15 + height * (top - n) / span;
  for (const [i,label] of labels.entries()) {
    const yy = 15 + i * height / 4;
    ctx.fillText(label,w,yy + 4);
    ctx.fillRect(6,yy,plotWidth,.16);
  }
  const count = w < 400 ? 3 : 5;
  for (let i = 0; i < count; i++) {
    const t = start + duration * i / (count - 1);
    ctx.textAlign = !i ? 'left' : i === count - 1 ? 'right' : 'center';
    ctx.fillText(stamp(t,days === 1 ? {hour:'2-digit',minute:'2-digit'} : {day:'numeric',month:'short'}),x(t),h - 9);
  }
  const color = points.at(-1)[1] >= points[0][1] ? '#04986f' : '#c42c4e';
  ctx.strokeStyle = color;
  ctx.lineWidth = 2.4;
  ctx.lineJoin = 'round';
  ctx.beginPath();
  for (const [time,n] of points) ctx.lineTo(x(time),y(n));
  ctx.stroke();
  ctx.lineTo(plotWidth + 6,bottom);
  ctx.lineTo(6,bottom);
  const gradient = ctx.createLinearGradient(0,15,0,bottom);
  gradient.addColorStop(0,color+'50');
  gradient.addColorStop(1,color+'00');
  ctx.fillStyle = gradient;
  ctx.fill();
  const [t,n] = points.at(cursor);
  ctx.fillStyle = color;
  if (cursor >= 0) ctx.fillRect(x(t),15,1,height);
  ctx.beginPath();
  ctx.arc(x(t),y(n),4.5,0,Math.PI * 2);
  ctx.fill();
  $('#readout').textContent = `${stamp(t)} · ${price(n)} ${label()}`;
}
new ResizeObserver(draw).observe($('#plot'));
document.addEventListener('themechange',draw);
document.fonts.ready.then(draw);
function inspect(event) {
  if (!points.length) return;
  const ratio = (event.clientX - canvas.getBoundingClientRect().left - 6) / plotWidth;
  const target = points[0][0] + ratio * (points.at(-1)[0] - points[0][0]);
  cursor = points.reduce((best,p,i) => Math.abs(p[0]-target) < Math.abs(points[best][0]-target) ? i : best,0);
  draw();
}
canvas.onpointermove = canvas.onpointerdown = inspect;
canvas.onpointerleave = event => { if (event.pointerType === 'mouse') { cursor = -1; draw(); } };
canvas.onkeydown = event => {
  if (!points.length) return;
  const last = points.length - 1, i = cursor === -1 ? last : cursor;
  const next = { ArrowLeft: Math.max(i-1,0), ArrowRight: Math.min(i+1,last), Home: 0, End: last }[event.key];
  if (next !== undefined) { event.preventDefault(); cursor = next; draw(); }
};
all('[data-days]').forEach(btn => btn.onclick = () => {
  days = Number(btn.dataset.days);
  all('[data-days]').forEach(other => other.setAttribute('aria-pressed', String(btn === other)));
  if (selected) loadChart();
});
all('[data-view]').forEach(btn => btn.onclick = () => { $('#query').value = ''; setView(btn.dataset.view); });
$('#query').oninput = renderList;
for (const key of ['price','change']) {
  const button = $('#sort-' + key);
  button.onclick = () => {
    const field = key === 'price' ? unit : key;
    direction = sort === field ? -direction : -1;
    sort = field;
    all('th button').forEach(item => {
      item.parentElement.removeAttribute('aria-sort');
      item.textContent = item.textContent.slice(0,-1) + (item !== button ? '↕' : direction > 0 ? '↑' : '↓');
    });
    button.parentElement.setAttribute('aria-sort',direction > 0 ? 'ascending' : 'descending');
    renderList();
  };
}

const from = $('#from'), to = $('#to');
function convert() {
  const input = $('#amount').value.trim().replace(/[۰-۹]/g,d => '۰۱۲۳۴۵۶۷۸۹'.indexOf(d))
    .replace(/[٠-٩]/g,d => '٠١٢٣٤٥٦٧٨٩'.indexOf(d)).replace(/[,٬]/g,'').replace('٫','.');
  const value = Number(input) * Number(from.value) / Number(to.value);
  $('#result').textContent = /^(?:\d+\.?\d*|\.\d+)$/.test(input) && Number.isFinite(value)
    ? `${value > 0 && value < 1e-6 ? value.toLocaleString('fa-IR',{maximumSignificantDigits:5}) : number(value,8)} ${to.selectedOptions[0].text}` : 'یک مقدار عددی معتبر وارد کنید.';
}
function calculator() {
  const rates = [['تومان',1], ...rows.filter(q => q.simulated === marketFeed.demo && q.toman > 0 && !(q.group === 'crypto' && q.code === 'USDT' && rows.some(r => r.id === 'iran-USDT')))
    .map(q => [q.code === 'GOLD18' ? 'گرم طلای ۱۸ عیار' : q.name,q.toman])];
  for (const select of [from,to]) select.replaceChildren(...rates.map(([name,rate]) => new Option(name,rate)));
  from.selectedIndex = Math.max(0,rates.findIndex(([,rate]) => rate === selected?.toman));
  $('#calc-note').textContent = marketFeed.demo ? 'محاسبه با قیمت‌های نمونه' : 'بر اساس معادل تومانی نرخ‌های دریافتی، بدون کارمزد';
  convert();
}
$('form').onsubmit = e => e.preventDefault();
$('#swap').onclick = () => { [from.selectedIndex,to.selectedIndex] = [to.selectedIndex,from.selectedIndex]; convert(); };
$('form').oninput = convert;

function showPage(next) {
  page = next;
  all('[data-page]').forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.page === next)));
  $('h1').textContent = $('nav [aria-pressed=true]').textContent;
  $('.list').hidden = next !== 'prices';
  $('.pulse').hidden = $('#highlights').hidden = next !== 'overview';
  $('.dashboard').hidden = $('.switch').hidden = next === 'calculator';
  $('form').hidden = next !== 'calculator';
  if (next === 'calculator') calculator();
  else draw();
}
all('[data-page]').forEach(btn => btn.onclick = () => showPage(btn.dataset.page));
$('#more').onclick = () => { showPage('prices'); $('#query').focus(); };
all('[data-unit]').forEach(btn => btn.onclick = () => {
  if (sort === unit) sort = btn.dataset.unit;
  unit = btn.dataset.unit;
  all('[data-unit]').forEach(b => b.setAttribute('aria-pressed',String(b === btn)));
  select(selected);
});
function pulse() {
  const ranked = rows.filter(r => r.simulated === marketFeed.demo && Number.isFinite(r.change) && !r.stale).sort((a,b) => b.change-a.change);
  const up = ranked.filter(r => r.change > 0).length;
  const down = ranked.filter(r => r.change < 0).length;
  const meter = make('div','meter');
  const fill = make('div');
  fill.style.width = `${100*up/(up+down || 1)}%`;
  meter.append(fill);
  $('#breadth').replaceChildren(ranked.length ? `${number(up)} صعودی · ${number(down)} نزولی` : 'داده‌ای برای مقایسهٔ تغییرات نداریم.',meter);
  meter.hidden = !up && !down;
  $('#leaders').replaceChildren(...[...new Set([...ranked.slice(0,2),...ranked.slice(-2)])].map(row => {
    const btn = make('button','bar');
    const name = make('span','identity',row.name);
    name.prepend(icon(row));
    btn.append(name,spark(row.spark),change(row));
    btn.onclick = () => { select(row); revealChart(); };
    return btn;
  }));
}

async function load() {
  const status = $('#status');
  $('#reload').hidden = location.protocol === 'file:';
  $('#reload').disabled = true;
  $('#calc').disabled = true;
  status.textContent = 'در حال دریافت…';
  try {
    const data = await marketFeed.load();
    rows = data.rows;
    pulse();
    status.classList.toggle('warning', data.partial);
    status.textContent = marketFeed.demo ? 'داده‌های نمونه · غیرزنده' : `${data.partial ? 'داده‌های ناقص یا ذخیره‌شده' : 'آخرین دریافت'} ${stamp(data.time)}`;
    setView(view,rows.find(row => row.id === selected?.id));
    if (page === 'calculator') calculator();
  } catch {
    status.classList.add('warning');
    status.textContent = rows.length ? 'تازه‌سازی ناموفق، نمایش قیمت‌های قبلی' : 'دریافت قیمت‌ها ناموفق بود.';
  } finally {
    $('#detail').hidden = !rows.length;
    $('#calc').disabled = !rows.length;
    $('#reload').disabled = false;
  }
}
$('#reload').onclick = load;
showPage(page);
load();
