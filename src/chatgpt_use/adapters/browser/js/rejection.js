(() => {
  // What the page says back about the message that was just typed. ChatGPT
  // refuses an incoming message inline, next to the composer, and sometimes in
  // an alert — never as an assistant turn. Read both, so a rejection is seen
  // where it actually is.
  const composer = document.querySelector('[data-cgu-composer]');
  const form = composer && composer.closest('form');
  const near = form ? form.parentElement : document.body;
  const parts = [];
  for (const root of [near, document.body]) {
    for (const n of root.querySelectorAll(
      '[role="alert"], [role="alertdialog"], [role="dialog"], [aria-live], [aria-invalid="true"]'
    )) {
      if (!n.getClientRects().length) continue;
      const t = (n.textContent || '').trim();
      if (t) parts.push(t);
    }
    if (parts.length) break;
  }
  return JSON.stringify({text: [...new Set(parts)].join('\n').slice(0, 1200)});
})()
