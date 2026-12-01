(() => {__CGU_TURN_HELPERS__
  const stop = !!document.querySelector(
    'button[data-testid="stop-button"], button[data-testid="composer-stop-button"], button[aria-label*="Stop" i]'
  );
  const a = __cguAssistants();
  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .map(d => d.textContent || '').join(' ');
  // A connector turn is multi-step: ChatGPT shows "Calling tool" / "Searching" /
  // "Running…" indicators while a tool runs (a build/test can take MINUTES). Treat
  // the turn as still in progress while any such active-tool marker is present, so
  // we don't scrape an intermediate ("I'll check next…") message instead of the
  // final report, and so we don't give up mid-build. Match PRESENT-tense action
  // verbs only — never past-tense "Thought for Xs" / "Worked for Xs", which persist
  // as static disclosures AFTER the turn ends and would wedge us as forever-active.
  // IMPORTANT: only scan UI chips (buttons), NOT prose. The progress indicator
  // ChatGPT shows while a connector tool runs is a button/disclosure whose text
  // starts with a present-tense action verb ("Running…", "Searching…"). Scanning
  // <div>/<span> too would also match the assistant's OWN words ("Running cargo
  // test…", "Reading Cargo.toml…") in the finished answer — which kept the turn
  // "active" forever and never settled. Verbs are present-progressive only; never
  // past-tense ("Ran"/"Searched"/"Thought for Xs"), which persist after the turn.
  const ACTIVE = /^(calling|searching|running|using|analyzing|analysing|executing|fetching|connecting|generating|working on)\b/i;
  const tool_active = [...document.querySelectorAll('button, [role="button"]')]
    .filter(b => !b.closest('[data-message-author-role], [data-conversation-role]')) // exclude in-message buttons
    .some(b => {
      const t = (b.textContent || '').trim();
      return t.length > 0 && t.length <= 24 && ACTIVE.test(t);
    });
  const cm = location.pathname.match(/\/c\/([0-9a-f-]{36})/i);
  return JSON.stringify({
    stop,
    tool_active,
    convo: cm ? cm[1] : "",
    user_count: __cguUsers().length,
    assistant_count: a.length,
    limited: __CGU_RATE_LIMIT__.test(dlg),
    atext: __cguReplyText()
  });
})()