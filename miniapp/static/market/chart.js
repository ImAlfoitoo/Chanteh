import { getJSON } from '../api.js';
import { el, usd, date, formatNumber } from '../ui.js';

export function sparkline(points) {
  if (!Array.isArray(points) || points.length < 2) return el('span', 'no-spark', '—');
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.classList.add('sparkline'); svg.setAttribute('viewBox', '0 0 80 30'); svg.setAttribute('aria-hidden', 'true');
  const low = Math.min(...points), span = Math.max(...points) - low;
  const line = document.createElementNS(ns, 'polyline');
  line.setAttribute('points', points.map((p, i) => `${i / (points.length - 1) * 78 + 1},${span ? 27 - (p - low) / span * 24 : 15}`).join(' '));
  line.setAttribute('fill', 'none'); line.setAttribute('stroke', points.at(-1) >= points[0] ? '#38d996' : '#ed4964');
  line.setAttribute('stroke-width', '1.8'); svg.append(line); return svg;
}

export function mountChart(container) {
  container.innerHTML = `
    <div class="chart-heading"><div><h2>مسیر قیمت</h2><p class="muted chart-help">قیمت و نمودار از یک بازار، به دلار آمریکا.</p></div>
      <label for="chart-coin">ارز <select id="chart-coin" aria-label="ارز نمودار"></select></label></div>
    <div class="chart-periods" aria-label="بازه زمانی نمودار"><button type="button" data-days="1" aria-pressed="false">۲۴ ساعت</button><button type="button" data-days="7" aria-pressed="true">۷ روز</button><button type="button" data-days="30" aria-pressed="false">۳۰ روز</button></div>
    <div class="chart-readout"><output class="chart-price">—</output><time class="timestamp"></time></div>
    <div class="chart-container"><canvas tabindex="0" role="img" aria-label="نمودار قیمت؛ با کلیدهای جهت‌نما نقطه‌ها را بررسی کنید"></canvas><p class="chart-message" role="status">برای دریافت نمودار، تب رمزارزها را باز کنید.</p></div>
    <div class="chart-meta"><span class="chart-source"></span><span>قیمت به دلار آمریکا</span></div>
    <p class="chart-help">روی نمودار بکشید یا کلیدهای جهت‌نما را بزنید تا قیمت و زمان هر نقطه را ببینید.</p>`;
  const canvas = container.querySelector('canvas'), select = container.querySelector('select');
  const message = container.querySelector('.chart-message'), price = container.querySelector('output'), moment = container.querySelector('time');
  let points = [], active = -1, days = 7, symbol = 'BTC', visible = false, controller, chart, requestId = 0;

  function readout(index) {
    const point = points[index]; if (!point) return;
    price.textContent = usd(point[1]); moment.textContent = date(point[0]); moment.dateTime = new Date(point[0]).toISOString();
  }
  function render() {
    chart?.destroy(); chart = null;
    if (!points.length || !window.Chart) return;
    const color = points.at(-1)[1] >= points[0][1] ? '#38d996' : '#ed4964';
    const ctx = canvas.getContext('2d'), gradient = ctx.createLinearGradient(0, 0, 0, 230);
    gradient.addColorStop(0, `${color}48`); gradient.addColorStop(1, `${color}00`);
    chart = new window.Chart(canvas, {
      type: 'line', data: { datasets: [{ data: points.map(([x, y]) => ({ x, y })), borderColor: color, borderWidth: 2,
        pointRadius: 0, pointHoverRadius: 5, pointHoverBackgroundColor: '#f1f79b', backgroundColor: gradient, fill: true, tension: 0 }] },
      options: { responsive: true, maintainAspectRatio: false, animation: false, parsing: false,
        interaction: { mode: 'nearest', axis: 'x', intersect: false },
        plugins: { legend: { display: false }, tooltip: { enabled: false,
          external: ({ tooltip }) => { if (tooltip.dataPoints?.length) readout(tooltip.dataPoints[0].dataIndex); } } },
        scales: { x: { type: 'linear', grid: { display: false }, ticks: { color: '#b5cec5', maxTicksLimit: 4,
          callback: value => new Intl.DateTimeFormat('fa-IR', { timeZone: 'Asia/Tehran', ...(days === 1 ? { hour: '2-digit', minute: '2-digit' } : { month: 'short', day: 'numeric' }) }).format(value) } },
          y: { position: 'right', grid: { color: '#b8eea310' }, ticks: { color: '#b5cec5', maxTicksLimit: 4, callback: value => formatNumber(value, value < 1 ? 6 : 0) } } } },
    });
  }
  async function load() {
    const source = select.selectedOptions[0]?.dataset.source;
    if (!visible || !source) return;
    controller?.abort(); controller = new AbortController(); const current = ++requestId;
    points = []; active = -1; chart?.destroy(); chart = null;
    container.querySelector('.chart-source').textContent = '';
    price.textContent = '—'; moment.textContent = ''; message.hidden = false; message.textContent = 'در حال دریافت قیمت‌های ثبت‌شده…';
    container.setAttribute('aria-busy', 'true');
    try {
      const data = await getJSON(`/api/market/history?symbol=${symbol}&days=${days}&source=${encodeURIComponent(source)}`, controller.signal);
      if (current !== requestId) return;
      if (data.status === 'source_changed') { message.textContent = 'منبع بازار تغییر کرده؛ «تازه‌سازی» را بزنید تا قیمت و نمودار هماهنگ شوند.'; return; }
      if (data.status !== 'ok' || data.source !== source || data.currency !== 'USD' || data.points.length < 2) throw new Error('unavailable');
      if (!window.Chart) throw new Error('chart_library_unavailable');
      points = data.points; message.hidden = true; readout(points.length - 1); render();
      container.querySelector('.chart-source').textContent = `${data.source} · ${formatNumber(points.length)} مشاهده واقعی`;
      canvas.setAttribute('aria-label', `نمودار ${symbol}، ${days} روز، ${data.source}، دلار آمریکا؛ با کلیدهای جهت‌نما بررسی کنید.`);
    } catch { if (current === requestId) message.textContent = 'نمودار همین منبع دریافت نشد. بازه دیگری انتخاب کنید یا «تازه‌سازی» را بزنید.'; }
    finally { if (current === requestId) container.setAttribute('aria-busy', 'false'); }
  }
  canvas.addEventListener('keydown', event => {
    if (!points.length || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault(); active = event.key === 'Home' ? 0 : event.key === 'End' ? points.length - 1
      : Math.max(0, Math.min(points.length - 1, (active < 0 ? points.length - 1 : active) + (event.key === 'ArrowRight' ? 1 : -1)));
    readout(active); chart?.setActiveElements([{ datasetIndex: 0, index: active }]); chart?.update('none');
  });
  select.addEventListener('change', () => { symbol = select.value; load(); });
  container.querySelectorAll('[data-days]').forEach(button => button.addEventListener('click', () => {
    days = Number(button.dataset.days); container.querySelectorAll('[data-days]').forEach(other => other.setAttribute('aria-pressed', String(other === button))); load();
  }));
  return {
    refresh: load,
    show(value) { visible = value; if (value) load(); else { controller?.abort(); requestId++; container.setAttribute('aria-busy', 'false'); } },
    select(value) { symbol = value; select.value = value; load(); },
    update(coins) {
      controller?.abort(); requestId++; points = []; chart?.destroy(); chart = null;
      price.textContent = '—'; moment.textContent = ''; container.querySelector('.chart-source').textContent = '';
      message.hidden = false; message.textContent = coins.length ? 'در حال آماده‌سازی نمودار…' : 'قیمت ارز دریافت نشد؛ «تازه‌سازی» را بزنید.';
      select.replaceChildren(...coins.map(coin => {
        const option = el('option', '', `${coin.name} (${coin.code})`);
        option.value = coin.code; option.dataset.source = coin.source; return option;
      }));
      if (!coins.some(coin => coin.code === symbol)) symbol = coins[0]?.code || 'BTC'; select.value = symbol;
    },
  };
}
