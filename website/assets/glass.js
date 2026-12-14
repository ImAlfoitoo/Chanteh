(() => {
  const root = document.documentElement;
  const button = document.querySelector('.theme');
  if (!button) return;
  const key = 'chanteh-theme';
  function apply(mode) {
    root.dataset.theme = mode;
    const night = mode === 'dark';
    button.title = night ? 'حالت روز' : 'حالت شب';
    button.setAttribute('aria-pressed', String(night));
    button.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${night
      ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>'
      : '<path d="M20 15A9 9 0 0 1 9 4a9 9 0 1 0 11 11Z"/><path d="M17 3v6m-3-3h6"/>'}</svg>`;
    const color = document.querySelector('meta[name=theme-color]');
    if (color) color.content = night ? '#081f1b' : '#edf8f3';
    document.dispatchEvent(new Event('themechange'));
  }
  button.setAttribute('aria-label', 'حالت شب');
  let mode = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  try { mode = localStorage.getItem(key) || mode; } catch {}
  apply(mode);
  button.onclick = () => {
    apply(root.dataset.theme === 'dark' ? 'light' : 'dark');
    try { localStorage.setItem(key, root.dataset.theme); } catch {}
  };
  const motion = matchMedia('(prefers-reduced-motion:no-preference) and (hover:hover) and (pointer:fine)');
  const model = document.querySelector('.model');
  if (model && window.VanillaTilt) {
    const scene = model.parentElement;
    function syncTilt() {
      if (motion.matches) {
        VanillaTilt.init(model, {max: 11, perspective: 1100, speed: 550,
          gyroscope: false, 'mouse-event-element': scene});
      } else {
        model.vanillaTilt?.destroy();
        model.removeAttribute('style');
      }
    }
    model.addEventListener('tiltChange', ({detail}) => {
      model.style.setProperty('--light-x', `${detail.percentageX}%`);
      model.style.setProperty('--light-y', `${detail.percentageY}%`);
    });
    motion.addEventListener('change', syncTilt);
    syncTilt();
  }
  let active, frame, bounds, last;
  let x, y, targetX, targetY;
  function reset() {
    cancelAnimationFrame(frame);
    frame = null;
    if (!active) return;
    for (const name of ['--pitch','--yaw','--lx','--ly','--shade','--glint']) active.style.removeProperty(name);
    active.classList.remove('lit');
    active = null;
  }
  function paint(now) {
    frame = null;
    const blend = 1 - Math.exp(-Math.min(now - last, 64) / 65);
    last = now;
    x += (targetX - x) * blend;
    y += (targetY - y) * blend;
    const depth = 6;
    active.style.setProperty('--pitch', `${(.5-y)*depth}deg`);
    active.style.setProperty('--yaw', `${(x-.5)*depth}deg`);
    active.style.setProperty('--lx', `${x*100}%`);
    active.style.setProperty('--ly', `${y*100}%`);
    active.style.setProperty('--shade', `${(.5-x)*18}px`);
    active.style.setProperty('--glint', `${105+x*35}deg`);
    active.classList.add('lit');
    if (Math.abs(x-targetX)+Math.abs(y-targetY) > .001) frame = requestAnimationFrame(paint);
  }
  const clamp = value => Math.max(0, Math.min(1, value));
  document.querySelectorAll('.pillars a,#catalog-items article,.articles-grid > *').forEach(card => {
    card.addEventListener('pointermove', event => {
      if (!motion.matches || event.pointerType === 'touch') return;
      if (card !== active) {
        reset();
        active = card;
        bounds = card.getBoundingClientRect();
        x = y = .5;
        last = performance.now();
      }
      targetX = clamp((event.clientX - bounds.left) / bounds.width);
      targetY = clamp((event.clientY - bounds.top) / bounds.height);
      frame ??= requestAnimationFrame(paint);
    });
    card.addEventListener('pointerleave', reset);
    card.addEventListener('pointercancel', reset);
  });
  motion.addEventListener('change', reset);
  window.addEventListener('resize', reset);
  window.addEventListener('blur', reset);
  window.addEventListener('scroll', reset, {passive:true});
})();
