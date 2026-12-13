(() => {
  const root = document.documentElement;
  const button = document.querySelector('.theme');
  const key = 'chanteh-theme';
  function apply(mode) {
    root.dataset.theme = mode;
    const night = mode === 'dark';
    button.title = night ? 'حالت روز' : 'حالت شب';
    button.setAttribute('aria-pressed', String(night));
    button.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${night
      ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>'
      : '<path d="M20 15A9 9 0 0 1 9 4a9 9 0 1 0 11 11Z"/><path d="M17 3v6m-3-3h6"/>'}</svg>`;
    document.querySelector('meta[name=theme-color]').content = night ? '#081f1b' : '#edf8f3';
    document.dispatchEvent(new Event('themechange'));
  }
  let mode = matchMedia('(prefers-color-scheme:dark)').matches ? 'dark' : 'light';
  try { mode = localStorage.getItem(key) || mode; } catch {}
  apply(mode);
  button.onclick = () => {
    apply(root.dataset.theme === 'dark' ? 'light' : 'dark');
    try { localStorage.setItem(key, root.dataset.theme); } catch {}
  };
  const tiles = document.querySelector('main');
  const motion = matchMedia('(prefers-reduced-motion:no-preference) and (hover:hover)');
  let active, frame;
  function reset() {
    cancelAnimationFrame(frame);
    for (const key of ['transform','--x','--y']) active?.style.removeProperty(key);
    active = null;
  }
  tiles.addEventListener('pointermove', e => {
    if (!motion.matches || e.pointerType === 'touch') return;
    const card = e.target.closest('.tile,.story,.illustration');
    if (card !== active) reset();
    if (!card) return;
    active = card;
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      const box = card.getBoundingClientRect();
      const x = (e.clientX-box.left)/box.width-.5, y = (e.clientY-box.top)/box.height-.5;
      card.style.setProperty('--x', `${50+x*100}%`);
      card.style.setProperty('--y', `${50+y*100}%`);
      card.style.transform = `perspective(900px) rotateX(${-7*y}deg) rotateY(${8*x}deg) translateY(-2px)`;
    });
  });
  tiles.addEventListener('pointerleave', reset);
  tiles.addEventListener('pointercancel', reset);
  window.addEventListener('blur', reset);
  motion.addEventListener('change', reset);
})();
