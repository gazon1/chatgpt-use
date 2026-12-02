(() => {__CGU_COMPOSER_HELPER__
  const name = __CGU_NAME__;
  const c = __cguComposer();
  if (!c) return JSON.stringify({ok: false, pills: []});
  const scope = c.closest('form') || c;
  const pills = [...scope.querySelectorAll(__CGU_PILL_SELECTOR__)]
    .map(p => p.getAttribute('data-keyword') || p.getAttribute('app-mention-display-name') || '');
  return JSON.stringify({ok: pills.includes(name), pills});
})()
