// The bot supplies enriched quotes. Pages supplies USD prices and one fetch time.
export function marketSnapshot(data) {
  if (data.market && data.sentiment) return data;
  const withTime = q => ({ fetched_at: data.fetched_at, ...q });
  const everyday = (data.everyday ?? []).map(withTime);
  const tether = everyday.find(q => q.code === 'USDT');
  const peg = data.coins?.find(q => q.code === 'USDT');
  const coins = (data.coins ?? []).map(q => {
    const coin = { ...withTime(q), price: q.price_usd };
    if (tether?.price > 0 && peg?.price_usd > 0 && !tether.stale && !peg.stale && !q.stale) {
      coin.price_toman = q.price_usd / peg.price_usd * tether.price;
      coin.price_irr = coin.price_toman * 10;
      coin.irr_rate = tether;
    }
    return coin;
  });
  const status = !everyday.length && !coins.length ? 'unavailable'
    : [...everyday, ...coins].some(q => q.stale) ? 'partial' : data.status;
  return { ...data, everyday, coins, status };
}

export async function getJSON(path, signal) {
  const timeout = new AbortController();
  const timer = setTimeout(() => timeout.abort(), 25000);
  const abort = () => timeout.abort();
  signal?.addEventListener('abort', abort, { once: true });
  if (signal?.aborted) timeout.abort();
  try {
    const response = await fetch(path, { signal: timeout.signal, cache: 'no-store', credentials: 'omit' });
    if (!response.ok) throw new Error('دریافت اطلاعات ممکن نشد.');
    return await response.json();
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
  }
}
