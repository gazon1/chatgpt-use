  const __cguAll = (sel, root) => [...(root || document).querySelectorAll(sel)];
  const __cguText = (n) => (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
  const __cguLabel = (n) => (n.getAttribute('aria-label') || '').trim();
  // The key of ONE operation.
  //
  // The operations are told apart by their id, and the id travels in
  // every name an operation leaves on the page: its state, its targets,
  // its popups, its rows. A name of one operation is never the name of
  // another, so one flow cannot pick up what another left behind.
  const __cguOpKey = (opId) => (opId ? String(opId) : 'default');
  // Is this element on the page, as the user sees it?
  //
  // Not on the page: the hidden attribute, aria-hidden, an inert subtree,
  // display:none and visibility:hidden -- on the element or on any
  // ancestor. A control that is in the DOM but not on the screen is not a
  // control the user can use, and clicking it acts on nothing.
  //
  // This is NOT a full visibility check, and it does not claim to be one:
  // an element with no size, one covered by another element, or one that is
  // still moving passes it. Those are the browser's own questions: the
  // control is pressed by the browser, not by a scripted event, so the
  // browser answers them when it presses it. What this code checks is
  // what the page can say: is the control there, and can the page take
  // it out of the user's reach.
  const __cguOnScreen = (n) => {
    if (!n || !n.getAttribute) return false;
    let opacity = 1;
    for (let p = n; p; p = p.parentElement) {
      if (p.hasAttribute('hidden')) return false;
      if (p.getAttribute('aria-hidden') === 'true') return false;
      if (p.hasAttribute('inert')) return false;
      const style = getComputedStyle(p);
      if (!style) continue;
      if (style.display === 'none') return false;
      if (style.visibility === 'hidden' || style.visibility === 'collapse') return false;
      // The effective transparency of an element is the product of its own
      // opacity and its ancestors': a control under a transparent parent is
      // as invisible as a transparent control, even though it still takes
      // pointer events.
      const own = parseFloat(style.opacity);
      if (!isNaN(own)) opacity *= own;
    }
    // A control the user cannot see is not a control the user can use. A
    // control that is half transparent is still visible -- the rest is
    // the browser's answer, when it presses the element.
    return opacity > 0;
  };
  // A control a user could press.
  //
  // On screen, not disabled, and it takes pointer events: a control that
  // does not take pointer events cannot be pressed by a user, and pressing
  // it anyway would act on something the page has taken out of reach.
  // The rest -- the size of the box, what covers it, whether it is still
  // moving -- is the browser's own answer when it presses the element,
  // and this code does not guess at it.
  const __cguPressable = (n) => {
    if (!__cguOnScreen(n)) return false;
    if (!n || !n.getAttribute) return false;
    if (n.disabled) return false;
    if (n.getAttribute('aria-disabled') === 'true') return false;
    const style = getComputedStyle(n);
    if (style && style.pointerEvents === 'none') return false;
    return true;
  };
  // The path of a link, when it is a link of this site.
  //
  // A link is read as a URL against this page's own origin: a link to
  // another site is not this app's, and its path says nothing about a
  // conversation or a project here.
  const __cguPath = (href) => {
    try {
      const url = new URL(String(href || ''), location.origin);
      return url.origin === location.origin ? url.pathname : '';
    } catch (err) {
      return '';
    }
  };
  // The project and the conversation of a URL, read as path segments.
  //
  // A project is /g/<project> and a conversation is /c/<conversation>; a
  // conversation inside a project carries both. The segments are read
  // exactly: a link that merely contains an id is not that conversation.
  const __cguUrlIds = (href) => {
    const parts = __cguPath(href).split('/').filter(Boolean);
    let project = '';
    let conversation = '';
    for (let i = 0; i < parts.length; i += 1) {
      if (parts[i] === 'g' && parts[i + 1] && parts[i + 1] !== 'project') project = parts[i + 1];
      if (parts[i] === 'c' && parts[i + 1]) conversation = parts[i + 1];
    }
    return {project: project, conversation: conversation};
  };
  // The visible links that point at ONE conversation.
  //
  // The id is matched as a whole path segment: a link to a conversation
  // whose id merely starts with this one is another conversation.
  const __cguConvoLinks = (convoId) => {
    if (!convoId) return [];
    return __cguAll('a[href]').filter(
      (a) =>
        __cguOnScreen(a) &&
        __cguUrlIds(a.getAttribute('href') || '').conversation === convoId,
    );
  };
  // The conversation's own elements in the sidebar.
  //
  // The sidebar is where the app renders the conversations it knows about.
  // A link anywhere else in the document -- a leftover from an earlier
  // render, a hidden template, a link in the page body -- is not the
  // conversation's place, and is no evidence of where it lives.
  const __cguSidebarConvoLinks = (convoId) =>
    __cguConvoLinks(convoId).filter((a) => a.closest('nav, aside, [role="navigation"]'));
  // Does this page have a layout at all?
  //
  // A page with no layout -- a harness, a page that has not rendered yet
  // -- has no geometry to ask about, and nothing in it can be out of
  // sight. A page that HAS a layout is asked about every element: an
  // element of no size cannot be seen, and neither can an element the
  // page has scrolled out of the box of an ancestor.
  const __cguHasLayout = () => {
    const root = document.documentElement || document.body;
    if (!root || typeof root.getBoundingClientRect !== 'function') return false;
    const rect = root.getBoundingClientRect();
    if (!rect) return false;
    return !!(rect.width > 0 || rect.height > 0);
  };
  // The box of an element, with all four edges.
  //
  // A box that names only two of them is completed: an element at the
  // top-left with a size of ten is a box of ten by ten.
  const __cguBox = (rect) => {
    const top = rect.top || 0;
    const left = rect.left || 0;
    const width = rect.width || 0;
    const height = rect.height || 0;
    return {
      top: top,
      left: left,
      width: width,
      height: height,
      bottom: rect.bottom === undefined ? top + height : rect.bottom,
      right: rect.right === undefined ? left + width : rect.right,
    };
  };
  // Has the page scrolled this element out of the box of an ancestor?
  //
  // An ancestor with a scrollport -- overflow hidden, scroll or auto --
  // shows a part of its content and hides the rest. An element outside
  // that part is clipped: the window may well hold its box, and the user
  // still cannot read it.
  const __cguClipped = (n, rect) => {
    for (let p = n.parentElement; p; p = p.parentElement) {
      const style = getComputedStyle(p);
      if (!style) continue;
      const hidden = ['hidden', 'scroll', 'auto', 'clip'];
      const clips =
        hidden.includes(style.overflow) ||
        hidden.includes(style.overflowX) ||
        hidden.includes(style.overflowY);
      if (!clips) continue;
      const raw = p.getBoundingClientRect();
      // An ancestor of no size has no box to compare with.
      if (!raw) continue;
      const box = __cguBox(raw);
      // A scrollport of no size shows NOTHING of its content: there is
      // no room in it for the element, and the element is out of sight
      // (review, round twenty).
      if (!(box.width > 0) || !(box.height > 0)) return true;
      if (rect.bottom <= box.top || rect.top >= box.bottom) return true;
      if (rect.right <= box.left || rect.left >= box.right) return true;
    }
    return false;
  };
  // Is this element inside the window the user is looking at?
  //
  // A link that the page has scrolled out of sight is not a conversation
  // the user can see, and a list that holds one holds a conversation the
  // page does not show. The page says nothing about where an element is
  // -- the layout does -- so the question is asked of the layout, and the
  // question is not asked at all where there is no layout to ask.
  const __cguInViewport = (n) => {
    if (!n || typeof n.getBoundingClientRect !== 'function') return true;
    if (!__cguHasLayout()) return true;
    const raw = n.getBoundingClientRect();
    if (!raw) return true;
    const rect = __cguBox(raw);
    // An element of no size is not an element the user can see.
    if (!(rect.width > 0) || !(rect.height > 0)) return false;
    const vw = window.innerWidth || 0;
    const vh = window.innerHeight || 0;
    if (!vw || !vh) return true;
    if (!(rect.bottom > 0 && rect.right > 0 && rect.top < vh && rect.left < vw)) return false;
    // The scrollport: the window may hold the box of an element that the
    // page has scrolled out of the box of an ancestor.
    return !__cguClipped(n, rect);
  };
  // Is this element out of sight -- below the window, or clipped away by
  // a scrollport that shows none of it?
  //
  // A collection of no size is NOT out of sight: it is empty, and whether
  // an empty collection has rendered is another question. What is out of
  // sight is a collection the page does not show: the absence of a
  // conversation from a collection nobody can see is not evidence that
  // the project does not hold it (review, round twenty).
  const __cguOffScreen = (n) => {
    if (!n || typeof n.getBoundingClientRect !== 'function') return false;
    if (!__cguHasLayout()) return false;
    const raw = n.getBoundingClientRect();
    if (!raw) return false;
    const rect = __cguBox(raw);
    if (!(rect.width > 0) || !(rect.height > 0)) return false;
    const vw = window.innerWidth || 0;
    const vh = window.innerHeight || 0;
    if (!vw || !vh) return false;
    if (!(rect.bottom > 0 && rect.right > 0 && rect.top < vh && rect.left < vw)) return true;
    return __cguClipped(n, rect);
  };
  // The links of the page's OWN content -- not the app's navigation.
  //
  // The sidebar is a navigation area on every page, and it lists the
  // conversations of every project. A link in it is not the list of THIS
  // project, so it cannot say whether this project has rendered its own
  // list: the sidebar is where the app remembers what it knows, not
  // where a project shows what it holds.
  const __cguContentLinks = () =>
    __cguAll('a[href]').filter((a) => {
      if (!__cguOnScreen(a)) return false;
      // A link that is out of sight is not a conversation the page shows.
      if (!__cguInViewport(a)) return false;
      if (__cguInPopup(a)) return false;
      if (a.closest('nav, aside, [role="navigation"]')) return false;
      return true;
    });
  // The control that opens ONE conversation's own menu, and the row it
  // sits in.
  //
  // The button has to be in the conversation's own ROW: an ancestor that
  // holds exactly one conversation and exactly one menu control. The
  // sidebar itself is not a row -- a sidebar that holds one conversation
  // and one "More" button of its own would look like a row, and the
  // button would be the sidebar's, not the conversation's. So the walk
  // stops before the sidebar, and a conversation whose row cannot be
  // found has no menu of its own: the flow says so instead of pressing
  // somebody else's button.
  const __cguMenuButton = (entry) => {
    const root = entry.closest('nav, aside, [role="navigation"]');
    let scope = entry.parentElement;
    for (let depth = 0; depth < 4 && scope; depth += 1) {
      if (scope === root) {
        return {kind: 'ownership_unproven', why: 'the walk reached the sidebar, not a row of its own'};
      }
      const convos = __cguAll('a[href]', scope).filter(
        (a) => __cguUrlIds(a.getAttribute('href') || '').conversation,
      );
      // A scope that holds several conversations is the list, not a row.
      if (convos.length > 1) {
        return {kind: 'ownership_unproven', why: 'the scope holds several conversations, so it is a list'};
      }
      const named = __cguAll('button, [role="button"]', scope).filter(
        (n) =>
          __cguOnScreen(n) &&
          (/^(more|more options|more actions|options|open chat menu|conversation menu|chat menu|open menu)$/i.test(
            __cguLabel(n),
          ) ||
            /^(more|options|⋯|…)$/i.test(__cguText(n))),
      );
      // Two menu controls in one scope do not say which one is the
      // conversation's own menu.
      if (named.length > 1) {
        return {kind: 'ambiguous', why: 'the row holds several menu controls'};
      }
      if (named.length === 1) {
        // The control is the conversation's own, but it may not be one a
        // user could press -- and that is a different problem from a row
        // that could not be proven.
        if (!__cguPressable(named[0])) {
          return {kind: 'not_actionable', why: 'the menu control of the row cannot be pressed'};
        }
        return {
          button: named[0],
          scope: scope,
          why: 'the only menu control in the conversation\'s own row',
        };
      }
      scope = scope.parentElement;
    }
    return {kind: 'ownership_unproven', why: 'no row of the conversation could be proven'};
  };
  // The row of one conversation, marked by the step that opened its menu.
  //
  // An inline rename replaces the conversation's link with a field, so
  // the link is gone by the time the field is typed into. The mark is
  // what keeps the field and the conversation together: it is put on the
  // row, and it survives the row's own content changing.
  const __cguMarkRow = (opId, convoId, row) => {
    if (!convoId || !row) return;
    const state = __cguState(opId);
    if (!state.rows) state.rows = {};
    state.rows[convoId] = row;
  };
  const __cguMarkedRow = (opId, convoId) => {
    const state = __cguState(opId);
    const row = state.rows ? state.rows[convoId || ''] : null;
    return row ? [row] : [];
  };
  // The open popups of the page: menus, pickers and dialogs.
  const __cguPopups = () =>
    __cguAll('[role="menu"], [role="listbox"], [role="dialog"], [role="alertdialog"]').filter(
      __cguOnScreen,
    );
  // Is this element inside a popup of its own?
  const __cguInPopup = (n) =>
    !!n.closest('[role="menu"], [role="listbox"], [role="dialog"], [role="alertdialog"]');
  // The state our steps leave on the page.
  //
  // Every step is a separate script, so what one step learns has to live
  // on the window to be of use to the next one.
  const __cguStateVersion = 3;
  // The state of ONE operation.
  //
  // Every step is a separate script, so what one step learns has to live
  // on the window to be of use to the next one -- but only to the steps of
  // the SAME operation. The state is therefore kept per operation id: a
  // second rename in the same tab starts from nothing, and the state of
  // the first rename cannot be mistaken for its own.
  //
  // The state carries its version and its shape. The window may hold an
  // object of its own under the same name, and an object that is not ours
  // -- another version, another shape -- is not adopted as ours.
  const __cguState = (opId) => {
    const root = window.__cguState;
    const ours =
      root &&
      typeof root === 'object' &&
      root.version === __cguStateVersion &&
      root.ops &&
      typeof root.ops === 'object'
        ? root
        : null;
    const state = ours || {version: __cguStateVersion, ops: {}};
    if (!ours) window.__cguState = state;
    const key = __cguOpKey(opId);
    if (!state.ops[key]) state.ops[key] = {seq: 0, owners: {}, acted: {}, rows: {}};
    return state.ops[key];
  };
  // The operation's state, and its marks on the page, are gone.
  //
  // An operation gives back what it left behind when it ends: the state it
  // owns, the controls it marked, the popups it named. Another operation's
  // state is not touched -- it belongs to another flow, and that flow may
  // still be running.
  //
  // The operations that are OVER may be named as well: a cleanup that did
  // not reach the page leaves its state and its markers behind, and the
  // next operation names the ones that are known to be over. Only the
  // named ones are touched: an operation that may still be running keeps
  // its state.
  const __cguCleanup = (opId, stale) => {
    const keys = [__cguOpKey(opId)];
    for (const other of String(stale || '').split(',')) {
      const name = other.trim();
      if (!name) continue;
      const key = __cguOpKey(name);
      if (keys.indexOf(key) < 0) keys.push(key);
    }
    const root = window.__cguState;
    if (root && root.ops && typeof root.ops === 'object') {
      for (const key of keys) delete root.ops[key];
    }
    for (const node of __cguAll('[data-cgu-target]')) {
      const token = node.getAttribute('data-cgu-target') || '';
      for (const key of keys) {
        if (token.indexOf('a' + key + '-') === 0) node.removeAttribute('data-cgu-target');
      }
    }
    for (const node of __cguAll('[data-cgu-popup]')) {
      const name = node.getAttribute('data-cgu-popup') || '';
      for (const key of keys) {
        if (name.indexOf('p' + key + '-') === 0) node.removeAttribute('data-cgu-popup');
      }
    }
    return true;
  };
  // A stable name for a popup, so that it can be recognised from one step
  // to the next.
  const __cguPopupName = (opId, popup) => {
    if (!popup) return '';
    const prefix = 'p' + __cguOpKey(opId) + '-';
    let name = popup.getAttribute('data-cgu-popup') || '';
    // A name of another operation is not this operation's name: the
    // popup is named again, and the name says whose it is.
    if (!name || name.indexOf(prefix) !== 0) {
      const state = __cguState(opId);
      state.seq += 1;
      name = prefix + state.seq;
      popup.setAttribute('data-cgu-popup', name);
    }
    return name;
  };
  // Record the action that is about to open a popup.
  //
  // The popups that are ON the page now are the ones that were there
  // before the click: the popup this action opens is the one that is not
  // among them. The control that is clicked is remembered too, so that a
  // real DOM link (aria-controls, aria-labelledby, nesting) can be used
  // as the proof of ownership.
  const __cguArm = (opId, owner, trigger, scope) => {
    const state = __cguState(opId);
    // The popups that are ON the page now are the ones that were there
    // before the press. They are remembered as they are -- the same
    // elements -- because a page that re-renders its menus hands out new
    // ones, and a new one is not the popup that was already open.
    const before = __cguPopups();
    state.owners[owner] = {before: before, trigger: trigger || null, scope: scope || null};
  };
  // Does the DOM say that this popup belongs to this control?
  const __cguRelated = (popup, trigger, scope) => {
    if (!popup) return false;
    if (trigger) {
      // The control names the popup.
      const named = [trigger.getAttribute('aria-controls'), trigger.getAttribute('aria-owns')]
        .filter(Boolean)
        .join(' ')
        .split(/\s+/);
      if (popup.id && named.indexOf(popup.id) >= 0) return true;
      // The control names a region the popup sits in.
      for (const id of named) {
        const holder = document.getElementById(id);
        if (holder && holder.contains(popup)) return true;
      }
      // The popup is named after the control.
      const labelled = (popup.getAttribute('aria-labelledby') || '').split(/\s+/);
      if (trigger.id && labelled.indexOf(trigger.id) >= 0) return true;
      if (trigger.contains(popup)) return true;
    }
    // The popup is inside the control's own row.
    if (scope && (scope === popup || scope.contains(popup))) return true;
    return false;
  };
  // The popup an action opened.
  //
  // The DOM has to say so: the control names the popup (aria-controls,
  // aria-owns), the popup is named after the control, or the popup sits
  // in the control's own row. A popup that merely APPEARED after the
  // click is a correlation, not a proof -- a dialog somebody else opened
  // at the same moment would be taken for ours, and the next step would
  // change their project instead of ours. So no proof, no popup: the
  // step finds nothing and waits.
  //
  // A popup that was already on the page is never the one this action
  // opened -- so a menu somebody else left open is not ours to click.
  const __cguOwned = (opId, owner) => {
    const armed = __cguState(opId).owners[owner];
    if (!armed) return [];
    const before = armed.before || [];
    const fresh = __cguPopups().filter((p) => before.indexOf(p) < 0);
    const owned = fresh.filter((p) => __cguRelated(p, armed.trigger, armed.scope));
    // The popups this operation owns are named after it: the name says
    // whose popup it is, and the cleanup takes it back.
    for (const popup of owned) __cguPopupName(opId, popup);
    return owned;
  };
  // The evidence of an identification: what was found, and why it is
  // the one that is meant.
  //
  // The evidence travels with the action: the browser presses the
  // control the page chose, and the caller can see that the page did
  // prove something before the mutation happened.
  //
  // The four ways an identification can end without a control to press
  // are four different problems, and a caller that cannot tell them
  // apart reads a control that cannot be pressed as a control that is
  // not there -- and then waits for something that will never come:
  //
  //   not_found          the control is not on the page
  //   ambiguous          more than one control could be the one meant
  //   ownership_unproven the page does not say whose the control is
  //   not_actionable     the control is proven, but cannot be used
  const __cguEvidence = (owner, why) => ({
    found: true,
    unique: true,
    owner: owner || '',
    why: why || '',
  });
  // The evidence of an identification that did not succeed.
  const __cguNoEvidence = (kind, why) => ({
    found: false,
    unique: false,
    owner: '',
    why: why || '',
    kind: kind,
  });
  // The control the BROWSER has to press.
  //
  // The page finds the control and proves whose it is; the browser
  // presses it. `element.click()` dispatches an event without the
  // browser's hit testing, so it can act on a control that is covered,
  // has no size, or does not take pointer events -- a control no user
  // could press, and for a project or a title that is the wrong thing
  // to change. So the step hands the target over: it marks the one
  // element it chose, and the caller presses that element through the
  // browser, which does the hit testing and refuses what a user could
  // not press.
  const __cguTarget = (opId, el) => {
    const state = __cguState(opId);
    const prefix = 'a' + __cguOpKey(opId) + '-';
    for (const node of __cguAll('[data-cgu-target]')) {
      const token = node.getAttribute('data-cgu-target') || '';
      if (token.indexOf(prefix) === 0) node.removeAttribute('data-cgu-target');
    }
    state.seq += 1;
    // The token carries the operation's id, so a selector of one
    // operation can never be the selector of another.
    const token = prefix + state.seq;
    el.setAttribute('data-cgu-target', token);
    return '[data-cgu-target="' + token + '"]';
  };
  // Hand a control this step chose to the browser.
  //
  // The step does not press it itself: the caller presses it through the
  // browser and then asks the step again, and the step reports what the
  // page shows after that.
  const __cguAct = (opId, owner, target, evidence) => {
    const state = __cguState(opId);
    state.acted[owner] = true;
    const selector = __cguTarget(opId, target);
    const proof = Object.assign({}, evidence || {});
    proof.selector = selector;
    // The state of the target when it was chosen: a control that was
    // already out of the user's reach is not pressed.
    proof.visible = __cguOnScreen(target);
    return JSON.stringify({
      ok: false,
      act: {selector: selector, action: 'click'},
      evidence: proof,
    });
  };
  // Has this step already handed a control to the browser?
  const __cguActed = (opId, owner) => !!__cguState(opId).acted[owner];
  // The controls a step needs, in ONE popup.
  //
  // The popup is the one the action opened -- never "the only one on the
  // page": a page can have several popups open at once, and the last one
  // in the DOM is not necessarily the one that belongs to this step.
  const __cguPopupHits = (popup, sel, match) => {
    if (!popup) return [];
    const hits = [];
    for (const node of __cguAll(sel, popup)) {
      if (match(node)) hits.push(node);
    }
    return hits;
  };
