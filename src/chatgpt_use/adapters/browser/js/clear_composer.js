(() => {__CGU_COMPOSER_HELPER__
  const c = __cguComposer();
  if (!c) return JSON.stringify({ok: false});
  c.focus();
  document.execCommand('selectAll');
  document.execCommand('delete');
  return JSON.stringify({ok: true});
})()