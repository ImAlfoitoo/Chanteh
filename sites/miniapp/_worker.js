// Cloudflare Pages Worker for Chanteh Mini App:
// - Serves live /api/market and /api/market/history from public feeds (never fabricates fake prices).
// - Proxies /api/tools/* to env.API_ORIGIN when configured, or returns honest JSON 503 for static-only hosting.
const pairs = {
  BTC: ['XXBTZUSD', 'بیت‌کوین'], ETH: ['XETHZUSD', 'اتریوم'], USDT: ['USDTZUSD', 'تتر'],
  SOL: ['SOLUSD', 'سولانا'], XRP: ['XXRPZUSD', 'ریپل'], DOGE: ['XDGUSD', 'دوج‌کوین'], ADA: ['ADAUSD', 'کاردانو'],
};
const iran = {
  USD: ['price_dollar_rl', 'دلار آزاد'], GOLD18: ['geram18', 'طلای ۱۸ عیار'], EMAMI: ['sekee', 'سکه امامی'],
  USDT: ['crypto-tether-irr', 'تتر'], EUR: ['price_eur', 'یورو'], AED: ['price_aed', 'درهم'],
  SILVER: ['silver_999', 'گرم نقره ۹۹۹'], HALF: ['nim', 'نیم سکه'],
};
const metals = { XAU: ['ons', 'اونس طلا'], XAG: ['silver', 'اونس نقره'], XPT: ['platinum', 'اونس پلاتین'], XPD: ['palladium', 'اونس پالادیوم'] };
const kraken = 'https://api.kraken.com/0/public/';

async function read(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(5000), cf: { cacheEverything: true, cacheTtl: 60 } });
  if (!response.ok) throw new Error('Market feed unavailable');
  return JSON.parse((await response.text()).trim());
}

function parseChange(q) {
  const raw = q?.dp;
  if (raw === undefined || raw === null || String(raw).trim() === '') return null;
  const val = Number(raw);
  if (!Number.isFinite(val)) return null;
  return q.dt === 'low' ? -Math.abs(val) : val;
}

async function snapshot() {
  const [local, tickers] = await Promise.all([
    Promise.any([1, 2].map(async n => {
      const { current } = await read(`https://call${n}.tgju.org/ajax.json`);
      if (!current?.price_dollar_rl?.p) throw new Error('Missing rate');
      return current;
    })).catch(() => ({})),
    read(kraken + 'Ticker?pair=XBTUSD,ETHUSD,USDTUSD,SOLUSD,XRPUSD,DOGEUSD,ADAUSD').then(r => r.result || {}).catch(() => ({})),
  ]);
  function quotes(items, domestic) {
    const result = [];
    for (const [code, [key, name]] of Object.entries(items)) {
      const q = local[key];
      const price = Number(String(q?.p).replaceAll(',', ''));
      if (!(price > 0)) continue;
      const updated_at = q.ts?.replace(' ', 'T') + '+03:30';
      const age = Date.now() - Date.parse(updated_at);
      if (!Number.isFinite(age) || age > 3 * 86400000) continue;
      result.push({
        code, name, updated_at, source: 'TGJU', stale: age > 86400000,
        change_24h: parseChange(q),
        ...(domestic ? { price: price / 10 } : { price_usd: price }),
      });
    }
    return result;
  }
  const coins = [];
  for (const [code, [pair, name]] of Object.entries(pairs)) {
    const q = tickers[pair];
    const price_usd = Number(q?.c?.[0]);
    if (price_usd > 0) coins.push({ code, name, price_usd, source: 'Kraken' });
  }
  const fallback = { BTC: 'bitcoin', ETH: 'ethereum', USDT: 'tether', SOL: 'solana', XRP: 'ripple', DOGE: 'dogecoin', ADA: 'cardano', BNB: 'binance-coin' };
  for (const [code, slug] of Object.entries(fallback)) {
    if (!coins.some(q => q.code === code)) coins.push(...quotes({ [code]: [`crypto-${slug}`, pairs[code]?.[1] || 'بایننس کوین'] }, false));
  }
  const everyday = quotes(iran, true), global = quotes(metals, false);
  if (!everyday.length && !coins.length && !global.length) {
    return { everyday: [], coins: [], metals: [], fetched_at: new Date().toISOString(), status: 'unavailable' };
  }
  const usdt = everyday.find(q => q.code === 'USDT')?.price;
  if (usdt > 0) {
    for (const c of coins) {
      if (c.price_usd > 0 && c.price_toman === undefined) {
        c.price_toman = c.price_usd * usdt;
        c.price_irr = Math.round(c.price_toman * 10);
      }
    }
  }
  const complete = everyday.some(q => q.code === 'USD') && global.length > 0 && coins.length > 0;
  return {
    everyday, coins, metals: global, fetched_at: new Date().toISOString(),
    status: complete ? 'ok' : 'partial',
    trader_source: coins.length ? coins[0].source : '',
    primary_source: 'Kraken',
    sentiment: null,
  };
}

