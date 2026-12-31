'use strict';
const marketFeed = (() => {
  const { api } = document.documentElement.dataset;
  const demo = false;
  const names = { USD: 'دلار آزاد', USDT: 'تتر', GOLD18: 'طلای ۱۸ عیار', EMAMI: 'سکه امامی' };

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
    let data = null;
    if (location.protocol.startsWith('http')) {
      try {
        const live = await request(api);
        if (live && live.status !== 'unavailable' && [live.everyday, live.coins, live.metals].some(list =>
          Array.isArray(list) && list.some(q => q?.code && Number.isFinite(q.price_usd ?? q.price) && (q.price_usd ?? q.price) > 0))) {
          data = live;
        }
      } catch { /* Feed unavailable or offline — never fabricate fake prices. */ }
    }
    if (!data) {
      document.documentElement.dataset.mode = 'unavailable';
      return { rows: [], time: null, partial: false, unavailable: true };
    }
    // Bridge crypto & global metals to Toman using live USDT (falling back to USD only if USDT missing).
    const usdtRate = data.everyday?.find(q => q.code === 'USDT' && Number.isFinite(q.price) && q.price > 0)?.price;
    const usdRate = data.everyday?.find(q => q.code === 'USD' && Number.isFinite(q.price) && q.price > 0)?.price;
    const rows = [];
    for (const group of ['crypto', 'iran', 'global']) {
      const foreign = group !== 'iran';
      const rate = group === 'crypto' ? (usdtRate ?? usdRate) : usdRate;
      const list = group === 'crypto' ? data.coins : foreign ? data.metals : data.everyday;
      for (const q of list || []) {
        const price = foreign ? q.price_usd : q.price;
        if (!q?.code || !Number.isFinite(price) || price <= 0) continue;
        const tomanVal = foreign
          ? (Number.isFinite(q.price_toman) && q.price_toman > 0 ? q.price_toman : (rate ? price * rate : null))
          : price;
        const usdVal = foreign ? price : (rate ? price / rate : null);
        rows.push({
          id: `${group}-${q.code}`,
          code: q.code,
          name: q.name || names[q.code] || ({ EUR: 'یورو', AED: 'درهم' })[q.code] || q.code,
          group,
          price,
          simulated: false,
          change: Number.isFinite(q.change_24h) ? q.change_24h : null,
          unit: foreign ? 'دلار' : 'تومان',
          usd: usdVal,
          toman: tomanVal,
          source: q.source || '',
          stale: Boolean(q.stale || q.irr_rate?.stale),
          time: q.updated_at || q.fetched_at || data.fetched_at,
          spark: Array.isArray(q.sparkline) ? q.sparkline : [],
        });
      }
    }
    document.documentElement.dataset.mode = rows.length ? 'api' : 'unavailable';
    return {
      rows,
      time: data.fetched_at,
      partial: data.status === 'partial' || rows.some(q => q.stale),
      unavailable: rows.length === 0,
    };
  }

  async function history(row, days) {
    if (!row || !row.source) return [];
    const query = new URLSearchParams({ symbol: row.code, days, source: row.source });
    const data = await request(`${api}/history?${query}`);
    const currency = row.group === 'iran' ? 'TOMAN' : 'USD';
    if (data.status !== 'ok' || data.source !== row.source || data.currency !== currency) return [];
    return data.points.filter(p => Number.isFinite(p[0]) && Number.isFinite(p[1]) && p[1] > 0).sort((a, b) => a[0] - b[0]);
  }
  return { get demo() { return demo; }, load, history };
})();
