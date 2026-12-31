const dates = new Intl.DateTimeFormat('fa-IR', {
  timeZone: 'Asia/Tehran', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function formatNumber(value, digits = 0) {
  return Number.isFinite(value)
    ? new Intl.NumberFormat('fa-IR', { maximumFractionDigits: digits }).format(value) : '—';
}

export function usd(value) {
  if (!Number.isFinite(value)) return '—';
  const digits = value >= 1000 ? 2 : value >= 1 ? 4 : 8;
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: digits }).format(value);
}

export function date(value) {
  if (!value || !Number.isFinite(new Date(value).getTime())) return 'زمان اعلام نشده';
  return dates.format(new Date(value));
}

export function stamp(value) {
  const node = el('time', 'timestamp', date(value));
  if (value) {
    node.dateTime = value;
    node.title = value;
    node.dir = 'ltr';
  }
  return node;
}

export function changeBadge(value) {
  const node = el('span', 'change');
  if (!Number.isFinite(value)) {
    node.textContent = 'تغییر نامشخص';
    return node;
  }
  node.classList.add(value > 0 ? 'positive' : value < 0 ? 'negative' : 'flat');
  node.dir = 'ltr';
  node.textContent = `${value > 0 ? '+' : value < 0 ? '−' : ''}${formatNumber(Math.abs(value), 2)}٪`;
  node.setAttribute('aria-label', `${value < 0 ? 'افت' : 'رشد'} ${formatNumber(Math.abs(value), 2)} درصد در ۲۴ ساعت`);
  return node;
}

export function rateTime(quote) {
  const line = el('div', 'rate-time');
  const old = quote?.updated_at && Date.now() - new Date(quote.updated_at).getTime() > 15 * 60 * 1000;
  line.append(el('span', quote?.stale || old ? 'old-rate' : '', quote?.stale ? 'نرخ ذخیره‌شده' : old ? 'آخرین اعلام منبع' : 'به‌روزرسانی منبع'));
  line.append(stamp(quote?.updated_at));
  if (!quote?.updated_at && quote?.fetched_at) {
    const received = el('span', 'received-at', 'زمان دریافت: ');
    received.append(stamp(quote.fetched_at));
    line.append(received);
  }
  return line;
}
