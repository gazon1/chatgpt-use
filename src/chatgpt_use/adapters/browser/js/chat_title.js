// The visible title of a chat, through the visible UI only.
//
// A chat is renamed through the sidebar: the conversation's own menu, its
// rename entry, and the name field that entry opens. The title is read back
// from the page afterwards — a rename that cannot be seen is not a rename,
// and the caller must hear about it rather than assume it worked.
//
// The steps:
//   menu     the conversation's own "more" control
//   rename   that menu's rename entry
//   set      the name field that entry opens
//   commit   the Enter that saves it
//   read     the title the page shows for the conversation
//
// The configuration is baked into the script, except that a page that sets
// `window.__cguTitle` overrides it — that is how the offline DOM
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

  const fail = (error) => JSON.stringify({ok: false, error});

  if (cfg.step === 'menu') {
    // The conversation's own row, and the control inside it: the menu of
    // another conversation is never the one that gets renamed.
    const entry = __cguConvoEntry(cfg.convo);
    if (!entry) return fail('the page has no entry for the conversation');
    const btn = __cguMenuButton(entry);
    if (!btn) return fail('the conversation has no menu of its own');
    btn.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'rename') {
    const scope = __cguPopup();
    if (!scope) return fail('the conversation menu has not opened');
    const item = __cguAll('[role="menuitem"], button, [role="option"]', scope).find(
      (n) => __cguVisible(n) && /^rename/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (!item) return fail('the menu has no rename entry');
    item.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'set') {
    const dialog = __cguPopup();
    const fields = __cguAll('input, textarea', document).filter(
      (n) =>
        __cguVisible(n) &&
        !n.disabled &&
        !n.readOnly &&
        n.type !== 'search' &&
        !/search/i.test(n.getAttribute('placeholder') || '') &&
        !/search/i.test(__cguLabel(n)),
    );
    const named = fields.filter(
      (n) =>
        /rename|title|name/i.test(n.getAttribute('placeholder') || '') ||
        /rename|title|name/i.test(__cguLabel(n)),
    );
    const inDialog = dialog ? fields.filter((n) => dialog.contains(n)) : [];
    // A field that says what it is; else the one in the dialog the rename
    // opened; else the only field the page has left. The sidebar's own
    // search box is none of these, and is never typed into.
    const pick = named.length ? named : inDialog.length ? inDialog : fields.length === 1 ? fields : [];
    if (!pick.length) return fail('the page has no title field');
    if (pick.length > 1) return fail('the page has more than one title field');
    const field = pick[0];
    const proto =
      field.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    // The native setter, so that the page's own change handler sees the
    // value the way a typed title would reach it.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, cfg.title);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    return JSON.stringify({ok: true, value: field.value});
  }

  if (cfg.step === 'commit') {
    const field = __cguAll('input, textarea').find(
      (n) => __cguVisible(n) && !n.disabled && !n.readOnly && n.value === cfg.title,
    );
    if (!field) return fail('the title field is gone');
    const key = {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true};
    field.dispatchEvent(new KeyboardEvent('keydown', key));
    field.dispatchEvent(new KeyboardEvent('keypress', key));
    field.dispatchEvent(new KeyboardEvent('keyup', key));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'read') {
    const link = __cguConvoEntry(cfg.convo);
    if (link) return JSON.stringify({ok: true, title: __cguText(link)});
    const heading = __cguAll('h1, [data-testid*="title" i], header').filter(__cguVisible);
    if (heading.length) return JSON.stringify({ok: true, title: __cguText(heading[0])});
    return fail('the page shows no title for the conversation');
  }

  return fail('unknown title step: ' + cfg.step);
})()
