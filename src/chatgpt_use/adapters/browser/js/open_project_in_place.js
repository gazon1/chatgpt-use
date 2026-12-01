(() => {
  if (!/(^|\.)chatgpt\.com$/.test(location.hostname)) {
    return JSON.stringify({ok: false, error: 'not on chatgpt.com'});
  }
  const want = __CGU_GIZMO_ID__;
  // Only the link to the project PAGE. The sidebar also lists conversations
  // inside the project, whose hrefs carry the same gizmo id; clicking one opens
  // that old conversation, and the readiness check (URL contains the gizmo id)
  // would pass on it, so the new prompt would land in the old chat.
  const link = [...document.querySelectorAll('a[href*="/g/"]')]
    .find(a => {
      const href = a.getAttribute('href') || '';
      return href.includes(want) && /\/project\/?$/.test(href);
    });
  if (!link) return JSON.stringify({ok: false, error: 'project not in the sidebar'});
  link.click();
  return JSON.stringify({ok: true});
})()