import { el, formatNumber, date } from '../ui.js';

export function parseAmount(text) {
  const normalized = text.replace(/[۰-۹]/g, c => String(c.charCodeAt(0) - 1776))
    .replace(/[٠-٩]/g, c => String(c.charCodeAt(0) - 1632))
    .replace(/[٬,،\s]/g, '').replace(/٫/g, '.');
  if (!/^\d+(\.\d+)?$/.test(normalized)) return null;
  const value = Number(normalized);
  return Number.isFinite(value) && value <= 1e15 ? value : null;
}

export function conversionRates(data) {
  const rates = new Map([['TOMAN', { code: 'TOMAN', name: 'تومان', rate: 1, quotes: [] }]]);
  const everyday = new Map(data.everyday.map(q => [q.code, q]));
  for (const code of ['USD', 'GOLD18', 'USDT', 'EMAMI']) {
    const q = everyday.get(code);
    if (q?.price > 0) rates.set(code, { code, name: q.name, rate: q.price, quotes: [q] });
  }
  const tether = everyday.get('USDT');
  const peg = data.coins.find(q => q.code === 'USDT');
  for (const coin of data.coins) {
    if (coin.code !== 'USDT' && coin.price_toman > 0 && tether && peg) {
      rates.set(coin.code, { code: coin.code, name: coin.name, rate: coin.price_toman, usd: coin.price, quotes: [coin, tether, peg] });
    } else if (coin.code !== 'USDT') {
      rates.set(coin.code, { code: coin.code, name: coin.name, rate: null, usd: coin.price, quotes: [coin] });
    }
  }
  if (peg) rates.set('USDT', { code: 'USDT', name: 'تتر', rate: tether?.price ?? null, usd: peg.price, quotes: tether ? [tether] : [] });
  return rates;
}

export function convertAmount(data, value, from, to, now = Date.now()) {
  if (!Number.isFinite(value) || value < 0 || value > 1e15) return { status: 'unavailable' };
  const rates = conversionRates(data), source = rates.get(from), target = rates.get(to);
  if (!source || !target) return { status: 'unavailable' };
  const coinPair = source.usd > 0 && target.usd > 0;
  const quotes = [...new Set(coinPair ? data.coins.filter(q => [from, to].includes(q.code)) : [...source.quotes, ...target.quotes])];
  if (quotes.some(q => q.stale || !Number.isFinite(new Date(q.fetched_at).getTime()) || now - new Date(q.fetched_at).getTime() > 15 * 60 * 1000)) {
    return { status: 'expired' };
  }
  const result = coinPair ? value * source.usd / target.usd : source.rate > 0 && target.rate > 0 ? value * source.rate / target.rate : NaN;
  return Number.isFinite(result) ? { status: 'ok', result, quotes, target } : { status: 'unavailable' };
}

export function mountConverter(container) {
  container.innerHTML = `
    <div class="section-heading"><div><h2>حسابگر فوری</h2><p>مبلغ را بنویسید؛ معادل آن را همان لحظه ببینید.</p></div><span class="calculator-icon" aria-hidden="true">⇄</span></div>
    <div class="converter-fields">
      <label class="field amount-field" for="amount">مقدار <input id="amount" inputmode="decimal" autocomplete="off" maxlength="24" dir="ltr" placeholder="مثلاً ۱٬۰۰۰٬۰۰۰" aria-describedby="converter-note"></label>
      <label class="field" for="from-unit">از <select id="from-unit"><option value="TOMAN">تومان</option></select></label>
      <button class="swap" type="button" aria-label="جابه‌جایی دو واحد">⇄</button>
      <label class="field" for="to-unit">به <select id="to-unit"><option value="USD">دلار آزاد</option></select></label>
    </div>
    <div class="conversion-result" aria-live="polite" aria-atomic="true">
      <span class="result-label">معادل تقریبی</span><output class="result-value">مقدار را وارد کنید</output>
      <p id="converter-note" class="result-note">مثلاً یک میلیون تومان، چند دلار یا چند گرم طلا می‌شود؟</p>
      <div class="conversion-times"></div>
    </div>`;
  const amount = container.querySelector('#amount');
  const from = container.querySelector('#from-unit');
  const to = container.querySelector('#to-unit');
  const result = container.querySelector('output');
  const note = container.querySelector('.result-note');
  const times = container.querySelector('.conversion-times');
  let data = { everyday: [], coins: [] };

  function calculate() {
    times.replaceChildren();
    const value = parseAmount(amount.value);
    if (value === null) {
      result.textContent = amount.value.trim() ? 'یک مقدار معتبر بنویسید' : 'مقدار را وارد کنید';
      note.textContent = 'مثلاً یک میلیون تومان، چند دلار یا چند گرم طلا می‌شود؟';
      return;
    }
    const conversion = convertAmount(data, value, from.value, to.value);
    if (conversion.status === 'expired') {
      result.textContent = 'نرخ تازه لازم است';
      note.textContent = 'برای محاسبه دوباره، روی «تازه‌سازی» بزنید.';
      return;
    }
    if (conversion.status !== 'ok') {
      result.textContent = 'نرخ این تبدیل در دسترس نیست';
      note.textContent = 'روی «تازه‌سازی» بزنید یا دو رمزارز انتخاب کنید.';
      return;
    }
    const { result: converted, quotes, target } = conversion;
    const label = target.code === 'GOLD18' ? 'گرم طلای ۱۸ عیار' : target.name;
    result.textContent = `${formatNumber(converted, ['TOMAN', 'USD', 'EMAMI'].includes(target.code) ? 2 : 8)} ${label}`;
    note.textContent = `${quotes.some(q => q.stale) ? 'بر پایه نرخ ذخیره‌شده' : 'بر پایه آخرین نرخ اعلام‌شده'}؛ بدون کارمزد و اجرت خرید.`;
    for (const q of quotes) {
      times.append(el('span', '', `${q.name} · ${q.source} · ${q.updated_at ? date(q.updated_at) : `زمان دریافت: ${date(q.fetched_at)} (زمان نرخ اعلام نشده)`}`));
    }
  }
  amount.addEventListener('input', calculate);
  from.addEventListener('change', calculate);
  to.addEventListener('change', calculate);
  container.querySelector('.swap').addEventListener('click', () => {
    [from.value, to.value] = [to.value, from.value];
    calculate();
  });

  return {
    update(snapshot) {
      data = snapshot;
      const rates = conversionRates(data);
      const wanted = [{ code: 'TOMAN', name: 'تومان' }, { code: 'USD', name: 'دلار آزاد' },
        { code: 'GOLD18', name: 'گرم طلای ۱۸ عیار' }, { code: 'USDT', name: 'تتر' },
        ...data.coins.filter(q => q.code !== 'USDT').map(q => ({ code: q.code, name: `${q.name} (${q.code})` })),
        { code: 'EMAMI', name: 'سکه امامی' }];
      for (const select of [from, to]) {
        const selected = select.value;
        select.replaceChildren(...wanted.map(item => {
          const option = el('option', '', `${item.name}${rates.has(item.code) ? '' : ' · نرخ ناموجود'}`);
          option.value = item.code;
          return option;
        }));
        select.value = wanted.some(item => item.code === selected) ? selected : 'TOMAN';
      }
      calculate();
    },
  };
}
