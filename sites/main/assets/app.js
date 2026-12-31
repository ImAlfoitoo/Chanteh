'use strict';
function revealAnswer() {
  const item = document.getElementById(location.hash.slice(1));
  if (item?.matches('details')) item.open = true;
}
window.addEventListener('hashchange', revealAnswer);
revealAnswer();
const menu = document.querySelector('[data-menu-toggle]');
const drawer = document.getElementById('mobile-drawer');
if (menu && drawer) {
  function toggleMenu(open) {
    drawer.classList.toggle('is-open', open);
    menu.setAttribute('aria-expanded', String(open));
    menu.setAttribute('aria-label', open ? 'بستن منو' : 'باز کردن منو');
    if (open) drawer.querySelector('a')?.focus({preventScroll:true});
  }
  menu.addEventListener('click', () => toggleMenu(!drawer.classList.contains('is-open')));
  function closeOutside(event) {
    if (drawer.classList.contains('is-open') && !menu.contains(event.target) && !drawer.contains(event.target)) toggleMenu(false);
  }
  document.addEventListener('click', closeOutside);
  document.addEventListener('focusin', closeOutside);
  drawer.addEventListener('click', event => {
    if (event.target.closest('a')) toggleMenu(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && drawer.classList.contains('is-open')) {
      toggleMenu(false);
      menu.focus();
    }
  });
  matchMedia('(max-width:950px)').addEventListener('change', () => toggleMenu(false));
}

const search = document.getElementById('search');
if (search) {
  const filters = document.querySelectorAll('[data-filter]');
  const cards = [...document.querySelectorAll('[data-group]')];
  const normalize = text => text.toLowerCase().replace(/[يى]/g, 'ی').replace(/ك/g, 'ک').replace(/[أإآ]/g, 'ا').replace(/[\s‌‎‏\u064b-\u065f]/g, '');
  let group = 'all';
  function filter(next) {
    group = next;
    filters.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.filter === group)));
    const term = search.value.split(/\s+/).map(normalize).filter(Boolean);
    for (const card of cards) {
      card.hidden = (group !== 'all' && card.dataset.group !== group) ||
        !term.every(word => normalize(card.textContent + (card.dataset.tags || '')).includes(word));
    }
    const count = cards.filter(card => !card.hidden).length;
    document.getElementById('empty').hidden = count > 0;
    document.getElementById('result-count').textContent = count && (term.length || group !== 'all')
      ? `${count.toLocaleString('fa-IR')} مورد پیدا شد` : '';
  }
  filters.forEach(button => button.addEventListener('click', () => filter(button.dataset.filter)));
  document.querySelectorAll('[data-open], #reset').forEach(link => link.addEventListener('click', () => {
    search.value = '';
    filter(link.dataset.open || 'all');
    if (link.id === 'reset') search.focus();
  }));
  search.addEventListener('input', () => filter(group));
  document.querySelector('a[href="#web-files"]').addEventListener('click', () => {
    search.value = '';
    filter('tools');
  });
  const copy = document.querySelector('.copy');
  const toast = document.getElementById('toast');
  let timer;
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(copy.dataset.copyHandle);
      toast.textContent = 'شناسهٔ ربات کپی شد.';
    } catch {
      window.getSelection().selectAllChildren(copy.querySelector('bdi'));
      toast.textContent = 'برای کپی، شناسهٔ انتخاب‌شده را کپی کنید.';
    }
    clearTimeout(timer);
    timer = setTimeout(() => { toast.textContent = ''; }, 3000);
  });
}
