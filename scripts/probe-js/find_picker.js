(() => {
  const __cguComposer = () => {
    const hidden = (n) => {
      for (let p = n.closest('[data-app-shell-page-surface]'); p;
           p = p.parentElement && p.parentElement.closest('[data-app-shell-page-surface]')) {
        if (getComputedStyle(p).display === 'none') return true;
      }
      return !!n.closest('[hidden], [aria-hidden="true"], [inert]');
    };
    const all = [...document.querySelectorAll(
      '#prompt-textarea, [data-testid="prompt-textarea"], ' +
      '[contenteditable="true"][data-lexical-editor="true"], ' +
      'form[data-chatgpt-composer] [contenteditable="true"][role="textbox"], ' +
      'form [data-composer-markdown][contenteditable="true"][role="textbox"]')]
      .filter(n => !hidden(n) && !n.closest('[data-turn-key], [data-message-author-role], .markdown'));
    const live = all.filter(n => !all.some(o => o !== n && n.contains(o)));
    for (const n of document.querySelectorAll('[data-cgu-composer]')) {
      if (!(live.length === 1 && live[0] === n)) n.removeAttribute('data-cgu-composer');
    }
    if (live.length !== 1) return null;
    live[0].setAttribute('data-cgu-composer', '1');
    return live[0];
  };

  const visible = (b) => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const live = (b) => visible(b) && !b.closest('[inert], [hidden], [aria-hidden="true"], [data-active="false"]');
  const at = (b, via) => {
    const r = b.getBoundingClientRect();
    return JSON.stringify({ok: true, via, label: (b.textContent || '').trim(),
                           x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)});
  };
  const composer = __cguComposer();
  const form = composer && composer.closest('form');
  const REASONING = 'button[aria-haspopup="menu"][data-composer-navigation-target="reasoning"], ' +
    'button[aria-haspopup="menu"][data-selected-reasoning-effort]';
  for (const [via, sel, scoped] of [
    ['testid', 'button[data-testid="model-switcher-dropdown-button"][aria-haspopup="menu"]', false],
    ['trigger', 'button[data-codex-intelligence-trigger="true"][aria-haspopup="menu"]', false],
    ['reasoning', REASONING, true],
    ['tone', 'button[aria-haspopup="menu"][data-tone="neutral"]', false],
  ]) {
    if (scoped && form) {
      const inForm = [...form.querySelectorAll(sel)].filter(live);
      if (inForm.length === 1) return at(inForm[0], via);
    }
    const hits = [...document.querySelectorAll(sel)].filter(scoped ? live : visible);
    if (hits.length === 1) return at(hits[0], via);
  }
  const plus = document.querySelector('[data-testid="composer-plus-btn"]');
  if (!plus) {
    const menus = form ? [...form.querySelectorAll('button[aria-haspopup="menu"]')].filter(live).length : 0;
    return JSON.stringify({ok: false, error: 'composer toolbar not found (no known picker markup; ' +
      (form ? menus + ' menu button(s) in the composer form' : 'no composer form') + ')'});
  }
  const rowTop = plus.getBoundingClientRect().top;
  const hits = [...document.querySelectorAll('button[aria-haspopup="menu"]')].filter(b => {
    if (b.getAttribute('data-testid') === 'composer-plus-btn') return false;
    const r = b.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && Math.abs(r.top - rowTop) < 6;
  });
  if (hits.length !== 1) {
    return JSON.stringify({ok: false,
      error: 'expected one model picker on the composer row, found ' + hits.length});
  }
  return at(hits[0], 'row');
})()