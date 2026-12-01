(() => {
  const target = "Latest";
  for (const el of document.querySelectorAll('[role="menuitemradio"]')) {
    if (el.closest('[inert], [hidden], [data-active="false"]')) continue;
    if ((el.textContent || '').trim() === target) {
      el.click();
      return JSON.stringify({ok: true});
    }
  }
  return JSON.stringify({ok: false});
})()