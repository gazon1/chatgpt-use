(() => {
  const EFFORT = '[data-model-reasoning-effort-slider], [data-model-picker-power-slider], [data-reasoning-slider]';
  const SLIDER = '[data-model-reasoning-effort-slider] [role="slider"], [data-model-picker-power-slider] [role="slider"], [data-reasoning-slider] [role="slider"]';
  const active = (e) => !e.closest('[inert], [hidden], [data-active="false"]');
  const first = (root, sel) => [...root.querySelectorAll(sel)].find(active) || null;
  let menu = null;
  for (const sel of [
    '[data-testid="composer-intelligence-picker-content"]',
    '[role="menu"]:has([role="menuitemradio"], ' + EFFORT + ')',
    '[role="group"]:has([role="menuitemradio"], ' + EFFORT + ')',
    '[role="menu"]',
  ]) {
    menu = first(document, sel);
    if (menu) break;
  }
  const sl = (menu && (first(menu, SLIDER) || first(menu, '[role="slider"]')))
    || first(document, SLIDER) || first(document, '[role="slider"]');
  let slider = null;
  if (sl) {
    const row = first(menu || document, '[data-reasoning-slider]');
    const r = (row || sl).getBoundingClientRect();
    slider = {now: Number(sl.getAttribute('aria-valuenow')),
              min: Number(sl.getAttribute('aria-valuemin')),
              max: Number(sl.getAttribute('aria-valuemax')),
              focus: row ? 'row' : 'thumb',
              thumbX: Math.round(r.left + r.width / 2),
              thumbY: Math.round(r.top + r.height / 2)};
  }
  const shown = [...document.querySelectorAll('[role="menuitem"]')]
    .find(e => active(e) && e.getAttribute('aria-label') === 'Select model')
    || (menu && first(menu, '[role="status"]'));
  const radios = [...document.querySelectorAll('[role="menuitemradio"]')].filter(active).map(e => ({
    text: (e.textContent || '').trim(),
    checked: e.getAttribute('aria-checked') === 'true'
  }));
  return JSON.stringify({open: !!menu, slider, radios,
                         level: shown ? (shown.textContent || '').trim() : ''});
})()