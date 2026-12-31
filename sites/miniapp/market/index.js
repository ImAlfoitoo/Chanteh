import { getJSON, marketSnapshot } from '../api.js';
import { el, formatNumber, usd, stamp, changeBadge, rateTime } from '../ui.js';
import { mountConverter } from './converter.js';
import { mountChart, sparkline } from './chart.js';

const assets = [
  { code: 'USD', name: 'دلار آزاد', icon: '$', unit: 'تومان برای یک دلار' },
  { code: 'USDT', name: 'تتر', icon: '₮', unit: 'تومان برای یک تتر' },
  { code: 'GOLD18', name: 'طلای ۱۸ عیار', icon: '◇', unit: 'تومان برای یک گرم' },
  { code: 'EMAMI', name: 'سکه امامی', icon: '◉', unit: 'تومان برای یک سکه' },
];

export async function mountMarket(root) {
  root.innerHTML = `
    <div class="market-toolbar"><div class="feed-status" role="status" data-state="loading"><span class="status-dot" aria-hidden="true"></span><span id="feed-label">در حال دریافت قیمت‌ها…</span><span id="feed-time"></span></div><button id="refresh-market" class="subtle-button" type="button">↻ تازه‌سازی</button><button id="open-calculator" class="quick-calc" type="button">حسابگر فوری ⇄</button></div>
    <div class="market-tabs" role="tablist" aria-label="نوع بازار"><button type="button" id="everyday-tab" role="tab" aria-selected="true" aria-controls="everyday-panel">بازار ایران</button><button type="button" id="crypto-tab" role="tab" aria-selected="false" aria-controls="crypto-panel" tabindex="-1">رمزارزها</button></div>
    <p id="market-notice" class="notice" role="status" hidden></p>
    <section id="everyday-panel" role="tabpanel" aria-labelledby="everyday-tab">
      <div class="section-heading"><div><h2>قیمت‌های روزمره</h2><p>همه قیمت‌ها به تومان؛ زمان‌ها به وقت تهران.</p></div></div>
      <div class="prices-grid"></div><p class="market-caption">زمان زیر هر کارت، آخرین اعلام همان منبع است؛ دریافت تازهٔ صفحه به معنی تغییر قیمت نیست.</p>
      <section class="panel calculator" aria-label="تبدیل تومان، دلار، طلا و رمزارز"></section>
    </section>
    <section id="crypto-panel" role="tabpanel" aria-labelledby="crypto-tab" hidden>
      <p class="trader-source" role="status"></p>
      <div class="market-summary"></div>
      <section class="panel chart-panel" aria-label="نمودار تعاملی قیمت"></section>
      <div class="coin-list-heading"><h2>ارزهای پرکاربرد</h2><div class="price-toggle" aria-label="واحد قیمت"><button type="button" data-unit="USD" aria-pressed="true">دلار</button><button type="button" data-unit="IRR" aria-pressed="false">ریال</button></div></div>
      <div class="coin-columns" aria-hidden="true"><span>نام ارز</span><span>قیمت</span><span>۲۴ ساعت</span><span>۷ روز</span></div>
      <div class="coin-list" aria-label="قیمت ارزها؛ برای نمودار روی ارز بزنید"></div>
      <details class="coin-details"><summary>زمان قیمت‌ها و محاسبهٔ نرخ ریالی</summary><p>معادل ریالی با نرخ تتر بازار ایران و قیمت واقعی تتر به دلار محاسبه می‌شود. هر تومان برابر ۱۰ ریال است.</p><div class="quote-times"></div></details>
      <p class="chart-help">برای بررسی نمودار، نام هر ارز را بزنید.</p>
    </section>`;
  const converter = mountConverter(root.querySelector('.calculator'));
  const chart = mountChart(root.querySelector('.chart-panel'));
  const refresh = root.querySelector('#refresh-market');
  const notice = root.querySelector('#market-notice');
  const status = root.querySelector('#feed-label');
  const feedStatus = root.querySelector('.feed-status');
  const tabs = [...root.querySelectorAll('[role=tab]')];
  let data = null, unit = 'USD', selectedCoin = 'BTC', busy = false, timer, sparkBusy = false;
  const sparks = new Map();

  async function hydrateSparklines() {
    if (sparkBusy || !data || root.querySelector('#crypto-panel').hidden) return;
    sparkBusy = true;
    const snapshot = data;
    try {
      for (let start = 0; start < Math.min(snapshot.coins.length, 10); start += 2) {
        await Promise.allSettled(snapshot.coins.slice(start, start + 2).map(async coin => {
          if (coin.source === 'TGJU') return;
          const key = `${coin.source}:${coin.code}`, cached = sparks.get(key);
          if (cached && Date.now() - cached.at < 90000) return;
          const history = await getJSON(`/api/market/history?symbol=${coin.code}&days=7&source=${encodeURIComponent(coin.source)}`);
          if (history.status === 'ok' && history.source === coin.source) sparks.set(key, { at: Date.now(), points: history.points.map(p => p[1]) });
        }));
        if (data !== snapshot) break;
        coins();
      }
    } finally { sparkBusy = false; }
  }

  function everydayCards(quotes) {
    root.querySelector('.prices-grid').replaceChildren(...assets.map(asset => {
      const q = quotes.find(item => item.code === asset.code);
      const card = el('article', 'panel price-card');
      card.append(el('span', 'asset-icon', asset.icon), el('h3', '', asset.name),
        el('strong', 'price-value', q ? formatNumber(q.price) : '—'), el('span', 'price-unit', q ? asset.unit : 'نرخ دریافت نشده'));
      if (q) card.append(changeBadge(q.change_24h), rateTime(q), el('span', 'source-label', q.source));
      else card.append(el('p', 'rate-time', 'برای تلاش دوباره، «تازه‌سازی» را بزنید.'));
      return card;
    }));
  }

  function summary() {
    if (!data.market || !data.sentiment) {
      root.querySelector('.market-summary').replaceChildren();
      return;
    }
    const market = data.market;
    const trend = el('article', 'panel summary-card');
    trend.append(el('h3', '', 'روند ارزهای همین فهرست'),
      el('strong', `summary-value ${market.direction === 'up' ? 'positive' : market.direction === 'down' ? 'negative' : ''}`,
        ({ up: 'بیشتر صعودی', down: 'بیشتر نزولی', mixed: 'روند ترکیبی', unavailable: 'نامشخص' })[market.direction]),
      el('p', '', `${formatNumber(market.advancing)} رشد · ${formatNumber(market.declining)} افت از ${formatNumber(market.sample_size)} ارز دارای تغییر`));
    const mood = el('article', 'panel summary-card');
    const value = data.sentiment.value;
    const label = value === null || value === undefined ? 'دریافت نشد' : value < 25 ? 'ترس شدید' : value < 45 ? 'ترس' : value <= 55 ? 'متعادل' : value <= 75 ? 'طمع' : 'طمع شدید';
    mood.append(el('h3', '', 'احساس بازار · ترس و طمع'), el('strong', 'summary-value', `${label}${Number.isFinite(value) ? ` · ${formatNumber(value)}` : ''}`));
    if (Number.isFinite(value)) {
      const track = el('div', 'sentiment-track');
      const marker = el('span', 'sentiment-marker');
      marker.style.insetInlineStart = `${Math.max(0, Math.min(100, value))}%`;
      track.append(marker); mood.append(track);
    }
    mood.append(el('p', '', 'صفر: ترس بیشتر · صد: طمع بیشتر'), stamp(data.sentiment.updated_at));
    root.querySelector('.market-summary').replaceChildren(trend, mood);
  }

  function coins() {
    const list = root.querySelector('.coin-list');
    list.replaceChildren(...data.coins.map(q => {
      const row = el('button', 'coin-row');
      row.type = 'button'; row.setAttribute('aria-pressed', String(q.code === selectedCoin));
      const identity = el('span', 'coin-identity');
      const name = el('span', 'coin-name');
      name.append(el('strong', '', q.name), el('small', '', q.code));
      identity.append(el('span', 'coin-symbol', q.code), name);
      const price = el('span', 'coin-price');
      const primary = el('bdi', '', unit === 'USD' ? usd(q.price_usd) : `${formatNumber(q.price_irr)} ریال`);
      if (unit === 'USD') primary.dir = 'ltr';
      row.setAttribute('aria-label', `${q.name}، ${primary.textContent}، نمایش نمودار`);
      price.append(primary, el('small', '', unit === 'USD' ? `${formatNumber(q.price_toman)} تومان` : usd(q.price_usd)));
      row.append(identity, price, changeBadge(q.change_24h), sparkline(sparks.get(`${q.source}:${q.code}`)?.points || q.sparkline));
      row.addEventListener('click', () => {
        selectedCoin = q.code; chart.select(q.code); coins();
        root.querySelector('.chart-panel').scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
      });
      return row;
    }));
    if (!data.coins.length) list.append(el('p', 'notice', 'قیمت رمزارزها دریافت نشد. روی «تازه‌سازی» بزنید.'));
    root.querySelector('.quote-times').replaceChildren(...data.coins.map(q => {
      const block = el('div', 'coin-quote-time');
      block.append(el('strong', '', `${q.name} · ${q.source}`), rateTime(q));
      if (q.irr_rate) {
        const peg = data.coins.find(coin => coin.code === 'USDT');
        const rate = el('p', '', `نرخ تتر ایران · ${q.irr_rate.source} · ${q.irr_rate.stale ? 'ذخیره‌شده' : 'آخرین دریافت'}: `);
        rate.append(stamp(q.irr_rate.updated_at || q.irr_rate.fetched_at));
        block.append(rate);
        if (peg) {
          const pegLine = el('p', '', `تتر به دلار · ${peg.source}: `);
          pegLine.append(stamp(peg.updated_at || peg.fetched_at)); block.append(pegLine);
        }
      }
      return block;
    }));
  }

  function activateTab(tab) {
    tabs.forEach(button => {
      const active = button === tab;
      button.setAttribute('aria-selected', String(active)); button.tabIndex = active ? 0 : -1;
      root.querySelector(`#${button.getAttribute('aria-controls')}`).hidden = !active;
    });
    chart.show(tab.id === 'crypto-tab');
    if (tab.id === 'crypto-tab') hydrateSparklines();
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activateTab(tab));
    tab.addEventListener('keydown', event => {
      if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
        event.preventDefault();
        const next = tabs[event.key === 'Home' ? 0 : event.key === 'End' ? 1 : 1 - index];
        activateTab(next); next.focus();
      }
    });
  });
  root.querySelectorAll('[data-unit]').forEach(button => button.addEventListener('click', () => {
    unit = button.dataset.unit;
    root.querySelectorAll('[data-unit]').forEach(other => other.setAttribute('aria-pressed', String(other === button)));
    if (data) coins();
  }));
  root.querySelector('#open-calculator').addEventListener('click', () => {
    activateTab(tabs[0]); root.querySelector('.calculator').scrollIntoView({ block: 'start' }); root.querySelector('#amount').focus({ preventScroll: true });
  });

  async function load() {
    if (busy) return;
    busy = true; refresh.disabled = true;
    feedStatus.dataset.state = 'loading';
    status.textContent = 'در حال دریافت قیمت‌ها…';
    clearTimeout(timer);
    try {
      const key = 'chanteh.public-market.v1';
      let offline = false;
      try {
        const next = marketSnapshot(await getJSON('/api/market'));
        if (next.status === 'unavailable') throw new Error('No quotes');
        data = next;
        try { localStorage.setItem(key, JSON.stringify(data)); } catch { /* Storage may be disabled. */ }
      } catch {
        const saved = data || JSON.parse(localStorage.getItem(key));
        const age = Date.now() - Date.parse(saved?.fetched_at);
        if (!(age >= 0 && age < 86400000)) throw new Error('No recent quotes');
        const stale = q => ({ ...q, stale: true });
        data = { ...saved, status: 'partial', everyday: saved.everyday.map(stale), coins: saved.coins.map(stale) };
        offline = true;
      }
      feedStatus.dataset.state = data.status;
      const sources = [...new Set(data.coins.map(q => q.source))];
      root.querySelector('.trader-source').textContent = data.trader_source
        ? `قیمت و نمودار: ${data.trader_source}${data.trader_source !== data.primary_source ? ' · منبع جایگزین؛ منبع اصلی پاسخ نداد' : ''}`
        : sources.length ? `منابع قیمت: ${sources.join('، ')}` : 'منبع قیمت در دسترس نیست';
      everydayCards(data.everyday); summary(); coins(); converter.update(data); chart.update(data.coins);
      if (!root.querySelector('#crypto-panel').hidden) chart.refresh();
      hydrateSparklines();
      status.textContent = offline ? 'آفلاین · آخرین دریافت:' : 'آخرین دریافت صفحه:';
      root.querySelector('#feed-time').replaceChildren(stamp(data.fetched_at));
      notice.hidden = data.status === 'ok';
      notice.textContent = data.status === 'unavailable' ? 'منابع قیمت پاسخ ندادند. کمی بعد روی «تازه‌سازی» بزنید.'
        : [...data.everyday, ...data.coins].some(q => q.stale)
          ? 'بعضی قیمت‌ها تازه دریافت نشدند. نرخ ذخیره‌شده با زمان اصلی مشخص شده است؛ دوباره تازه‌سازی کنید.'
          : 'قیمت بعضی ارزها در منبع فعلی موجود نیست. نرخ‌های دریافت‌شده را می‌بینید؛ برای تلاش دوباره «تازه‌سازی» را بزنید.';
    } catch {
      feedStatus.dataset.state = 'unavailable';
      status.textContent = 'دریافت تازه انجام نشد';
      notice.hidden = false;
      notice.textContent = data ? 'ارتباط برقرار نشد. قیمت‌های قبلی روی صفحه مانده‌اند؛ زمان هر نرخ را بررسی و دوباره تازه‌سازی کنید.' : 'برای دیدن قیمت‌ها، اتصال اینترنت را بررسی کنید و «تازه‌سازی» را بزنید.';
      if (data) converter.update(data);
    } finally {
      busy = false; refresh.disabled = false;
      timer = setTimeout(() => { if (!document.hidden) load(); }, 45000);
    }
  }
  let lastLoadAt = 0;
  refresh.addEventListener('click', load);
  window.addEventListener('online', load);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && Date.now() - lastLoadAt >= 30000) {
      lastLoadAt = Date.now();
      load();
    }
  });
  everydayCards([]);
  lastLoadAt = Date.now();
  await load();
}