async function history(params) {
  const code = params.get('symbol'), days = Number(params.get('days'));
  if (!Object.hasOwn(pairs, code) || params.get('source') !== 'Kraken' || ![1, 7, 30].includes(days)) {
    return { status: 'unavailable' };
  }
  const pair = pairs[code][0], interval = days === 1 ? 5 : days === 7 ? 60 : 240;
  const { result } = await read(`${kraken}OHLC?pair=${pair}&interval=${interval}`);
  const start = Date.now() - days * 86400000;
  const points = (result?.[pair] || []).map(bar => [bar[0] * 1000, Number(bar[4])]).filter(([time]) => time >= start);
  return { status: points.length ? 'ok' : 'unavailable', currency: 'USD', source: 'Kraken', points };
}

async function proxyTools(request, env, url) {
  const origin = String(env.API_ORIGIN || '').trim().replace(/\/+$/, '');
  if (!origin || !origin.startsWith('https://')) {
    return Response.json(
      { ok: false, unavailable: true, error: 'این ابزار زنده در نسخهٔ استاتیک فعال نیست؛ از داخل ربات تلگرام استفاده کنید.' },
      { status: 503, headers: { 'Cache-Control': 'no-store' } },
    );
  }
  const target = origin + url.pathname + url.search;
  const headers = new Headers();
  const ctype = request.headers.get('content-type');
  if (ctype) headers.set('content-type', ctype);
  const ip = request.headers.get('CF-Connecting-IP');
  if (ip) headers.set('CF-Connecting-IP', ip);
  const init = {
    method: request.method,
    headers,
    signal: AbortSignal.timeout(20000),
  };
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    init.body = await request.arrayBuffer();
  }
  try {
    const upstream = await fetch(target, init);
    return new Response(upstream.body, {
      status: upstream.status,
      headers: {
        'content-type': upstream.headers.get('content-type') || 'application/json; charset=utf-8',
        'cache-control': 'no-store',
      },
    });
  } catch {
    return Response.json(
      { ok: false, unavailable: true, error: 'ارتباط با سرور ابزارها برقرار نشد؛ کمی بعد دوباره تلاش کنید.' },
      { status: 502, headers: { 'Cache-Control': 'no-store' } },
    );
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname.startsWith('/api/tools/')) {
      return proxyTools(request, env, url);
    }
    if (!['/api/market', '/api/market/history'].includes(url.pathname)) {
      return env.ASSETS.fetch(request);
    }
    try {
      const data = url.pathname === '/api/market' ? await snapshot() : await history(url.searchParams);
      return Response.json(data, { headers: { 'Cache-Control': 'public, max-age=30' } });
    } catch {
      return Response.json({ status: 'unavailable' }, { status: 503 });
    }
  },
};
