/** Interactive Chanteh Mini App modules: Instant Translator, QR Builder, 20-Tool Catalog & Cloudflare/GitHub Deploy Hub. */

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child === undefined || child === null) continue;
    node.append(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

async function fetchJson(url, options) {
  const res = await fetch(url, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `خطای سرور (${res.status})`);
  }
  return data;
}

function buildTranslatorPanel(languages) {
  const textarea = el('textarea', {
    class: 'tools-textarea',
    placeholder: 'متن فارسی یا انگلیسی را اینجا بنویسید…',
    maxlength: 2500,
    'aria-label': 'متن برای ترجمه',
  });
  const select = el('select', { 'aria-label': 'زبان مقصد' },
    el('option', { value: 'auto', text: '🤖 خودکار (فارسی ↔ انگلیسی)' }),
    ...Object.entries(languages || {}).map(([code, label]) => el('option', { value: code, text: label })),
  );
  const offlineCheck = el('input', { type: 'checkbox' });
  const offlineLabel = el('label', { class: 'toggle-pill' }, offlineCheck, 'فقط موتور آفلاین عصبی (فارسی ↔ انگلیسی)');
  const submitBtn = el('button', { type: 'button', class: 'primary-btn', text: '🌐 ترجمه فوری' });
  const resultHost = el('div');

  submitBtn.addEventListener('click', async () => {
    const text = textarea.value.trim();
    if (!text) {
      resultHost.replaceChildren(el('p', { class: 'notice', text: 'لطفاً ابتدا متنی برای ترجمه وارد کنید.' }));
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = 'در حال ترجمه…';
    try {
      const data = await fetchJson('/api/tools/translate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, target: select.value, offline_only: offlineCheck.checked }),
      });
      const copyBtn = el('button', {
        type: 'button',
        class: 'subtle-button',
        text: '📋 کپی ترجمه',
        onclick: async () => {
          try {
            await navigator.clipboard.writeText(data.translated);
            copyBtn.textContent = '✅ کپی شد';
            setTimeout(() => { copyBtn.textContent = '📋 کپی ترجمه'; }, 1600);
          } catch { copyBtn.textContent = 'کپی در دسترس نیست'; }
        },
      });
      resultHost.replaceChildren(
        el('div', { class: 'result-box' },
          el('div', { class: 'result-text', text: data.translated }),
          el('div', { class: 'meta-row' },
            el('span', { class: 'pill', text: `⚡ ${data.engine} · ${data.target_label}` }),
            copyBtn,
          ),
        ),
      );
    } catch (err) {
      resultHost.replaceChildren(el('p', { class: 'notice', text: err.message }));
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = '🌐 ترجمه فوری';
    }
  });

  return el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '🌐 مترجم هوشمند چنته' }),
        el('p', { text: 'زنجیره ۶ لایه رایگان + موتور عصبی آفلاین CTranslate2 INT8' }),
      ),
    ),
    el('div', { class: 'field-stack' },
      textarea,
      el('div', { class: 'field-row' }, select, submitBtn),
      offlineLabel,
      resultHost,
    ),
  );
}

function buildQrPanel() {
  const input = el('input', {
    type: 'text',
    placeholder: 'لینک، متن یا آیدی تلگرام را وارد کنید…',
    maxlength: 1000,
    'aria-label': 'محتوای کد QR',
  });
  const btn = el('button', { type: 'button', class: 'primary-btn', text: '🔳 ساخت کد QR' });
  const preview = el('div');

  btn.addEventListener('click', async () => {
    const text = input.value.trim();
    if (!text) {
      preview.replaceChildren(el('p', { class: 'notice', text: 'متن یا لینک را وارد کنید.' }));
      return;
    }
    btn.disabled = true;
    btn.textContent = 'در حال ساخت…';
    try {
      const data = await fetchJson('/api/tools/qr', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      });
      const img = el('img', { src: data.data_url, alt: 'کد QR ساخته شده توسط چنته' });
      const dl = el('a', {
        class: 'cta-link',
        href: data.data_url,
        download: 'chanteh-qr.png',
        text: '⬇️ ذخیره تصویر PNG',
      });
      preview.replaceChildren(el('div', { class: 'qr-preview' }, img, dl));
    } catch (err) {
      preview.replaceChildren(el('p', { class: 'notice', text: err.message }));
    } finally {
      btn.disabled = false;
      btn.textContent = '🔳 ساخت کد QR';
    }
  });

  return el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '🔳 سازندهٔ آنی کد QR' }),
        el('p', { text: 'ساخت تصویر PNG باکیفیت و آماده دانلود بدون ارسال به سرور ثالث' }),
      ),
    ),
    el('div', { class: 'field-stack' },
      input,
      btn,
      preview,
    ),
  );
}

function buildCatalogPanel(categories, botUrl) {
  const search = el('input', {
    type: 'search',
    placeholder: 'جستجو در ۲۰ ابزار چنته (مثلاً: OCR، دانلودر، حذف نویز، دیپلوی)…',
    'aria-label': 'جستجوی ابزار',
  });
  const listHost = el('div', { class: 'catalog-groups' });

  function render(query = '') {
    const q = query.trim().toLowerCase();
    const nodes = [];
    for (const group of categories || []) {
      const items = (group.items || []).filter((it) => !q || `${it.name} ${it.desc} ${it.id}`.toLowerCase().includes(q));
      if (!items.length) continue;
      nodes.push(
        el('div', { class: 'field-stack' },
          el('h3', { text: `${group.icon} ${group.category}` }),
          el('div', { class: 'catalog-cards' },
            ...items.map((it) =>
              el('a', { class: 'tool-card-item', href: botUrl, target: '_blank', rel: 'noopener noreferrer' },
                el('strong', { text: it.name }),
                el('span', { text: it.desc }),
              ),
            ),
          ),
        ),
      );
    }
    listHost.replaceChildren(...(nodes.length ? nodes : [el('p', { class: 'notice', text: 'ابزاری با این عبارت پیدا نشد.' })]));
  }

  search.addEventListener('input', () => render(search.value));
  render('');

  return el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '🧰 کاتالوگ ۲۰ ابزار چنته' }),
        el('p', { text: 'برای اجرای ابزارهای فایل، صوت و ویدیو روی هر کارت بزنید تا ربات باز شود' }),
      ),
      el('a', { class: 'cta-link', href: botUrl, target: '_blank', rel: 'noopener noreferrer', text: 'باز کردن ربات' }),
    ),
    el('div', { class: 'field-stack' }, search, listHost),
  );
}

