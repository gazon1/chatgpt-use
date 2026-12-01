(() => {
  // The chat-specific temporary load limit. This is NOT the account-wide
  // throttle ("Too many requests"): the account serves other chats fine, and
  // this one chat is refused. Issue #32 recovers from it, so the exact
  // message is reported as it is shown.
  const NEEDLE = 'A temporary limit is preventing this chat from loading. Try again later.';
  const text = document.body ? (document.body.innerText || '') : '';
  const at = text.indexOf(NEEDLE);
  return JSON.stringify({loading: at >= 0, message: at >= 0 ? NEEDLE : ''});
})()
