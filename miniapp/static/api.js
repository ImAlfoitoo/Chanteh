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
