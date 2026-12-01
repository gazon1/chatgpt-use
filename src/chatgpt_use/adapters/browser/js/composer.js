(() => {__CGU_COMPOSER_HELPER__
  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .map(d => d.textContent || '').join(' ');
  return JSON.stringify({
    composer: !!__cguComposer(),
    limited: __CGU_RATE_LIMIT__.test(dlg),
  });
})()