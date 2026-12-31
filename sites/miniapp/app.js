import { mountMarket } from './market/index.js';
import { mountDeployHub, mountTools } from './tools/index.js';

const sections = new Map([
  ['market', { mount: mountMarket, root: '#app', pane: '#pane-market', label: 'بازار زنده' }],
  ['tools', { mount: mountTools, root: '#tools-root', pane: '#pane-tools', label: 'ابزارهای سریع' }],
  ['deploy', { mount: mountDeployHub, root: '#deploy-root', pane: '#pane-deploy', label: 'دیپلوی و موتورها' }],
]);
const mounted = new Set();

function setupTelegram() {
  const telegram = window.Telegram?.WebApp;
  if (!telegram) return;
  try {
    telegram.ready();
    telegram.expand();
    if (!telegram.isVersionAtLeast?.('6.1')) return;
    telegram.setHeaderColor('#091b17');
    telegram.setBackgroundColor('#091b17');
  } catch { /* Older Telegram clients still have a fully usable app. */ }
}

if (window.Telegram?.WebApp) setupTelegram();
else if (/(?:^|[#&?])tgWebApp(?:Version|Platform|Data)=/.test(location.hash + location.search) || window.TelegramWebviewProxy) {
  const sdk = document.createElement('script');
  sdk.src = 'https://telegram.org/js/telegram-web-app.js';
  sdk.onload = setupTelegram;
  document.head.append(sdk);
}

if ('serviceWorker' in navigator && location.pathname === '/') {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}

async function activateTab(name) {
  const entry = sections.get(name) || sections.get('market');
  const activeName = sections.has(name) ? name : 'market';

  for (const btn of document.querySelectorAll('.tab-btn')) {
    const isActive = btn.dataset.tab === activeName;
    btn.classList.toggle('is-active', isActive);
    btn.setAttribute('aria-selected', String(isActive));
  }
  for (const [key, cfg] of sections.entries()) {
    const pane = document.querySelector(cfg.pane);
    if (pane) pane.hidden = key !== activeName;
  }
  const brandSection = document.querySelector('#brand-section');
  if (brandSection) brandSection.textContent = entry.label;

  if (!mounted.has(activeName)) {
    mounted.add(activeName);
    const rootEl = document.querySelector(entry.root);
    try {
      await entry.mount(rootEl);
    } catch {
      mounted.delete(activeName);
      if (rootEl) {
        const error = document.createElement('p');
        error.className = 'notice';
        error.textContent = 'این بخش بارگذاری نشد. دوباره تلاش کنید.';
        rootEl.replaceChildren(error);
      }
    }
  }
}

for (const btn of document.querySelectorAll('.tab-btn')) {
  btn.addEventListener('click', () => {
    const tab = btn.dataset.tab || 'market';
    history.replaceState(null, '', `#${tab}`);
    void activateTab(tab);
  });
}

const initialHash = location.hash.replace(/^#/, '');
const initialTab = sections.has(initialHash) ? initialHash : 'market';
await activateTab(initialTab);
