(() => {
  const names = ["a.png","error.png"];
  const composer = document.querySelector('[data-cgu-composer]');
  const form = composer && composer.closest('form');
  if (!form) return JSON.stringify({form: false, tiles: 0, uploading: 0, failed: 0});
  const tiles = [...form.querySelectorAll('[role="button"].composer-attachment-surface')];
  const uploading = form.querySelectorAll('[role="progressbar"], [aria-busy="true"]').length;
  const isName = (t) => names.some(n => {
    const stem = n.replace(/\.[^.]+$/, '');
    if (t === n || (t === stem && !/^(failed|error|unable)$/.test(stem))) return true;
    const cut = t.split(/…|\.\.\./)[0];
    return cut !== t && cut.length > 0 && n.startsWith(cut);
  });
  const saysFailed = (t) => {
    for (const n of names) t = t.split(n).join(' ');
    return /failed|error|couldn.t|unable/.test(t);
  };
  const failed = tiles.filter(t => {
    if (t.matches('[aria-invalid="true"]') || t.querySelector('[role="alert"], [aria-invalid="true"]')) return true;
    const walk = document.createTreeWalker(t, 4);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const text = (n.nodeValue || '').trim().toLowerCase();
      if (text && !isName(text) && saysFailed(text)) return true;
    }
    return false;
  }).length;
  return JSON.stringify({form: true, tiles: tiles.length, uploading, failed});
})()