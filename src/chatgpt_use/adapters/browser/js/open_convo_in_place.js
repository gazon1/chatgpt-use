(() => {
  if (!/(^|\.)chatgpt\.com$/.test(location.hostname)) {
    return JSON.stringify({ok: false, error: 'not on chatgpt.com'});
  }
  const want = __CGU_CONVO_ID__;
  const link = [...document.querySelectorAll('a[href*="/c/"]')]
    .find(a => (a.getAttribute('href') || '').includes(want));
  if (!link) return JSON.stringify({ok: false, error: 'conversation not in the sidebar'});
  link.click();
  return JSON.stringify({ok: true});
})()