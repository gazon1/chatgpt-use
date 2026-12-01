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

  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .map(d => d.textContent || '').join(' ');
  return JSON.stringify({
    composer: !!__cguComposer(),
    limited: /too many requests|requests too quickly|太多请求|太多要求|过于频繁|過於頻繁|リクエストが多すぎます|リクエストの頻度が高すぎます|요청이 너무 많습니다|너무 많은 요청|요청을 너무 빠르게/i.test(dlg),
  });
})()