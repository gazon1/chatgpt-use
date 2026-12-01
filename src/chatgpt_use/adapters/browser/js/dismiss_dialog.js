(() => {
  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .find(d => __CGU_RATE_LIMIT__.test(d.textContent || ''));
  if (!dlg) return JSON.stringify({ok: false});
  const btn = [...dlg.querySelectorAll('button')]
    .find(b => /^(got it|ok|dismiss|close|知道了|了解|关闭|關閉|확인|알겠습니다|閉じる)$/i.test((b.textContent || '').trim()));
  if (btn) { btn.click(); return JSON.stringify({ok: true}); }
  return JSON.stringify({ok: false});
})()