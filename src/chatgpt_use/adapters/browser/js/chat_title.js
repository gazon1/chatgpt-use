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
// `window.__cguTitle` overrides it — that is how the offline DOM fixtures
// drive one probe through many cases.
(() => {
  const cfg = Object.assign(
    {
      step: __CGU_STEP__,
      title: __CGU_TITLE__,
      convo: __CGU_CONVO_ID__,
    },
    window.__cguTitle || {},
  );

  const fail = (error) => JSON.stringify({ok: false, error});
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
  // The conversation this tab is showing, as the sidebar entry.
  const entry = () => {
    if (!cfg.convo) return null;
    const links = all('a[href*="/c/"]').filter(
      (a) => visible(a) && (a.getAttribute('href') || '').includes(cfg.convo),
    );
    if (!links.length) return null;
    const inNav = links.find((a) => a.closest('nav, aside, [role="navigation"]'));
    return inNav || links[links.length - 1];
  };

  if (cfg.step === 'menu') {
    const link = entry();
    if (!link) return fail('the page has no entry for the conversation');
    // The control sits next to the entry, in the same list item — a few
    // levels up, because the app wraps the entry in its own divs.
    let scope = link;
    for (let depth = 0; depth < 4 && scope; depth += 1) {
      const btn = all('button, [role="button"]', scope).find(
        (n) =>
          visible(n) &&
          !n.disabled &&
          (/^(more|more options|more actions|options|open chat menu|conversation menu|chat menu|open menu)$/i.test(
            label(n),
          ) ||
            /^(more|options|\u22ef|\u2026)$/i.test(text(n))),
      );
      if (btn) {
        btn.click();
        return JSON.stringify({ok: true});
      }
      scope = scope.parentElement;
    }
    return fail('the conversation has no menu control');
  }

  if (cfg.step === 'rename') {
    const scope = popup();
    if (!scope) return fail('the conversation menu has not opened');
    const item = all('[role="menuitem"], button, [role="option"]', scope).find(
      (n) => visible(n) && /^rename/i.test(text(n) || label(n)),
    );
    if (!item) return fail('the menu has no rename entry');
    item.click();
    return JSON.stringify({ok: true});
  }

  if (cfg.step === 'set') {
    const dialog = popup();
    const fields = all('input, textarea', document).filter(
      (n) =>
        visible(n) &&
        !n.disabled &&
        !n.readOnly &&
        n.type !== 'search' &&
        !/search/i.test(n.getAttribute('placeholder') || '') &&
        !/search/i.test(label(n)),
    );
    const named = fields.filter(
      (n) => /rename|title|name/i.test(n.getAttribute('placeholder') || '') || /rename|title|name/i.test(label(n)),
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
    const field = all('input, textarea').find(
      (n) => visible(n) && !n.disabled && !n.readOnly && n.value === cfg.title,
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
    const link = entry();
    if (link) return JSON.stringify({ok: true, title: text(link)});
    const heading = all('h1, [data-testid*="title" i], header').filter(visible);
    if (heading.length) return JSON.stringify({ok: true, title: text(heading[0])});
    return fail('the page shows no title for the conversation');
  }

  return fail('unknown title step: ' + cfg.step);
})()
