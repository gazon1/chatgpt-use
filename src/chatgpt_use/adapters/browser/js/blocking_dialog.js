(() => {
  const d = [...document.querySelectorAll('[role="dialog"],[role="alertdialog"]')]
    .find(x => x.getClientRects().length > 0);
  return JSON.stringify({text: d ? (d.innerText || '').trim().slice(0, 400) : ''});
})()