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
  const motion = matchMedia('(prefers-reduced-motion:no-preference) and (hover:hover) and (pointer:fine) and (forced-colors:none)');
  let active, frame, clientX, clientY;
  function reset() {
    cancelAnimationFrame(frame);
    frame = null;
    for (const key of ['--rx','--ry','--x','--y']) active?.style.removeProperty(key);
    active = null;
  }
  function light() {
    frame = null;
    const box = active.getBoundingClientRect();
    if (!box.width || !box.height) return reset();
    const x = Math.min(1, Math.max(0, (clientX - box.left) / box.width));
    const y = Math.min(1, Math.max(0, (clientY - box.top) / box.height));
    active.style.setProperty('--x', `${(100*x).toFixed(1)}%`);
    active.style.setProperty('--y', `${(100*y).toFixed(1)}%`);
    active.style.setProperty('--rx', `${(3-6*y).toFixed(2)}deg`);
    active.style.setProperty('--ry', `${((x-.5)*Math.min(8,2400/box.width)).toFixed(2)}deg`);
  }
  tiles.addEventListener('pointermove', e => {
    if (!motion.matches || e.pointerType === 'touch' || e.buttons) return;
    const card = e.target.closest('.tile,.story,.illustration');
    if (active && card !== active) reset();
    if (!card) return;
    active = card;
    clientX = e.clientX;
    clientY = e.clientY;
    if (frame == null) frame = requestAnimationFrame(light);
  }, { passive:true });
  tiles.addEventListener('pointerleave', reset);
  tiles.addEventListener('pointercancel', reset);
  window.addEventListener('blur', reset);
  window.addEventListener('scroll', reset, { passive:true });
  motion.addEventListener?.('change', reset);
})();
