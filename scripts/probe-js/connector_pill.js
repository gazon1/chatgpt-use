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

  const name = "chatgpt-use";
  const c = __cguComposer();
  if (!c) return JSON.stringify({ok: false, pills: []});
  const scope = c.closest('form') || c;
  const pills = [...scope.querySelectorAll('[data-id^="plugin:"][data-keyword], [app-mention-path^="app://"][app-mention-display-name][contenteditable="false"]')]
    .map(p => p.getAttribute('data-keyword') || p.getAttribute('app-mention-display-name') || '');
  return JSON.stringify({ok: pills.includes(name), pills});
})()