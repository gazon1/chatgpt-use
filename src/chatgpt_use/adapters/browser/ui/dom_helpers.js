

  const __cguAll = (sel, root) => [...(root || document).querySelectorAll(sel)];
  const __cguText = (n) => (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
  const __cguLabel = (n) => (n.getAttribute('aria-label') || '').trim();
  // Is this element on the page, as the user sees it?
  //
  // Not on the page: the hidden attribute, aria-hidden, an inert subtree,
  // display:none and visibility:hidden -- on the element or on any
  // ancestor. A control that is in the DOM but not on the screen is not a
  // control the user can use, and clicking it acts on nothing.
  const __cguVisible = (n) => {
    if (!n || !n.getAttribute) return false;
    for (let p = n; p; p = p.parentElement) {
      if (p.hasAttribute('hidden')) return false;
      if (p.getAttribute('aria-hidden') === 'true') return false;
      if (p.hasAttribute('inert')) return false;
      const style = getComputedStyle(p);
      if (!style) continue;
      if (style.display === 'none') return false;
      if (style.visibility === 'hidden' || style.visibility === 'collapse') return false;
    }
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
        __cguVisible(a) &&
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
  // The sidebar entry of ONE conversation.
  //
  // Zero entries and two entries are both no entry: the first is not
  // there, and the second does not say which one is the conversation's.
  const __cguConvoEntry = (convoId) => {
    const entries = __cguSidebarConvoLinks(convoId);
    return entries.length === 1 ? entries[0] : null;
  };
  // The control that opens ONE conversation's own menu, and the row it
  // sits in.
  //
  // It sits next to the entry, in the same list row -- a few levels up,
  // because the app wraps the entry in its own divs. The walk stops at a
  // scope that holds several conversations: that is the sidebar's list,
  // and a menu found there could belong to another conversation.
  const __cguMenuButton = (entry) => {
    let scope = entry;
    for (let depth = 0; depth < 4 && scope; depth += 1) {
      const convos = __cguAll('a[href]', scope).filter(
        (a) => __cguUrlIds(a.getAttribute('href') || '').conversation,
      );
      if (convos.length > 1) return null;
      const buttons = __cguAll('button, [role="button"]', scope).filter(
        (n) =>
          __cguVisible(n) &&
          !n.disabled &&
          (/^(more|more options|more actions|options|open chat menu|conversation menu|chat menu|open menu)$/i.test(
            __cguLabel(n),
          ) ||
            /^(more|options|⋯|…)$/i.test(__cguText(n))),
      );
      // Two menu controls in one scope do not say which one is the
      // conversation's own menu.
      if (buttons.length === 1) return {button: buttons[0], scope: scope};
      if (buttons.length > 1) return null;
      scope = scope.parentElement;
    }
    return null;
  };
  // The row of one conversation, marked by the step that opened its menu.
  //
  // An inline rename replaces the conversation's link with a field, so
  // the link is gone by the time the field is typed into. The mark is
  // what keeps the field and the conversation together: it is put on the
  // row, and it survives the row's own content changing.
  const __cguMarkRow = (convoId, row) => {
    if (!convoId || !row) return;
    for (const node of __cguAll('[data-cgu-convo-row]')) {
      if (node.getAttribute('data-cgu-convo-row') !== convoId) {
        node.removeAttribute('data-cgu-convo-row');
      }
    }
    row.setAttribute('data-cgu-convo-row', convoId);
  };
  const __cguMarkedRow = (convoId) =>
    convoId
      ? __cguAll('[data-cgu-convo-row]').filter(
          (n) => n.getAttribute('data-cgu-convo-row') === convoId,
        )
      : [];
  // The open popups of the page: menus, pickers and dialogs.
  const __cguPopups = () =>
    __cguAll('[role="menu"], [role="listbox"], [role="dialog"], [role="alertdialog"]').filter(
      __cguVisible,
    );
  // The controls the step needs, in the open popups.
  //
  // A page can have several popups open at once, and the last one in the
  // DOM is not necessarily the one the action opened. So a popup is found
  // by what it holds: the control is used only when exactly one match is
  // on the page. Two matches are ambiguous, and neither is used.
  const __cguPopupHits = (sel, match) => {
    const hits = [];
    for (const popup of __cguPopups()) {
      for (const node of __cguAll(sel, popup)) {
        if (match(node)) hits.push(node);
      }
    }
    return hits;
  };
