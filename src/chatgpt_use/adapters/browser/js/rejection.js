(() => {
  // What the page says back about the message that was just typed. ChatGPT
  // refuses an incoming message inline, next to the composer, and sometimes in
  // an alert — never as an assistant turn. Read both, so a rejection is seen
  // where it actually is.
  //
  // Visibility is checked by style, not by `getClientRects()`: the layout
  // engine that decides rects is not available under the DOM fixtures, and a
  // probe that cannot be tested against them is a probe nobody can trust.
  //
  // Each distinct text is counted, not de-duplicated. The same refusal can
  // appear twice — the old notice never goes away, and the next attempt is
  // refused with identical wording — and a count is what tells a new refusal
  // from a notice that was already there (see `classify_rejection`).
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
  const counts = {};
  const order = [];
  for (const root of [near, document.body]) {
    let found = 0;
    for (const n of root.querySelectorAll(SELECTOR)) {
      if (!visible(n)) continue;
      const t = (n.textContent || '').trim();
      if (!t) continue;
      found++;
      if (!(t in counts)) {
        counts[t] = 0;
        order.push(t);
      }
      counts[t]++;
    }
    // The composer's own neighbourhood wins: a notice out on the page is not
    // what the composer just said.
    if (found) break;
  }
  const parts = order.map((t) => t.slice(0, 400));
  return JSON.stringify({ text: parts.join('\n').slice(0, 1200), counts });
})()
