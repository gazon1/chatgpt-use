

  const __cguAll = (sel, root) => [...(root || document).querySelectorAll(sel)];
  const __cguText = (n) => (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
  const __cguLabel = (n) => (n.getAttribute('aria-label') || '').trim();
  const __cguVisible = (n) => {
    if (!n || !n.getAttribute) return false;
    if (n.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
    for (let p = n.parentElement; p; p = p.parentElement) {
      if (getComputedStyle(p).display === 'none') return false;
    }
    return true;
  };
  // The open popup, if the page has one: a menu, a picker or a dialog.
  const __cguPopup = () => {
    const open = __cguAll('[role="menu"], [role="listbox"], [role="dialog"], [role="alertdialog"]')
      .filter(__cguVisible);
    return open.length ? open[open.length - 1] : null;
  };
  // The visible links that point at ONE conversation.
  const __cguConvoLinks = (convoId) => {
    if (!convoId) return [];
    return __cguAll('a[href*="/c/"]').filter(
      (a) => __cguVisible(a) && (a.getAttribute('href') || '').includes(convoId),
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
  // The sidebar entry of ONE conversation, found by its id.
  const __cguConvoEntry = (convoId) => {
    const sidebar = __cguSidebarConvoLinks(convoId);
    if (sidebar.length) return sidebar[0];
    const links = __cguConvoLinks(convoId);
    return links.length ? links[links.length - 1] : null;
  };
  // The control that opens ONE conversation's own menu.
  //
  // It sits next to the entry, in the same list row — a few levels up,
  // because the app wraps the entry in its own divs. The walk stops at a
  // scope that holds several conversations: that is the sidebar's list, and
  // a menu found there could belong to another conversation.
  const __cguMenuButton = (entry) => {
    let scope = entry;
    for (let depth = 0; depth < 4 && scope; depth += 1) {
      if (__cguAll('a[href*="/c/"]', scope).length > 1) return null;
      const btn = __cguAll('button, [role="button"]', scope).find(
        (n) =>
          __cguVisible(n) &&
          !n.disabled &&
          (/^(more|more options|more actions|options|open chat menu|conversation menu|chat menu|open menu)$/i.test(
            __cguLabel(n),
          ) ||
            /^(more|options|\u22ef|\u2026)$/i.test(__cguText(n))),
      );
      if (btn) return btn;
      scope = scope.parentElement;
    }
    return null;
  };
  // The project and the conversation of a URL, read as path segments.
  //
  // A project is /g/<project> and a conversation is /c/<conversation>; a
  // conversation inside a project carries both. Anything else says
  // nothing, and nothing is never a membership.
  const __cguUrlIds = (href) => {
    const path = String(href || '').split('#')[0].split('?')[0];
    const parts = path.split('/').filter(Boolean);
    let project = '';
    let conversation = '';
    for (let i = 0; i < parts.length; i += 1) {
      if (parts[i] === 'g' && parts[i + 1]) project = parts[i + 1];
      if (parts[i] === 'c' && parts[i + 1]) conversation = parts[i + 1];
    }
    return {project: project, conversation: conversation};
  };
