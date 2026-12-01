(async () => {
  const name = __CGU_NAME__.toLowerCase();
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const dialog = () => document.querySelector('[role="dialog"]');

  // Wait for the settings modal to render after navigation.
  let d = null;
  for (let i = 0; i < 20; i++) { d = dialog(); if (d && /connector|apps/i.test(d.textContent||'')) break; await sleep(300); }
  if (!d) return JSON.stringify({ok: false, step: 'no-settings-dialog', controls: []});

  const buttonsIn = root => [...root.querySelectorAll('button')]
    .filter(b => b.getAttribute('role') !== 'tab');
  const labels = root => buttonsIn(root).map(b => (b.textContent||'').trim()).filter(t => t && t.length <= 40);

  // Step 1: open the connector whose button text STARTS WITH the name
  // (tolerates a trailing "DEV"/badge). Skip the nav tabs and unrelated rows.
  let connBtn = null;
  for (const b of buttonsIn(d)) {
    const t = (b.textContent || '').trim().toLowerCase();
    if (t.startsWith(name) && t.length <= name.length + 12) { connBtn = b; break; }
  }
  if (!connBtn) return JSON.stringify({ok: false, step: 'connector-not-found', controls: labels(d).slice(0,25)});
  const connLabel = (connBtn.textContent||'').trim();
  connBtn.click();

  // Step 2: wait for the detail pane, then click the Refresh button.
  let refreshBtn = null;
  for (let i = 0; i < 20; i++) {
    await sleep(300);
    const dd = dialog(); if (!dd) continue;
    for (const b of buttonsIn(dd)) {
      const t = (b.textContent || '').trim();
      if (/^(refresh|re-?sync|reconnect|reload)$/i.test(t)) { refreshBtn = b; break; }
    }
    if (refreshBtn) break;
  }
  if (!refreshBtn) return JSON.stringify({ok: false, step: 'refresh-not-found', controls: labels(dialog()||d).slice(0,25)});
  const rLabel = (refreshBtn.textContent||'').trim();
  refreshBtn.click();
  await sleep(1500);
  return JSON.stringify({ok: true, connector: connLabel, refresh: rLabel});
})()