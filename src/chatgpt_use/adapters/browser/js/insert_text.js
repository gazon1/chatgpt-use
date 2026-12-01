(() => {__CGU_COMPOSER_HELPER__
  const c = __cguComposer();
  if (!c) return JSON.stringify({ok: false, error: 'composer not found'});
  c.focus();
  const ok = document.execCommand('insertText', false, __CGU_TEXT__);
  return JSON.stringify({ok});
})()