'use strict';
const marketFeed = (() => {
  const { mode, api } = document.documentElement.dataset;
  let demo = false;
  const end = Date.parse('2026-12-10T16:30:00+03:30');
  const day = 86400000;
  const names = { USD: 'دلار آزاد', USDT: 'تتر', GOLD18: 'طلای ۱۸ عیار', EMAMI: 'سکه امامی' };

  function sample() {
    const everyday = [
      ['USD', 103450, 0.84], ['GOLD18', 8650000, 1.28], ['EMAMI', 92100000, -0.62],
      ['USDT', 104120, 0.35], ['EUR', 120580, -0.28], ['AED', 28170, 0.78],
    ].map(([code, price, change_24h]) => ({ code, price, change_24h }));
    const coins = [
      ['BTC', 'بیت‌کوین', 96240.52, 2.46], ['ETH', 'اتریوم', 3420.12, -1.18],
      ['USDT', 'تتر', 1, 0.01], ['SOL', 'سولانا', 184.65, 4.53],
      ['BNB', 'بایننس کوین', 642.21, 1.21], ['XRP', 'ریپل', 2.32, -2.86],
      ['DOGE', 'دوج‌کوین', 0.3245, 1.72], ['ADA', 'کاردانو', 0.93, -0.75],
    ].map(([code, name, price_usd, change_24h]) => ({ code, name, price_usd, change_24h, price_toman: price_usd * 104120 }));
    everyday.push({code:'SILVER',name:'گرم نقره ۹۹۹',price:164500,change_24h:-1.25},
      {code:'HALF',name:'نیم سکه',price:49500000,change_24h:.54});
    const metals = [['XAU','اونس طلا',3467.85,1.04],['XAG','اونس نقره',47.89,-.85],
      ['XPT','اونس پلاتین',1452.73,2.19],['XPD','اونس پالادیوم',1275.6,-1.48]]
      .map(([code,name,price_usd,change_24h]) => ({code,name,price_usd,change_24h}));
    return { coins, everyday, metals, fetched_at: new Date(end).toISOString() };
  }

  // The same hourly series backs all three ranges. Anchor the last day to the displayed change.
  function series(row, days) {
    let seed = [...row.id].reduce((n, c) => n * 31 + c.charCodeAt(0), 1) >>> 0;
    const points = [];
    let price = row.price;
    for (let i = 0; i <= days * 24; i++) {
      if (i === 24) price = row.price / (1 + row.change / 100);
      points.push([end - i * day / 24, price]);
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      const scale = row.id === 'crypto-USDT' ? 0.00017 : 0.012;
      price *= 1 + (seed / 4294967296 - .5 - Math.sign(row.change) * .035) * scale;
    }
    return points.reverse();
  }

  async function request(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch(url, { signal: controller.signal, cache: 'no-store', credentials: 'omit' });
      if (!response.ok) throw new Error('Market unavailable');
      return await response.json();
    } finally { clearTimeout(timer); }
  }

  async function load() {
    const local = sample();
    let data = local;
    if (location.protocol.startsWith('http') && mode !== 'demo') {
      try {
        const live = await request(api);
        if (live.status !== 'unavailable' && [live.everyday,live.coins,live.metals].some(list =>
          Array.isArray(list) && list.some(q => q?.code && Number.isFinite(q.price_usd ?? q.price) && (q.price_usd ?? q.price)>0))) data = live;
      } catch { /* Static hosting or offline. */ }
    }
    demo = data === local;
    const fx = data.everyday?.find(q => q.code === 'USD')?.price;
    const rows = [];
    for (const group of ['crypto', 'iran','global']) {
      const foreign = group !== 'iran';
      const simulated = demo || (group === 'global' && !data.metals?.length);
      const feed = simulated ? local : data;
      const rate = simulated ? local.everyday[0].price : fx;
      for (const q of (group === 'crypto' ? feed.coins : foreign ? feed.metals : feed.everyday) || []) {
        const price = foreign ? q.price_usd : q.price;
        if (!q.code || !Number.isFinite(price) || price <= 0) continue;
        const row = {
          id: `${group}-${q.code}`, code: q.code, name: q.name || names[q.code] || ({ EUR: 'یورو', AED: 'درهم' })[q.code] || q.code,
          group, price, simulated, change: q.change_24h, unit: foreign ? 'دلار' : 'تومان',
          usd: foreign ? price : price / rate,
          toman: foreign ? q.price_toman ?? price * rate : price, source: q.source, stale: q.stale || q.irr_rate?.stale,
          time: q.updated_at || q.fetched_at || feed.fetched_at,
        };
        row.spark = simulated ? series(row, 7).map(point => point[1]) : q.sparkline;
        rows.push(row);
      }
    }
    document.documentElement.dataset.mode = demo ? 'demo' : 'api';
    return { rows, time: data.fetched_at, partial: data.status === 'partial' || rows.some(q => q.stale) };
  }

  async function history(row, days) {
    if (row.simulated) return series(row, days);
    const query = new URLSearchParams({ symbol: row.code, days, source: row.source });
    const data = await request(`${api}/history?${query}`);
    const currency = row.group === 'iran' ? 'TOMAN' : 'USD';
    if (data.status !== 'ok' || !row.source || data.source !== row.source || data.currency !== currency) return [];
    return data.points.filter(p => Number.isFinite(p[0]) && Number.isFinite(p[1]) && p[1] > 0).sort((a,b) => a[0] - b[0]);
  }
  return { get demo() { return demo; }, load, history };
})();
