(() => {
  // The chat-specific temporary load limit, and the Retry control that belongs
  // to it (issue #32). Both probes need the same answer to "where is the
  // panel, and is its Retry clickable", so the rule lives here once: a Retry
  // is only ever the button INSIDE the panel that shows the exact message —
  // never a retry elsewhere on the page, which would reload something else.
  const __cguLimitMessage =
    'A temporary limit is preventing this chat from loading. Try again later.';
  const __cguHidden = (n) => !!n.closest('[hidden], [aria-hidden="true"], [inert]');
  // "Visible" is the box, not the presence: both the real page and the offline
  // fixtures answer `getBoundingClientRect`, so a control that is there but not
  // rendered — a collapsed or display:none Retry — is not counted.
  const __cguShown = (n) => {
    const style = getComputedStyle(n);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const box = n.getBoundingClientRect();
    return box.width > 0 || box.height > 0;
  };
  const __cguRetryText = /^(retry|try again|retry loading|重试|重試|再試行|다시 시도)$/i;
  const __cguUsableButton = (b) =>
    !b.disabled && b.getAttribute('aria-disabled') !== 'true' && !__cguHidden(b) && __cguShown(b);
  const __cguLimitPanel = () => {
    // The deepest element carrying the message is the message itself; the
    // panel is the container around it, and only that container is searched —
    // a Retry that belongs to some other failure on the page is never ours.
    const holders = [...document.querySelectorAll('body *')]
      .filter((n) => (n.innerText || n.textContent || '').includes(__cguLimitMessage))
      .sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
    const holder = holders[0];
    if (!holder) return { panel: null, button: null };
    const usable = (panel) =>
      [...panel.querySelectorAll('button, [role="button"]')].find(
        (b) => __cguRetryText.test((b.textContent || '').trim()) && __cguUsableButton(b),
      );
    // The error container is the nearest ancestor that DECLARES itself an
    // error surface. `section` and `article` are deliberately not in this list:
    // they are ordinary layout, often the whole page or the conversation, so
    // treating one as the boundary would let an unrelated Retry inside it be
    // pressed — the exact thing this probe exists to prevent.
    const declared = holder.closest(
      '[role="alert"],[role="alertdialog"],[role="dialog"],[role="status"]',
    );
    if (declared) return { panel: declared, button: usable(declared) || null };
    // No declared container: walk out only while nothing but the message and
    // its own controls is in the box, and never past the layout elements that
    // could hold a different function's buttons.
    for (let panel = holder, depth = 0; panel && depth < 4; panel = panel.parentElement, depth++) {
      if (panel.matches('body, main, section, article, form')) break;
      const rest = (panel.textContent || '').replace(__cguLimitMessage, '');
      const labels = [...panel.querySelectorAll('button, [role="button"]')]
        .map((b) => b.textContent || '')
        .join('');
      if (rest.replace(labels, '').trim()) break;
      const button = usable(panel);
      if (button) return { panel, button };
    }
    return { panel: holder, button: null };
  };

  // The chat-specific temporary load limit. This is NOT the account-wide
  // throttle ("Too many requests"): the account serves other chats fine, and
  // this one chat is refused. Issue #32 recovers from it, so the message is
  // reported as it is shown, and `retry` says whether a usable Retry control
  // sits in the SAME panel — the only button the recovery may press.
  const { panel, button } = __cguLimitPanel();
  const loading = !!panel;
  return JSON.stringify({
    loading,
    message: loading ? __cguLimitMessage : '',
    retry: !!button,
  });
})()
