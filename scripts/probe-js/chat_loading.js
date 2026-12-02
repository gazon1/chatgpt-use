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
  // "Visible" as a user would mean it: rendered, not transparent, on screen,
  // and reachable — the browser's own hit test decides the last part.
  const __cguEdges = (b) => {
    const left = b.left || 0;
    const top = b.top || 0;
    return { left, top, right: left + (b.width || 0), bottom: top + (b.height || 0) };
  };
  const __cguHit = (n) => {
    const box = n.getBoundingClientRect();
    const x = box.left + box.width / 2;
    const y = box.top + box.height / 2;
    // The browser knows what a click at that point would reach: it accounts
    // for clipping containers, overlays and stacking on its own. Hand-rolled
    // rectangle math only ever guessed at that, and guessed wrong often
    // enough to click something else. No hit test means no answer — and no
    // answer is not a click.
    if (typeof document.elementFromPoint !== 'function') return false;
    const at = document.elementFromPoint(x, y);
    if (!at) return false;
    return at === n || n.contains(at);
  };
  const __cguShown = (n) => {
    const style = getComputedStyle(n);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (parseFloat(style.opacity || '1') === 0) return false;
    const box = n.getBoundingClientRect();
    // A box with no area is not a control anyone can see or press.
    if (!(box.width > 0 && box.height > 0)) return false;
    // The ancestors decide as well. `opacity` is not inherited (a child of a
    // faded box keeps its own opacity) and `display:none` removes the whole
    // subtree, so the element's own style says nothing about what the page
    // actually shows.
    //
    // `visibility` needs no such walk: it is inherited, so a hidden ancestor
    // already shows up in this element's own computed style.
    for (let p = n.parentElement; p; p = p.parentElement) {
      const ps = getComputedStyle(p);
      if (ps.display === 'none') return false;
      if (parseFloat(ps.opacity || '1') === 0) return false;
    }
    // A box with no position reported (a synthetic page) cannot be placed;
    // only an explicitly empty viewport is treated as "off screen".
    const me = __cguEdges(box);
    const vh = window.innerHeight || 0;
    const vw = window.innerWidth || 0;
    if (vh > 0 && (me.bottom <= 0 || me.top >= vh)) return false;
    if (vw > 0 && (me.right <= 0 || me.left >= vw)) return false;
    // And the last word is the browser's: is this control what a click at its
    // own centre would reach?
    if (!__cguHit(n)) return false;
    return true;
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
    // Exactly one usable Retry, or none: two controls that both look like the
    // error's own make the choice a guess, and a guess here is a click the
    // user did not ask for.
    const usable = (panel) => {
      const found = [...panel.querySelectorAll('button, [role="button"]')].filter(
        (b) => __cguRetryText.test((b.textContent || '').trim()) && __cguUsableButton(b),
      );
      return found.length === 1 ? found[0] : null;
    };
    // The declared surface is a BOUND on the search, never the answer: a
    // dialog can hold several actions, a nested component, or another
    // function's Retry, and pressing the wrong one is worse than not
    // recovering at all. `section` and `article` are not even a bound — they
    // are ordinary layout, often the whole conversation.
    const declared = holder.closest(
      '[role="alert"],[role="alertdialog"],[role="dialog"],[role="status"]',
    );
    // Walk out from the message itself, and accept a box only while it holds
    // NOTHING but the message and its own controls. The first box that carries
    // a usable Retry under that rule is the panel; anything else is ambiguous
    // and is refused.
    for (let panel = holder, depth = 0; panel && depth < 6; panel = panel.parentElement, depth++) {
      if (panel === document.body || panel === document.documentElement) break;
      if (panel.matches('main, section, article, form') && panel !== declared) break;
      const rest = (panel.textContent || '').replace(__cguLimitMessage, '');
      const labels = [...panel.querySelectorAll('button, [role="button"]')]
        .map((b) => b.textContent || '')
        .join('');
      const other = rest.replace(labels, '').trim();
      const button = usable(panel);
      if (other) {
        // Something else lives in this box. A Retry here belongs to whatever
        // that is, or to nothing identifiable — either way it is not ours.
        return { panel: holder, button: null };
      }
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
