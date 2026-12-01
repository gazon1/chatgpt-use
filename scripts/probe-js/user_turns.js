(() => {
  const __cguOuter = (els) => els.filter(e => !els.some(o => o !== e && o.contains(e)));
  const __cguUnits = (role, group) => __cguOuter([...document.querySelectorAll(
    `[data-message-author-role="${role}"], [data-content-search-unit-key$=":${role}"], ` +
    `[data-chatgpt-search-unit-key$=":${role}"], [data-turn-key]:has(${group}, ` +
    `[data-content-search-unit-key$=":${role}"], [data-chatgpt-search-unit-key$=":${role}"])`)]);
  const __cguUsers = () => __cguUnits('user', '[data-user-message-bubble]');
  const __cguAssistants = () => __cguUnits('assistant',
    '[data-conversation-role="assistant"], [data-chatgpt-agent-turn-start]');
  const __cguParts = (el) => {
    if (!el.matches('[data-turn-key]')) return [el];
    const own = __cguOuter([...el.querySelectorAll('[data-conversation-role="assistant"], ' +
      '[data-message-author-role="assistant"], [data-content-search-unit-key$=":assistant"], ' +
      '[data-chatgpt-search-unit-key$=":assistant"]')]);
    return own.length ? own : __cguOuter([...el.querySelectorAll('.markdown')]);
  };
  const __cguText = (el) => el ? __cguParts(el)
    .map(e => (e.innerText || e.textContent || '').trim()).filter(Boolean).join('\n\n') : '';
  const __cguReplyText = () => {
    const a = __cguAssistants();
    const last = a[a.length - 1];
    if (!last) return '';
    const turn = (e) => { const t = e.closest('[data-turn-id]'); return t && t.getAttribute('data-turn-id'); };
    const users = __cguUsers();
    const lastUser = users[users.length - 1];
    if (!lastUser) return __cguText(last);
    // Only what follows the latest question is its reply. A grouped turn is
    // both its user and its assistant unit, so it counts as following itself.
    const after = a.filter(e => e === lastUser ||
      !(e.compareDocumentPosition(lastUser) & Node.DOCUMENT_POSITION_FOLLOWING));
    const id = turn(last);
    const tail = id ? after.filter(e => turn(e) === id) : after;
    return tail.map(__cguText).filter(Boolean).join('\n\n');
  };
  const __cguUserIds = () => {
    const ids = [];
    const known = [...document.querySelectorAll('[data-turn-id-container]')]
      .map(e => e.getAttribute('data-turn-id-container')).filter(Boolean);
    for (const u of __cguUsers()) {
      const key = u.getAttribute('data-turn-key');
      if (key) { ids.push('group:' + key); continue; }
      const unit = u.getAttribute('data-content-search-unit-key') || u.getAttribute('data-chatgpt-search-unit-key');
      if (unit) { ids.push('unit:' + unit); continue; }
      const t = u.closest('[data-turn-id]');
      const id = t && t.getAttribute('data-turn-id');
      if (id) ids.push(id);
    }
    for (const g of document.querySelectorAll('[data-turn-key]')) known.push('group:' + g.getAttribute('data-turn-key'));
    return {ids, known};
  };

  const {ids, known} = __cguUserIds();
  return JSON.stringify({count: __cguUsers().length, ids, known});
})()