(() => {__CGU_RETRY_PANEL__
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
