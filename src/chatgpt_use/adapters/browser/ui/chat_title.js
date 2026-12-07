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
// Every popup a step works in is the popup that step's own action
// opened -- and the DOM has to say so: the control names the popup,
// or the popup sits in the control's own row. A menu, a dialog that
// was already on the page belongs to somebody else, and is never used;
// a popup that merely appeared after the click is not ours either, and
// the step waits instead of touching it.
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
      op: __CGU_OP_ID__,
      stale: __CGU_STALE__,
    },
    window.__cguTitle || {},
  );

  // A failure the page answered with.
  //
  // The kind says WHICH of the four problems it is, so that a caller can
  // tell a control that is not there from one that cannot be pressed:
  // the first may still appear, the second never becomes pressable.
  const fail = (kind, error, count, why) =>
    JSON.stringify({
      ok: false,
      error: error,
      kind: kind,
      count: count || 0,
      evidence: __cguNoEvidence(kind, why || error),
    });
  // Nothing was touched: the page is not ready for this step yet.
  const wait = (kind, error, why) =>
    JSON.stringify({
      ok: false,
      error: error,
      kind: kind,
      count: 0,
      wait: true,
      evidence: __cguNoEvidence(kind, why || error),
    });

  const usable = (n) =>
    __cguOnScreen(n) &&
    !n.disabled &&
    !n.readOnly &&
    n.type !== 'search' &&
    !/search/i.test(n.getAttribute('placeholder') || '') &&
    !/search/i.test(__cguLabel(n));
  const titleish = (n) =>
    /rename|title|name/i.test(n.getAttribute('placeholder') || '') ||
    /rename|title|name/i.test(__cguLabel(n));

  // The dialog the rename opened, and only that one.
  //
  // A page can have another dialog open at the same time, and a field in
  // it is not this rename's field. Two dialogs that both opened after the
  // rename do not say which one is ours, so nothing is typed into either.
  const rename_popup = () => {
    const popups = __cguOwned(cfg.op, 't-rename');
    if (popups.length > 1) return {popup: null, ambiguous: popups.length};
    return {popup: popups[0] || null, ambiguous: 0};
  };

  // The field the rename opens.
  //
  // The dialog that holds a title field is the one the rename opened. A
  // field that says what it is wins; a dialog with exactly one field is
  // the fallback. Two candidates are ambiguous, and nothing is typed into
  // either.
  const title_field = () => {
    const found = rename_popup();
    if (found.ambiguous) return {field: null, ambiguous: found.ambiguous};
    const scopes = [];
    if (found.popup) {
      scopes.push(found.popup);
    } else {
      // An inline rename: the field is in the conversation's own row.
      // The row is the one the menu step marked -- an inline rename
      // replaces the conversation's link, so the link cannot be the
      // witness any more.
      const rows = __cguMarkedRow(cfg.op, cfg.convo);
      if (rows.length > 1) return {field: null, ambiguous: rows.length};
      if (rows.length === 1) scopes.push(rows[0]);
    }
    const named = [];
    const plain = [];
    for (const scope of scopes) {
      const fields = __cguAll('input, textarea', scope).filter(usable);
      const hits = fields.filter(titleish);
      if (hits.length > 1) return {field: null, ambiguous: hits.length};
      if (hits.length === 1) named.push(hits[0]);
      else if (fields.length === 1) plain.push(fields[0]);
      else if (fields.length > 1) return {field: null, ambiguous: fields.length};
    }
    if (named.length > 1) return {field: null, ambiguous: named.length};
    if (named.length === 1) return {field: named[0], ambiguous: 0};
    if (plain.length > 1) return {field: null, ambiguous: plain.length};
    if (plain.length === 1) return {field: plain[0], ambiguous: 0};
    return {field: null, ambiguous: 0};
  };

  if (cfg.step === 'menu') {
    // The menu control is already with the browser.
    if (__cguActed(cfg.op, 't-menu:' + cfg.convo)) return JSON.stringify({ok: true});
    // The conversation's own row, and the control inside it: the menu of
    // another conversation is never the one that gets renamed.
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 0) {
      return wait('not_found', 'the page has no entry for the conversation');
    }
    if (entries.length > 1) {
      return fail(
        'ambiguous',
        entries.length + ' sidebar entries are the conversation',
        entries.length,
      );
    }
    const found = __cguMenuButton(entries[0]);
    if (!found.button) {
      // The page does not say whose the control is, or says there is one
      // and cannot use it: the kind carries which of the two it is.
      return fail(found.kind, 'the conversation has no menu of its own', 0, found.why);
    }
    // The row is marked, so that a field opened in it later is still
    // known to be this conversation's field.
    __cguMarkRow(cfg.op, cfg.convo, found.scope);
    // The menu this press opens is ours; a menu that was already open
    // belongs to somebody else. The button itself is the browser's to
    // press.
    __cguArm(cfg.op, 't-menu', found.button, found.scope);
    return __cguAct(
      cfg.op,
      't-menu:' + cfg.convo,
      found.button,
      __cguEvidence('the conversation ' + cfg.convo, found.why),
    );
  }

  if (cfg.step === 'rename') {
    // The entry is already with the browser.
    if (__cguActed(cfg.op, 't-rename:' + cfg.convo)) return JSON.stringify({ok: true});
    // The rename entry, in the menu this conversation opened.
    const popups = __cguOwned(cfg.op, 't-menu');
    if (popups.length > 1) {
      return fail(
        'ambiguous',
        popups.length + ' menus could be the chat menu',
        popups.length,
      );
    }
    const menu = popups[0];
    if (!menu) return wait('not_found', 'the chat menu has not opened');
    const hits = __cguPopupHits(
      menu,
      '[role="menuitem"], button, [role="option"]',
      (n) => __cguOnScreen(n) && /^rename/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (hits.length === 0) return wait('not_found', 'the chat menu has not opened');
    if (hits.length > 1) {
      return fail(
        'ambiguous',
        hits.length + ' entries offer to rename the chat',
        hits.length,
      );
    }
    if (!__cguPressable(hits[0])) {
      return fail('not_actionable', 'the rename entry cannot be pressed');
    }
    // The dialog this press opens is ours.
    __cguArm(cfg.op, 't-rename', hits[0], menu);
    return __cguAct(
      cfg.op,
      't-rename:' + cfg.convo,
      hits[0],
      __cguEvidence('the chat menu', 'the only entry that offers to rename the chat'),
    );
  }

  if (cfg.step === 'set') {
    const found = title_field();
    if (found.ambiguous) {
      return fail(
        'ambiguous',
        found.ambiguous + ' title fields are on the page',
        found.ambiguous,
      );
    }
    const field = found.field;
    if (!field) return wait('not_found', 'the rename has not opened a title field');
    const proto =
      field.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    // The native setter, so that the page's own change handler sees the
    // value the way a typed title would reach it.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, cfg.title);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    // The value the page holds is the value that was asked for. A page
    // that rewrites or clears it in its own handler has not taken the
    // title, and the save control must not be pressed.
    if (!field.isConnected) {
      return fail('not_found', 'the title field is gone after the value was set');
    }
    if (field.value !== cfg.title) {
      // The field is there and it is the rename's own, but the page did
      // not take the title: it cannot be committed.
      return fail(
        'not_actionable',
        'the title field holds ' + JSON.stringify(field.value) + ', not the title',
      );
    }
    // The focus is where the Enter goes, when the dialog has no save
    // control of its own.
    field.focus();
    return JSON.stringify({ok: true, value: field.value});
  }

  if (cfg.step === 'commit') {
    // The save control is already with the browser.
    if (__cguActed(cfg.op, 't-commit:' + cfg.convo)) return JSON.stringify({ok: true, enter: false});
    const found = title_field();
    if (found.ambiguous) {
      return fail(
        'ambiguous',
        found.ambiguous + ' title fields are on the page',
        found.ambiguous,
      );
    }
    const field = found.field;
    if (!field) return fail('not_found', 'the title field is gone');
    // The save control of the DIALOG that holds the field -- and of
    // nothing else. The nearest div is not a proof that a button belongs
    // to this rename: a button in some other div of the page is another
    // dialog's save control. So the scope is the dialog or the form the
    // field is in, and without one there is no save control to press.
    const scope = field.closest('[role="dialog"], [role="alertdialog"], form');
    // The save controls that ARE there -- a control that is there but
    // cannot be pressed is a different answer from a control that is not
    // there, and the caller has to be able to say which one it is.
    const buttons = scope
      ? __cguAll('button, [role="button"]', scope).filter(
          (n) =>
            __cguOnScreen(n) &&
            /^(save|rename|done|ok|confirm|update)$/i.test(__cguText(n) || __cguLabel(n)),
        )
      : [];
    if (buttons.length > 1) {
      return fail(
        'ambiguous',
        buttons.length + ' save controls are on the rename dialog',
        buttons.length,
      );
    }
    if (buttons.length === 1) {
      if (!__cguPressable(buttons[0])) {
        return fail('not_actionable', 'the save control cannot be pressed');
      }
      return __cguAct(
        cfg.op,
        't-commit:' + cfg.convo,
        buttons[0],
        __cguEvidence('the rename dialog', 'the only save control of that dialog'),
      );
    }
    // No save control of its own: the Enter key saves it, and the
    // browser presses it IN THE FIELD the rename opened -- not wherever
    // the focus happens to be. The field is the target, and the evidence
    // says so: it is the rename's own field, and it is the one the Enter
    // goes to.
    const selector = __cguTarget(cfg.op, field);
    const proof = __cguEvidence('the rename field', 'the only title field of the rename');
    proof.selector = selector;
    // The state of the field when it was chosen: a field the user cannot
    // see is not a field the Enter goes into.
    proof.visible = __cguOnScreen(field);
    return JSON.stringify({ok: true, enter: true, selector: selector, evidence: proof});
  }

  if (cfg.step === 'read') {
    // The conversation's own entry in the sidebar: the title it shows.
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 1) return JSON.stringify({ok: true, title: __cguText(entries[0])});
    if (entries.length > 1) {
      return fail(
        'ambiguous',
        entries.length + ' sidebar entries are the conversation',
        entries.length,
      );
    }
    // The page's own heading -- but only when this page IS the
    // conversation. The URL says which conversation is on screen, and a
    // heading of another chat says nothing about this one.
    if (__cguUrlIds(location.href || '').conversation !== cfg.convo) {
      return fail('not_found', 'the page shows no title for the conversation');
    }
    const primary = __cguAll('h1, [data-testid*="title" i]').filter(__cguOnScreen);
    const headings = primary.length ? primary : __cguAll('header').filter(__cguOnScreen);
    if (headings.length === 0) {
      return fail('not_found', 'the page shows no title for the conversation');
    }
    if (headings.length > 1) {
      return fail('ambiguous', headings.length + ' headings are on the page', headings.length);
    }
    return JSON.stringify({ok: true, title: __cguText(headings[0])});
  }

  if (cfg.step === 'cleanup') {
    // The operation is over: the state it left on the page goes with it.
    // Only its own state goes -- the markers of another operation are not
    // ours to remove -- and the operations that are OVER and whose state
    // the page still holds: they are named, so nothing that may still be
    // running is touched.
    __cguCleanup(cfg.op, cfg.stale);
    return JSON.stringify({ok: true});
  }

  return fail('unknown_step', 'unknown title step: ' + cfg.step);
})()
