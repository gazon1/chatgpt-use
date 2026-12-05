// The visible title of a chat, through the visible UI only.
//
// A chat is renamed through the sidebar: the conversation's own menu, its
// rename entry, and the name field that entry opens. The title is read back
// afterwards -- a rename that cannot be seen is not a rename, and the caller
// must hear about it rather than assume it worked.
//
// The steps:
//   menu     the conversation's own "more" control
//   rename   that menu's rename entry
//   set      the name field that entry opens
//   commit   the dialog's own save control, or the Enter that saves it
//   read     the title the page shows for the conversation
//
// The commit is a real key press, not a synthetic event: the page that
// ignores an untrusted keydown would look like it saved the title while
// nothing changed. So the step reports that an Enter is needed, and the
// caller presses it through the browser.
//
// The configuration is baked into the script, except that a page that sets
// `window.__cguTitle` overrides it -- that is how the offline DOM
// fixtures drive one probe through many cases.
(() => {
__CGU_DOM_HELPERS__
  const cfg = Object.assign(
    {
      step: __CGU_STEP__,
      title: __CGU_TITLE__,
      convo: __CGU_CONVO_ID__,
    },
    window.__cguTitle || {},
  );

  const fail = (error, count) =>
    JSON.stringify({ok: false, error: error, count: count || 0});
  // Nothing was touched: the page is not ready for this step yet.
  const wait = (error) => JSON.stringify({ok: false, error: error, wait: true});

  const usable = (n) =>
    __cguVisible(n) &&
    !n.disabled &&
    !n.readOnly &&
    n.type !== 'search' &&
    !/search/i.test(n.getAttribute('placeholder') || '') &&
    !/search/i.test(__cguLabel(n));
  const titleish = (n) =>
    /rename|title|name/i.test(n.getAttribute('placeholder') || '') ||
    /rename|title|name/i.test(__cguLabel(n));

  // The field the rename opens.
  //
  // The dialog that holds a title field is the one the rename opened: a
  // page can have another dialog open at the same time, and a field in
  // it is not this rename's field. A field that says what it is wins; a
  // dialog with exactly one field is the fallback. Two candidates are
  // ambiguous, and nothing is typed into either.
  const title_field = () => {
    const named = [];
    const plain = [];
    for (const popup of __cguPopups()) {
      const fields = __cguAll('input, textarea', popup).filter(usable);
      const hits = fields.filter(titleish);
      if (hits.length > 1) return {field: null, ambiguous: hits.length};
      if (hits.length === 1) named.push(hits[0]);
      else if (fields.length === 1) plain.push(fields[0]);
    }
    if (named.length > 1) return {field: null, ambiguous: named.length};
    if (named.length === 1) return {field: named[0], ambiguous: 0};
    if (plain.length > 1) return {field: null, ambiguous: plain.length};
    if (plain.length === 1) return {field: plain[0], ambiguous: 0};
    // An inline rename: the field is in the conversation's own row.
    // The row is the one the menu step marked -- an inline rename
    // replaces the conversation's link, so the link cannot be the
    // witness any more.
    const rows = __cguMarkedRow(cfg.convo);
    if (rows.length !== 1) return {field: null, ambiguous: 0};
    const scope = rows[0];
    const fields = __cguAll('input, textarea', scope).filter(usable);
    const hits = fields.filter(titleish);
    if (hits.length > 1) return {field: null, ambiguous: hits.length};
    if (hits.length === 1) return {field: hits[0], ambiguous: 0};
    if (fields.length === 1) return {field: fields[0], ambiguous: 0};
    return {field: null, ambiguous: 0};
  };

  if (cfg.step === 'menu') {
    // The conversation's own row, and the control inside it: the menu of
    // another conversation is never the one that gets renamed.
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 0) return wait('the page has no entry for the conversation');
    if (entries.length > 1) {
      return fail(entries.length + ' sidebar entries are the conversation', entries.length);
    }
    const found = __cguMenuButton(entries[0]);
    if (!found) return fail('the conversation has no menu of its own');
    // The row is marked, so that a field opened in it later is still
    // known to be this conversation's field.
    __cguMarkRow(cfg.convo, found.scope);
    found.button.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'rename') {
    // The rename entry, in the menu that holds it.
    const hits = __cguPopupHits(
      '[role="menuitem"], button, [role="option"]',
      (n) => __cguVisible(n) && /^rename/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (hits.length === 0) return wait('the conversation menu has not opened');
    if (hits.length > 1) {
      return fail(hits.length + ' entries offer to rename the chat', hits.length);
    }
    hits[0].click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'set') {
    const found = title_field();
    if (found.ambiguous) {
      return fail(found.ambiguous + ' title fields are on the page', found.ambiguous);
    }
    const field = found.field;
    if (!field) return wait('the rename has not opened a title field');
    const proto =
      field.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    // The native setter, so that the page's own change handler sees the
    // value the way a typed title would reach it.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, cfg.title);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    // The focus is where the Enter goes, when the dialog has no save
    // control of its own.
    field.focus();
    return JSON.stringify({ok: true, value: field.value});
  }

  if (cfg.step === 'commit') {
    const found = title_field();
    if (found.ambiguous) {
      return fail(found.ambiguous + ' title fields are on the page', found.ambiguous);
    }
    const field = found.field;
    if (!field) return fail('the title field is gone');
    // The save control of the dialog that holds the field -- and of
    // nothing else.
    const scope =
      field.closest('[role="dialog"], [role="alertdialog"]') ||
      field.closest('div, li, form') ||
      field.parentElement;
    const buttons = __cguAll('button, [role="button"]', scope).filter(
      (n) =>
        __cguVisible(n) &&
        !n.disabled &&
        /^(save|rename|done|ok|confirm|update)$/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (buttons.length > 1) {
      return fail(buttons.length + ' save controls are on the rename dialog', buttons.length);
    }
    if (buttons.length === 1) {
      buttons[0].click();
      return JSON.stringify({ok: true, enter: false});
    }
    // No save control: the Enter key saves it, and the caller presses it
    // for real.
    return JSON.stringify({ok: true, enter: true});
  }

  if (cfg.step === 'read') {
    // The conversation's own entry in the sidebar: the title it shows.
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 1) return JSON.stringify({ok: true, title: __cguText(entries[0])});
    if (entries.length > 1) {
      return fail(entries.length + ' sidebar entries are the conversation', entries.length);
    }
    // The page's own heading -- but only when this page IS the
    // conversation. The URL says which conversation is on screen, and a
    // heading of another chat says nothing about this one.
    if (__cguUrlIds(location.href || '').conversation !== cfg.convo) {
      return fail('the page shows no title for the conversation');
    }
    const primary = __cguAll('h1, [data-testid*="title" i]').filter(__cguVisible);
    const headings = primary.length ? primary : __cguAll('header').filter(__cguVisible);
    if (headings.length === 0) return fail('the page shows no title for the conversation');
    if (headings.length > 1) {
      return fail(headings.length + ' headings are on the page', headings.length);
    }
    return JSON.stringify({ok: true, title: __cguText(headings[0])});
  }

  return fail('unknown title step: ' + cfg.step);
})()
