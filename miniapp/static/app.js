import { mountMarket } from './market/index.js';

// The shell registers sections explicitly. No other Chanteh section ships here.
const sections = new Map([['market', mountMarket]]);
const telegram = window.Telegram?.WebApp;
if (telegram) {
  telegram.ready();
  telegram.expand();
  try {
    telegram.setHeaderColor('#091b17');
    telegram.setBackgroundColor('#091b17');
  } catch { /* Older Telegram clients still have a fully usable app. */ }
}

try {
  await sections.get('market')(document.querySelector('#app'));
} catch {
  const error = document.createElement('p');
  error.className = 'notice';
  error.textContent = 'بازار باز نشد. صفحه را ببندید و دوباره باز کنید.';
  document.querySelector('#app').replaceChildren(error);
}
