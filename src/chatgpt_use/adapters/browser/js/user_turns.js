(() => {__CGU_TURN_HELPERS__
  // The text of a USER turn: the message as the page shows it. A grouped
  // turn holds the question AND the answer, so the question is read from the
  // bubble that holds it -- the answer must not be mistaken for the message
  // that was sent, and the turn's own buttons are not part of it either.
  const userText = (el) => {
    if (!el) return '';
    const bubble = el.querySelector('[data-user-message-bubble]');
    const clone = (bubble || el).cloneNode(true);
    clone.querySelectorAll('button, [role="button"], svg, [aria-hidden="true"]')
      .forEach(n => n.remove());
    return (clone.textContent || '').trim();
  };
  const {ids, known} = __cguUserIds();
  // The last few user turns are reported with their text: a new turn says
  // that *something* landed, and only its text says whether it was OUR
  // prompt. Three turns are enough to tell our prompt from a turn that
  // arrived after it.
  const texts = __cguUsers().slice(-3).map(userText);
  return JSON.stringify({count: __cguUsers().length, ids, known, texts});
})()
