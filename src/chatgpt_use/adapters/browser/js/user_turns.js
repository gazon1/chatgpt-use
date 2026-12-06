(() => {__CGU_TURN_HELPERS__
  // The text of a USER turn: the message as the page shows it. A grouped
  // turn holds the question AND the answer, so the question is read from the
  // bubble that holds it -- the answer must not be mistaken for the message
  // that was sent, and the turn's own buttons are not part of it either.
  const userText = (el) => {
    if (!el) return '';
    // The part of the turn that holds the question: the bubble, or the unit
    // that carries the user role. A turn that holds the answer as well must
    // not have the answer read as the message that was sent.
    const part = el.querySelector('[data-user-message-bubble], ' +
      '[data-message-author-role="user"], [data-content-search-unit-key$=":user"], ' +
      '[data-chatgpt-search-unit-key$=":user"]');
    const clone = (part || el).cloneNode(true);
    clone.querySelectorAll('button, [role="button"], svg, [aria-hidden="true"]')
      .forEach(n => n.remove());
    return (clone.textContent || '').trim();
  };
  // The identity of a turn and the text of the same turn, taken together:
  // a new turn says that *something* landed, and only its own text says
  // whether it was OUR prompt. Every identified turn is reported, not a
  // window of the last few: a prompt that landed must not be missed
  // because other turns arrived after it.
  //
  // The identity is derived the way __cguUserIds derives it, and the two
  // must stay the same: a text is only worth reporting when the turn it
  // belongs to can be named, and the name has to be the name the rest of
  // the page uses for that turn.
  const ids = [];
  const texts = [];
  for (const u of __cguUsers()) {
    const key = u.getAttribute('data-turn-key');
    let id = null;
    if (key) {
      id = 'group:' + key;
    } else {
      const unit = u.getAttribute('data-content-search-unit-key') ||
        u.getAttribute('data-chatgpt-search-unit-key');
      if (unit) {
        id = 'unit:' + unit;
      } else {
        const t = u.closest('[data-turn-id]');
        const turnId = t && t.getAttribute('data-turn-id');
        if (turnId) id = turnId;
      }
    }
    // A turn that cannot be named has no text to pair with an identity.
    if (id === null) continue;
    ids.push(id);
    texts.push(userText(u));
  }
  // The identities the page already holds, virtualized ones included: a
  // turn that was there before is not a receipt of this prompt.
  const {known} = __cguUserIds();
  return JSON.stringify({count: __cguUsers().length, ids, known, texts});
})()
