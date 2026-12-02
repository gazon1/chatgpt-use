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
  //
  // A notice that is REWRITTEN is reported too: the same node filled again
  // with the same wording leaves the count unchanged, so the write is the
  // only thing that tells the two apart.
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
  // The refusal phrase, in the page's own words. The probe knows this one
  // phrase for one reason only: a rewrite is evidence of a refusal only when
  // the notice that was written says a refusal. Without it, a page that
  // re-renders any live region (the conversation, the composer) would look
  // like a refusal.
  const REFUSAL = /the\s+message\s+you\s+submitted\s+was\s+too\s+long/i;
  // The state the page keeps between probes: which notices were rewritten
  // after the first reading. A count cannot see a refusal that reuses the
  // notice it already had — the phrase is on the page exactly as often as
  // before — so the WRITE is what tells a new refusal from the old one.
  const KEY = '__cguRejection';
  const state = window[KEY] || (window[KEY] = { rewrites: {} });
  const watch = () => {
    if (state.observer || typeof MutationObserver === 'undefined' || !document.body) return;
    state.observer = new MutationObserver((records) => {
      for (const r of records) {
        // Only the text of a notice counts. An attribute that changes is not
        // a refusal being shown again.
        if (r.type !== 'childList' && r.type !== 'characterData') continue;
        const el = r.target.nodeType === 1 ? r.target : r.target.parentElement;
        if (!el || !el.closest) continue;
        const notice = el.closest(SELECTOR);
        if (!notice) continue;
        const t = (notice.textContent || '').trim();
        // The write has to BE the notice: a line inside a live region that
        // merely contains a refusal is the region being re-rendered, not the
        // refusal being shown again.
        if (!t || t !== (el.textContent || '').trim()) continue;
        if (!REFUSAL.test(t)) continue;
        state.rewrites[t] = (state.rewrites[t] || 0) + 1;
      }
    });
    state.observer.observe(document.body, { childList: true, characterData: true, subtree: true });
  };
  watch();
  // shortcut: a refusal that arrives as a NEW element — the old notice
  // swapped for an identical one — is neither a rewrite nor a new count, so
  // it is not seen. A page that swaps the notice instead of filling it needs
  // a per-node identity to tell that apart from a stale notice.
  const counts = {};
  const order = [];
  // Both the composer's neighbourhood AND the rest of the page are read. The
  // old version stopped at the first notice it found near the composer, so an
  // unrelated alert sitting there hid a real refusal further down the page
  // (PR #48 review, round eight). Scanning both costs nothing now: the
  // classifier matches refusal phrases and their counts, so a notice that is
  // not a refusal is ignored rather than believed.
  const seen = new Set();
  for (const root of [near, document.body]) {
    for (const n of root.querySelectorAll(SELECTOR)) {
      if (!visible(n)) continue;
      const t = (n.textContent || '').trim();
      if (!t || seen.has(n)) continue;
      seen.add(n);
      if (!(t in counts)) {
        counts[t] = 0;
        order.push(t);
      }
      counts[t]++;
    }
  }
  const parts = order.map((t) => t.slice(0, 400));
  return JSON.stringify({ text: parts.join('\n').slice(0, 1200), counts, rewrites: state.rewrites });
})()
