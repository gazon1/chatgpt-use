(() => {__CGU_RETRY_PANEL__
  // Click the Retry control of the chat-loading limit (issue #32). Only the
  // button inside the panel that shows the message, and only once: the caller
  // owns the attempt budget, so this reports exactly what it did.
  const { panel, button } = __cguLimitPanel();
  if (!panel || !button) return JSON.stringify({clicked: false, message: panel ? __cguLimitMessage : ''});
  button.click();
  return JSON.stringify({clicked: true, message: __cguLimitMessage});
})()
