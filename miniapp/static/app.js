import { mountMarket } from './market/index.js';

// The shell registers sections explicitly. No other Chanteh section ships here.
const sections = new Map([['market', mountMarket]]);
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

try {
  await sections.get('market')(document.querySelector('#app'));
} catch {
  const error = document.createElement('p');
  error.className = 'notice';
  error.textContent = 'بازار باز نشد. صفحه را ببندید و دوباره باز کنید.';
  document.querySelector('#app').replaceChildren(error);
}
