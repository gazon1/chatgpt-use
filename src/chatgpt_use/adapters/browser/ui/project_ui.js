// The Project operations, through the visible UI only.
//
// Finding a project by its display name, creating one, and filing a
// conversation into one are all reads of the page's own controls. No
// private endpoint is involved, and a control that cannot be found is
// reported -- never guessed at.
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
// A step that reports 'wait' has touched nothing: the control it needs
// is not on the page yet, and asking again is safe. A step that fails
// outright is not asked again -- it may have clicked something, and a
// second click would do it twice.
//
// The configuration is baked into the script, except that a page that sets
// `window.__cguProject` overrides it -- that is how the offline DOM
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
    JSON.stringify({ok: false, error: error, count: count || 0, ready: !!ready});
  // Nothing was touched: the page is not ready for this step yet.
  const wait = (error) => JSON.stringify({ok: false, error: error, wait: true});
  // The page's own list of projects, read as name and id.
  const project_entries = () =>
    __cguAll('a[href]')
      .filter((a) => __cguVisible(a))
      .map((a) => {
        const href = a.getAttribute('href') || '';
        if (!/\/g\/[^/]+\/project\/?$/.test(__cguPath(href))) return null;
        const ids = __cguUrlIds(href);
        if (!ids.project) return null;
        return {id: ids.project, name: __cguText(a)};
      })
      .filter(Boolean);
  // Has the page's own list of projects rendered?
  //
  // A sidebar that has not rendered yet says nothing about the name asked
  // for; a rendered one does. The list shows either a project or the
  // control that creates one.
  const list_rendered = () => {
    if (project_entries().length) return true;
    return __cguAll(CLICKABLE).some(
      (n) =>
        __cguVisible(n) && /^(new|create)\s+project$/i.test(__cguLabel(n) || __cguText(n)),
    );
  };

  if (cfg.step === 'lookup') {
    const hits = project_entries().filter((e) => e.name === cfg.name);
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
    const buttons = __cguAll(CLICKABLE).filter(
      (n) =>
        __cguVisible(n) &&
        !n.disabled &&
        /^(new|create)\s+project$/i.test(__cguLabel(n) || __cguText(n)),
    );
    if (buttons.length > 1) {
      return fail(buttons.length + ' new-project controls are on the page', buttons.length);
    }
    if (buttons.length === 1) {
      buttons[0].click();
      return JSON.stringify({ok: true});
    }
    // The page's own list of projects has not rendered yet: the absence of
    // the control says nothing, and asking again is safe.
    if (!list_rendered()) return wait('the page has no project list yet');
    return fail('the page has no new-project control');
  }

  if (cfg.step === 'name_field') {
    // The dialog the new-project control opened: the popup that holds a
    // name field. Two such popups are ambiguous, and neither is used.
    const usable = (n) => __cguVisible(n) && !n.disabled && !n.readOnly;
    const named = (n) =>
      /name/i.test(n.getAttribute('placeholder') || '') || /name/i.test(__cguLabel(n));
    const byPopup = [];
    for (const popup of __cguPopups()) {
      const fields = __cguAll('input, textarea', popup).filter(usable);
      byPopup.push({fields: fields, names: fields.filter(named)});
    }
    const withName = byPopup.filter((p) => p.names.length === 1);
    if (withName.length > 1) {
      return fail(withName.length + ' dialogs have a project name field', withName.length);
    }
    let field = null;
    if (withName.length === 1) {
      field = withName[0].names[0];
    } else {
      const withOne = byPopup.filter((p) => p.names.length === 0 && p.fields.length === 1);
      if (withOne.length > 1) {
        return fail(withOne.length + ' dialogs have a project name field', withOne.length);
      }
      if (withOne.length === 1) field = withOne[0].fields[0];
    }
    if (!field) return wait('the new-project dialog has not opened');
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
    // The create control of the dialog that holds the name field.
    const hits = __cguPopupHits(
      'button, [role="button"]',
      (n) =>
        __cguVisible(n) &&
        /^(create|create project|save|done|ok)$/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (hits.length === 0) return wait('the new-project dialog has not opened');
    if (hits.length > 1) {
      return fail(hits.length + ' create-project controls are on the page', hits.length);
    }
    const btn = hits[0];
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
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 0) return wait('the page has no entry for the conversation');
    if (entries.length > 1) {
      return fail(entries.length + ' sidebar entries are the conversation', entries.length);
    }
    const found = __cguMenuButton(entries[0]);
    if (!found) return fail('the conversation has no menu of its own');
    __cguMarkRow(cfg.convo, found.scope);
    found.button.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'move') {
    // The move-to-project entry, in the menu that holds it.
    const hits = __cguPopupHits(
      '[role="menuitem"], button, [role="option"]',
      (n) => __cguVisible(n) && /move to project|add to project|move to/i.test(__cguText(n)),
    );
    if (hits.length === 0) return wait('the chat menu has not opened');
    if (hits.length > 1) {
      return fail(hits.length + ' entries offer to move the chat', hits.length);
    }
    hits[0].click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'pick') {
    // The project in the picker, matched by exact name.
    const hits = __cguPopupHits(
      CLICKABLE,
      (n) => __cguVisible(n) && __cguText(n) === cfg.name,
    );
    if (hits.length > 1) {
      return fail(hits.length + ' entries in the picker are named ' + JSON.stringify(cfg.name), hits.length);
    }
    if (hits.length === 1) {
      hits[0].click();
      return JSON.stringify({ok: true, count: 1});
    }
    // A picker that has rendered and holds no project with that name is
    // evidence: another project is not this one. A picker that is still
    // empty says nothing, and asking again is safe.
    const shown = __cguPopupHits(CLICKABLE, (n) => __cguVisible(n)).length;
    if (shown === 0) return wait('the project picker has not opened');
    return fail('the picker holds no project named ' + JSON.stringify(cfg.name), 0);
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
