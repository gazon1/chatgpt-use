(() => {
  // What the page says back about the message that was just typed. ChatGPT
  // refuses an incoming message inline, next to the composer, and sometimes in
  // an alert — never as an assistant turn. Read both, so a rejection is seen
  // where it actually is.
  //
  // Visibility is checked by style, not by `getClientRects()`: the layout
  // engine that decides rects is not available under the DOM fixtures, and a
  // probe that cannot be tested against them is a probe nobody can trust.
  const visible = (n) => {
    for (let el = n; el && el.nodeType === 1; el = el.parentElement) {
      if (el.hidden) return false;
      const s = window.getComputedStyle(el);
      if (s.display === 'none' || s.visibility === 'hidden') return false;
    }
    return true;
  };
  const composer = document.querySelector('[data-cgu-composer]');
  const form = composer && composer.closest('form');
  const near = form ? form.parentElement : document.body;
  const SELECTOR =
    '[role="alert"], [role="alertdialog"], [role="dialog"], [aria-live], [aria-invalid="true"]';
  const parts = [];
  for (const root of [near, document.body]) {
    for (const n of root.querySelectorAll(SELECTOR)) {
      if (!visible(n)) continue;
      const t = (n.textContent || '').trim();
      if (t) parts.push(t);
    }
    if (parts.length) break;
  }
  return JSON.stringify({ text: [...new Set(parts)].join('\n').slice(0, 1200) });
})()