export async function mountTools(root) {
  const data = await fetchJson('/api/tools/catalog');
  root.replaceChildren(
    el('div', { class: 'tools-stack' },
      el('div', { class: 'tools-grid-2' },
        buildTranslatorPanel(data.languages),
        buildQrPanel(),
      ),
      buildCatalogPanel(data.categories, data.bot_url),
    ),
  );
}

function buildEngineCards(engines) {
  const rows = [
    {
      title: 'مترجم آفلاین عصبی',
      detail: `${engines.translation?.offline_engine || 'CTranslate2'} (${(engines.translation?.offline_pairs || []).join(' / ') || 'نصب نشده'})`,
      ok: Boolean(engines.translation?.offline_ready),
    },
    {
      title: 'OCR ترکیبی',
      detail: `Tesseract (${(engines.ocr?.tesseract_langs || []).join('+')}) + RapidOCR ONNX ${engines.ocr?.rapidocr_version || ''}`,
      ok: Boolean(engines.ocr?.tesseract_ready || engines.ocr?.rapidocr_ready),
    },
    {
      title: 'گفتار به متن (STT)',
      detail: `${engines.stt?.engine || 'faster-whisper'} (${(engines.stt?.staged_models || []).join(', ')})`,
      ok: Boolean(engines.stt?.ready),
    },
    {
      title: 'حذف نویز و تصویر',
      detail: `sherpa-onnx (${(engines.denoise?.models || []).length} مدل) · SR ONNX (${(engines.super_resolution?.models || []).length} مدل)`,
      ok: Boolean(engines.denoise?.ready && engines.super_resolution?.ready),
    },
    {
      title: 'دانلودر و شتاب‌دهنده',
      detail: `yt-dlp ${engines.downloader?.yt_dlp_version || '—'} · orjson ${engines.json?.version || 'stdlib'}`,
      ok: Boolean(engines.downloader?.ready && engines.json?.ready),
    },
  ];
  return el('div', { class: 'engine-grid' },
    ...rows.map((r) =>
      el('div', { class: 'engine-card' },
        el('div', { class: 'engine-card-head' },
          el('strong', { text: r.title }),
          el('span', { class: r.ok ? 'pill' : 'pill pill-warn', text: r.ok ? 'آماده' : 'نیاز به نصب' }),
        ),
        el('p', { text: r.detail }),
      ),
    ),
  );
}

export async function mountDeployHub(root) {
  const [catalog, guide] = await Promise.all([
    fetchJson('/api/tools/catalog'),
    fetchJson('/api/tools/deploy-guide'),
  ]);

  const platformsNode = el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '☁️ میزبانی سایت و دیپلوی ربات ۲۴ ساعته' }),
        el('p', { text: 'مقایسه شفاف Cloudflare Workers، Cloudflare Pages و GitHub Pages' }),
      ),
      el('a', { class: 'cta-link', href: guide.bot_url, target: '_blank', rel: 'noopener noreferrer', text: 'شروع دیپلوی در ربات' }),
    ),
    el('div', { class: 'platform-grid' },
      ...(guide.platforms || []).map((p) =>
        el('article', { class: 'platform-card' },
          el('div', { class: 'engine-card-head' },
            el('h3', { text: p.name }),
            el('span', { class: p.supports_bots ? 'pill' : 'pill pill-warn', text: p.badge }),
          ),
          el('p', { text: p.summary }),
          el('p', { text: `سقف رایگان: ${p.free_tier}` }),
          el('div', { class: 'perm-list' },
            ...(p.token_permissions || []).map((perm) => el('span', { class: 'pill', text: perm })),
          ),
        ),
      ),
    ),
    el('p', { class: 'notice', text: `🔒 ${guide.security_note}` }),
  );

  const templatesNode = el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '🤖 الگوهای آماده ربات ۲۴ ساعته (Cloudflare Workers)' }),
        el('p', { text: 'قابل دیپلوی یک‌کلیکه با اتصال خودکار Webhook از داخل بخش میزبانی ربات چنته' }),
      ),
    ),
    el('div', { class: 'catalog-cards' },
      ...(guide.worker_templates || []).map((tpl) =>
        el('div', { class: 'tool-card-item' },
          el('strong', { text: tpl.title }),
          el('span', { text: tpl.desc }),
        ),
      ),
    ),
  );

  const enginesNode = el('section', { class: 'panel' },
    el('div', { class: 'section-heading' },
      el('div', {},
        el('h2', { text: '⚙️ وضعیت زنده موتورهای متن‌باز چنته' }),
        el('p', { text: '۱۰۰٪ رایگان و متن‌باز — بدون کلید API پولی' }),
      ),
    ),
    buildEngineCards(catalog.engines || {}),
  );

  root.replaceChildren(el('div', { class: 'tools-stack' }, platformsNode, templatesNode, enginesNode));
}
