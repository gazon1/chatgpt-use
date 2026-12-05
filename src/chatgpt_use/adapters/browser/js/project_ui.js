// The Project operations, through the visible UI only.
//
// Finding a project by its display name, creating one, and filing a
// conversation into one are all reads of the page's own controls. No
// private endpoint is involved, and a control that cannot be found is
// reported — never guessed at.
//
// The steps:
//   lookup      the page's own list of projects, matched by exact name
//   open_new    the new-project control
//   name_field  the name field of the dialog that control opens
//   confirm     the dialog's own create control
//   menu        the chat's own menu
//   move        that menu's move-to-project entry
//   pick        the project in the picker, matched by exact name
//   member      whether the conversation is in the project
//
// The configuration is baked into the script, except that a page that sets
// `window.__cguProject` overrides it — that is how the offline DOM
// fixtures drive one probe through many cases.
(() => {
  const cfg = Object.assign(
    {
      step: __CGU_STEP__,
      name: __CGU_NAME__,
      convo: __CGU_CONVO_ID__,
      gizmo: __CGU_GIZMO_ID__,
    },
    window.__cguProject || {},
  );

  const CLICKABLE = 'button, [role="button"], [role="menuitem"], [role="option"], a';
  const fail = (error, count) => JSON.stringify({ok: false, error, count: count || 0});
  const text = (n) => (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
  const label = (n) => (n.getAttribute('aria-label') || '').trim();
  const all = (sel, root) => [...(root || document).querySelectorAll(sel)];
  const visible = (n) => {
    if (!n || !n.getAttribute) return false;
    if (n.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
    for (let p = n.parentElement; p; p = p.parentElement) {
      if (getComputedStyle(p).display === 'none') return false;
    }
    return true;
  };
  // The open popup, if the page has one: a menu, a picker or a dialog.
  const popup = () => {
    const open = all('[role="menu"], [role="listbox"], [role="dialog"], [role="alertdialog"]')
      .filter(visible);
    return open.length ? open[open.length - 1] : null;
  };

  if (cfg.step === 'lookup') {
    const entries = all('a[href*="/g/"]')
      .filter((a) => visible(a) && /\/g\/([^/]+)\/project\/?$/.test(a.getAttribute('href') || ''))
      .map((a) => ({
        id: a.getAttribute('href').match(/\/g\/([^/]+)\/project/)[1],
        name: text(a),
      }));
    const hits = entries.filter((e) => e.name === cfg.name);
    if (hits.length === 1) {
      return JSON.stringify({ok: true, id: hits[0].id, count: 1});
    }
    if (hits.length === 0) {
      return fail('no project is named ' + JSON.stringify(cfg.name), 0);
    }
    return fail(hits.length + ' projects are named ' + JSON.stringify(cfg.name), hits.length);
  }

  if (cfg.step === 'open_new') {
    const btn = all(CLICKABLE).find(
      (n) => visible(n) && /^(new|create)\s+project$/i.test(label(n) || text(n)),
    );
    if (!btn) return fail('the page has no new-project control');
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'name_field') {
    const dialog = popup();
    const scope = dialog || document;
    const fields = all('input, textarea', scope).filter(
      (n) => visible(n) && !n.disabled && !n.readOnly,
    );
    const named = fields.filter(
      (n) => /name/i.test(n.getAttribute('placeholder') || '') || /name/i.test(label(n)),
    );
    // Without a dialog only a field that says it is a name field is used:
    // the sidebar's own search box must not be taken for it.
    const pick = named.length ? named : dialog ? fields : [];
    if (pick.length === 0) return fail('the page has no project name field');
    if (pick.length > 1) return fail('the page has more than one project name field');
    const field = pick[0];
    const proto =
      field.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    // The native setter, so that the page's own change handler sees the
    // value the way a typed name would reach it.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, cfg.name);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    return JSON.stringify({ok: true, value: field.value});
  }

  if (cfg.step === 'confirm') {
    const scope = popup() || document;
    const buttons = all('button', scope).filter(
      (n) => visible(n) && /^(create|create project|save|done|ok)$/i.test(text(n) || label(n)),
    );
    if (buttons.length === 0) return fail('the page has no create-project control');
    const btn = buttons[0];
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') {
      return fail('the create-project control is disabled');
    }
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'menu') {
    const btn = all('button, [role="button"]').find(
      (n) =>
        visible(n) &&
        (/^(more|more options|more actions|options|open chat menu|conversation menu|chat menu|open menu)$/i.test(
          label(n),
        ) ||
          /^(more|options|\u22ef|\u2026)$/i.test(text(n))),
    );
    if (!btn) return fail('the page has no conversation menu');
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'move') {
    const scope = popup();
    if (!scope) return fail('the chat menu has not opened');
    const item = all('[role="menuitem"], button, [role="option"]', scope).find(
      (n) => visible(n) && /move to project|add to project|move to/i.test(text(n)),
    );
    if (!item) return fail('the menu has no move-to-project entry');
    item.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'pick') {
    const scope = popup();
    if (!scope) return fail('the project picker has not opened');
    const hits = all(CLICKABLE, scope).filter((n) => visible(n) && text(n) === cfg.name);
    if (hits.length === 1) {
      hits[0].click();
      return JSON.stringify({ok: true, count: 1});
    }
    if (hits.length === 0) {
      return fail('the picker has no entry named ' + JSON.stringify(cfg.name), 0);
    }
    return fail(hits.length + ' entries in the picker are named ' + JSON.stringify(cfg.name), hits.length);
  }

  if (cfg.step === 'member') {
    const href = location.href || '';
    if (cfg.gizmo && href.includes(cfg.gizmo)) {
      return JSON.stringify({ok: true, member: true});
    }
    const link = all('a[href]').find((a) => {
      const h = a.getAttribute('href') || '';
      return cfg.gizmo && h.includes(cfg.gizmo) && cfg.convo && h.includes(cfg.convo);
    });
    return JSON.stringify({ok: true, member: !!link});
  }

  return fail('unknown project step: ' + cfg.step);
})()
