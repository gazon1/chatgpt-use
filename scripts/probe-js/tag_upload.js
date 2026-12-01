(() => {
  const composer = document.querySelector('[data-cgu-composer]');
  const form = composer && composer.closest('form');
  if (!form) return JSON.stringify({ok: false, error: 'composer form not found'});
  const TILE = '[role="button"].composer-attachment-surface';
  const tiles = [...form.querySelectorAll(TILE)];
  let removed = 0;
  for (const tile of tiles) {
    let box = tile, buttons = [];
    for (let up = 0; up < 4 && box && box !== form; up++, box = box.parentElement) {
      if (box.contains(composer) || box.querySelectorAll(TILE).length > (box === tile ? 0 : 1)) break;
      buttons = [...box.querySelectorAll('button')].filter(b => b !== tile &&
        !b.matches('[type="submit"], [aria-haspopup], [data-testid*="send"], #composer-submit-button'));
      if (buttons.length) break;
    }
    const remove = buttons.length === 1 ? buttons[0]
      : buttons.find(b => /^remove/i.test(b.getAttribute('aria-label') || ''));
    if (remove) { remove.click(); removed++; }
  }
  document.querySelectorAll('[data-cgu-upload]').forEach(e => e.removeAttribute('data-cgu-upload'));
  const inputs = [...form.querySelectorAll('input[type="file"]')];
  const input = inputs.find(i => i.multiple && i.accept === '')
    || inputs.find(i => i.multiple && /image/.test(i.accept) && !/video/.test(i.accept));
  if (!input) return JSON.stringify({ok: false, leftover: tiles.length, removed,
    error: 'no file input on the composer (' + inputs.length + ' inputs)'});
  input.setAttribute('data-cgu-upload', '1');
  return JSON.stringify({ok: true, leftover: tiles.length, removed});
})()