(() => {
  const el = document.querySelector('[data-cgu-composer]') || document.querySelector('#prompt-textarea');
  if (!el) return { ok: false };
  el.focus();
  for (const type of ['keydown', 'keypress', 'keyup']) {
    el.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
  }
  return { ok: true };
})()