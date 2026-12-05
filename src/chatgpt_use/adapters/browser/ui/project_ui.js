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
__CGU_DOM_HELPERS__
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
  const fail = (error, count, ready) =>
    JSON.stringify({ok: false, error, count: count || 0, ready: !!ready});
  // Has the page's own list of projects rendered?
  //
  // A sidebar that has not rendered yet says nothing about the name asked
  // for; a rendered one does. The list shows either a project or the
  // control that creates one.
  const list_rendered = () => {
    if (__cguAll('a[href*="/g/"]').some(__cguVisible)) return true;
    return __cguAll(CLICKABLE).some(
      (n) =>
        __cguVisible(n) && /^(new|create)\s+project$/i.test(__cguLabel(n) || __cguText(n)),
    );
  };

  if (cfg.step === 'lookup') {
    const entries = __cguAll('a[href*="/g/"]')
      .filter((a) => __cguVisible(a) && /\/g\/([^/]+)\/project\/?$/.test(a.getAttribute('href') || ''))
      .map((a) => ({
        id: a.getAttribute('href').match(/\/g\/([^/]+)\/project/)[1],
        name: __cguText(a),
      }));
    const hits = entries.filter((e) => e.name === cfg.name);
    if (hits.length === 1) {
      return JSON.stringify({ok: true, id: hits[0].id, count: 1, ready: true});
    }
    if (hits.length > 1) {
      return fail(hits.length + ' projects are named ' + JSON.stringify(cfg.name), hits.length, true);
    }
    // The list may still be rendering: the absence of the name is evidence
    // only when the list is there and does not hold it.
    return fail('no project is named ' + JSON.stringify(cfg.name), 0, list_rendered());
  }

  if (cfg.step === 'open_new') {
    const btn = __cguAll(CLICKABLE).find(
      (n) => __cguVisible(n) && /^(new|create)\s+project$/i.test(__cguLabel(n) || __cguText(n)),
    );
    if (!btn) return fail('the page has no new-project control');
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'name_field') {
    const dialog = __cguPopup();
    const scope = dialog || document;
    const fields = __cguAll('input, textarea', scope).filter(
      (n) => __cguVisible(n) && !n.disabled && !n.readOnly,
    );
    const named = fields.filter(
      (n) => /name/i.test(n.getAttribute('placeholder') || '') || /name/i.test(__cguLabel(n)),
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
    const scope = __cguPopup() || document;
    const buttons = __cguAll('button', scope).filter(
      (n) => __cguVisible(n) && /^(create|create project|save|done|ok)$/i.test(__cguText(n) || __cguLabel(n)),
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
    // The menu of THIS conversation: the sidebar entry of that
    // conversation, and the control inside its own row. Another
    // conversation's menu is never the one that gets filed.
    const entry = __cguConvoEntry(cfg.convo);
    if (!entry) return fail('the page has no entry for the conversation');
    const btn = __cguMenuButton(entry);
    if (!btn) return fail('the conversation has no menu of its own');
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'move') {
    const scope = __cguPopup();
    if (!scope) return fail('the chat menu has not opened');
    const item = __cguAll('[role="menuitem"], button, [role="option"]', scope).find(
      (n) => __cguVisible(n) && /move to project|add to project|move to/i.test(__cguText(n)),
    );
    if (!item) return fail('the menu has no move-to-project entry');
    item.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'pick') {
    const scope = __cguPopup();
    if (!scope) return fail('the project picker has not opened');
    const hits = __cguAll(CLICKABLE, scope).filter((n) => __cguVisible(n) && __cguText(n) === cfg.name);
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
    // Membership is the conversation IN the project, and only two things
    // are evidence of it: the active page's own state, and the
    // conversation's own elements in the sidebar. A project page without
    // the conversation says nothing, a conversation of another project
    // says nothing, and a leftover link elsewhere in the document says
    // nothing at all -- it may be from before the move (review P2).
    if (!cfg.gizmo || !cfg.convo) return JSON.stringify({ok: true, member: false});
    const inside = (href) => {
      const ids = __cguUrlIds(href);
      return ids.project === cfg.gizmo && ids.conversation === cfg.convo;
    };
    if (inside(location.href || '')) return JSON.stringify({ok: true, member: true});
    const sidebar = __cguSidebarConvoLinks(cfg.convo);
    if (sidebar.some((a) => inside(a.getAttribute('href') || ''))) {
      return JSON.stringify({ok: true, member: true});
    }
    return JSON.stringify({ok: true, member: false});
  }

  return fail('unknown project step: ' + cfg.step);
})()
