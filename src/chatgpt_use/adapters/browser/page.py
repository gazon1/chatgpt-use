"""The page: the DOM probes, and what they are allowed to say.

This module knows how to *ask* the page and how to read the answer. It knows
nothing about when to ask, what a turn is, or what a failure means — that is
the conversation adapter's and the turn state machine's business.

The probes below are the JavaScript of the Rust reference, byte for byte.
They are behaviour, not cosmetics: a selector that changes is a selector that
silently stops finding the composer.

The `Page` protocol is what the turn state machine talks to. It is small
enough to be faked — the failure corpus is decided by a fake page, with no
browser anywhere near it.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from ...domain.errors import AppError, ErrorKind
from ...domain.turn import (
    ComposerState,
    Fingerprint,
    LoginProbe,
    PageState,
    RefreshOutcome,
    ServerTurn,
    UserTurns,
)
from .chrome_use import ChromeUse

__all__ = [
    "JS_ASSISTANT_COUNT",
    "JS_BLOCKING_DIALOG",
    "JS_CLEAR_COMPOSER",
    "JS_CLICK_STOP",
    "JS_COMPOSER",
    "JS_COMPOSER_FINGERPRINT",
    "JS_CONVO_ID",
    "JS_DISMISS_DIALOG",
    "JS_DISPATCH_ENTER",
    "JS_LAST_ASSISTANT",
    "JS_NEW_CHAT_IN_PLACE",
    "JS_STATE",
    "JS_USER_TURNS",
    "JS_WANTS_LOGIN",
    "PILL_SELECTOR",
    "RATE_LIMIT_RE",
    "SEND_BUTTON_SELECTOR",
    "ChromeUsePage",
    "Page",
    "js_ensure_project",
    "js_file_into_project",
    "js_insert_text",
    "js_open_and_refresh",
    "js_open_convo_in_place",
    "js_open_project_in_place",
    "js_project_ready",
    "js_server_final",
]

#: The rate-limit phrase set, in every language ChatGPT says it in.
RATE_LIMIT_RE = (
    r"/too many requests|requests too quickly|太多请求|太多要求|过于频繁|過於頻繁|"
    r"リクエストが多すぎます|リクエストの頻度が高すぎます|요청이 너무 많습니다|"
    r"너무 많은 요청|요청을 너무 빠르게/i"
)

#: A connector pill in the composer is an @-mentioned app, not message text.
PILL_SELECTOR = (
    r"""'[data-id^="plugin:"][data-keyword], [app-mention-path^="app://"]"""
    r"""[app-mention-display-name][contenteditable="false"]'"""
)

#: The send button. The loose (`*=`) selectors are scoped to the composer
#: form; the exact test ids stay page-wide. There is deliberately no "stop"
#: in here: once the send lands, the button becomes the stop button, and
#: clicking it would stop the reply we are waiting for.
SEND_BUTTON_SELECTOR = (
    'button[data-testid="send-button"], '
    'button[data-testid="fruitjuice-send-button"], '
    "button#composer-submit-button, "
    'form:has([data-cgu-composer]) button[data-testid*="send"], '
    'form:has([data-cgu-composer]) button[aria-label*="Send" i], '
    'form:has([data-cgu-composer]) button[aria-label*="发送"], '
    'form[data-chatgpt-composer] button[type="submit"]'
)

#: The turn helpers: user turns, assistant turns, their text and identities.
JS_TURN_HELPERS = r"""
  const __cguOuter = (els) => els.filter(e => !els.some(o => o !== e && o.contains(e)));
  const __cguUnits = (role, group) => __cguOuter([...document.querySelectorAll(
    `[data-message-author-role="${role}"], [data-content-search-unit-key$=":${role}"], ` +
    `[data-chatgpt-search-unit-key$=":${role}"], [data-turn-key]:has(${group}, ` +
    `[data-content-search-unit-key$=":${role}"], [data-chatgpt-search-unit-key$=":${role}"])`)]);
  const __cguUsers = () => __cguUnits('user', '[data-user-message-bubble]');
  const __cguAssistants = () => __cguUnits('assistant',
    '[data-conversation-role="assistant"], [data-chatgpt-agent-turn-start]');
  const __cguParts = (el) => {
    if (!el.matches('[data-turn-key]')) return [el];
    const own = __cguOuter([...el.querySelectorAll('[data-conversation-role="assistant"], ' +
      '[data-message-author-role="assistant"], [data-content-search-unit-key$=":assistant"], ' +
      '[data-chatgpt-search-unit-key$=":assistant"]')]);
    return own.length ? own : __cguOuter([...el.querySelectorAll('.markdown')]);
  };
  const __cguText = (el) => el ? __cguParts(el)
    .map(e => (e.innerText || e.textContent || '').trim()).filter(Boolean).join('\n\n') : '';
  const __cguReplyText = () => {
    const a = __cguAssistants();
    const last = a[a.length - 1];
    if (!last) return '';
    const turn = (e) => { const t = e.closest('[data-turn-id]'); return t && t.getAttribute('data-turn-id'); };
    const users = __cguUsers();
    const lastUser = users[users.length - 1];
    if (!lastUser) return __cguText(last);
    // Only what follows the latest question is its reply. A grouped turn is
    // both its user and its assistant unit, so it counts as following itself.
    const after = a.filter(e => e === lastUser ||
      !(e.compareDocumentPosition(lastUser) & Node.DOCUMENT_POSITION_FOLLOWING));
    const id = turn(last);
    const tail = id ? after.filter(e => turn(e) === id) : after;
    return tail.map(__cguText).filter(Boolean).join('\n\n');
  };
  const __cguUserIds = () => {
    const ids = [];
    const known = [...document.querySelectorAll('[data-turn-id-container]')]
      .map(e => e.getAttribute('data-turn-id-container')).filter(Boolean);
    for (const u of __cguUsers()) {
      const key = u.getAttribute('data-turn-key');
      if (key) { ids.push('group:' + key); continue; }
      const unit = u.getAttribute('data-content-search-unit-key') || u.getAttribute('data-chatgpt-search-unit-key');
      if (unit) { ids.push('unit:' + unit); continue; }
      const t = u.closest('[data-turn-id]');
      const id = t && t.getAttribute('data-turn-id');
      if (id) ids.push(id);
    }
    for (const g of document.querySelectorAll('[data-turn-key]')) known.push('group:' + g.getAttribute('data-turn-key'));
    return {ids, known};
  };
"""

#: The composer helper: the one visible composer, if there is exactly one.
JS_COMPOSER_HELPER = r"""
  const __cguComposer = () => {
    const hidden = (n) => {
      for (let p = n.closest('[data-app-shell-page-surface]'); p;
           p = p.parentElement && p.parentElement.closest('[data-app-shell-page-surface]')) {
        if (getComputedStyle(p).display === 'none') return true;
      }
      return !!n.closest('[hidden], [aria-hidden="true"], [inert]');
    };
    const all = [...document.querySelectorAll(
      '#prompt-textarea, [data-testid="prompt-textarea"], ' +
      '[contenteditable="true"][data-lexical-editor="true"], ' +
      'form[data-chatgpt-composer] [contenteditable="true"][role="textbox"], ' +
      'form [data-composer-markdown][contenteditable="true"][role="textbox"]')]
      .filter(n => !hidden(n) && !n.closest('[data-turn-key], [data-message-author-role], .markdown'));
    const live = all.filter(n => !all.some(o => o !== n && n.contains(o)));
    for (const n of document.querySelectorAll('[data-cgu-composer]')) {
      if (!(live.length === 1 && live[0] === n)) n.removeAttribute('data-cgu-composer');
    }
    if (live.length !== 1) return null;
    live[0].setAttribute('data-cgu-composer', '1');
    return live[0];
  };
"""

#: Synthetic Enter, for a page that swallowed the real one.
JS_DISPATCH_ENTER = r"""(() => {
  const el = document.querySelector('[data-cgu-composer]') || document.querySelector('#prompt-textarea');
  if (!el) return { ok: false };
  el.focus();
  for (const type of ['keydown', 'keypress', 'keyup']) {
    el.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
  }
  return { ok: true };
})()"""

#: The stop button, for cancelling a generation.
JS_CLICK_STOP = r"""(() => {
  const b = document.querySelector('button[data-testid="stop-button"], button[data-testid="composer-stop-button"], ' +
    'form button[type="button"][aria-label="Stop"], button[aria-label="Stop streaming"], button[aria-label="Stop generating"]');
  if (b) b.click();
  return JSON.stringify({clicked: !!b});
})()"""

#: Is this the signed-out page? Its login/sign-up buttons, or an auth URL.
JS_WANTS_LOGIN = r"""(() => JSON.stringify({login:
  /\/auth\/|auth\.openai\.com/.test(location.href) ||
  !!document.querySelector('[data-testid="login-button"],[data-testid="signup-button"]'),
  path: location.pathname, title: document.title.slice(0, 80)}))()"""

#: The text of a visible dialog, if any. Read only once a turn has stalled, to
#: report WHAT is blocking it rather than guess (a usage-limit notice, say).
JS_BLOCKING_DIALOG = r"""(() => {
  const d = [...document.querySelectorAll('[role="dialog"],[role="alertdialog"]')]
    .find(x => x.getClientRects().length > 0);
  return JSON.stringify({text: d ? (d.innerText || '').trim().slice(0, 400) : ''});
})()"""

#: Composer presence + rate-limit dialog.
JS_COMPOSER = (
    "(() => {"
    + JS_COMPOSER_HELPER
    + r"""
  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .map(d => d.textContent || '').join(' ');
  return JSON.stringify({
    composer: !!__cguComposer(),
    limited: """
    + RATE_LIMIT_RE
    + r""".test(dlg),
  });
})()"""
)

#: Generation state: stop button present? newest assistant text? rate-limited?
JS_STATE = (
    "(() => {"
    + JS_TURN_HELPERS
    + r"""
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
    limited: """
    + RATE_LIMIT_RE
    + r""".test(dlg),
    atext: __cguReplyText()
  });
})()"""
)

#: The full innerText of the last assistant message.
JS_LAST_ASSISTANT = (
    "(() => {"
    + JS_TURN_HELPERS
    + r"""
  return JSON.stringify(__cguReplyText());
})()"""
)

#: The conversation UUID this tab is showing, or "" on a not-yet-persisted new
#: chat (the id only materializes after the first turn).
JS_CONVO_ID = r"""(() => {
  const m = location.pathname.match(/\/c\/([0-9a-f-]{36})/i);
  return JSON.stringify(m ? m[1] : "");
})()"""

#: How many assistant turns are rendered — the baseline the poll loop compares
#: against.
JS_ASSISTANT_COUNT = (
    "(() => {"
    + JS_TURN_HELPERS
    + r"""
  return JSON.stringify(__cguAssistants().length);
})()"""
)

#: The user turns as a snapshot — count plus identities.
JS_USER_TURNS = (
    "(() => {"
    + JS_TURN_HELPERS
    + r"""
  const {ids, known} = __cguUserIds();
  return JSON.stringify({count: __cguUsers().length, ids, known});
})()"""
)

#: Empty the composer.
JS_CLEAR_COMPOSER = (
    "(() => {"
    + JS_COMPOSER_HELPER
    + r"""
  const c = __cguComposer();
  if (!c) return JSON.stringify({ok: false});
  c.focus();
  document.execCommand('selectAll');
  document.execCommand('delete');
  return JSON.stringify({ok: true});
})()"""
)

#: Dismiss the rate-limit dialog, if it is the one on screen.
JS_DISMISS_DIALOG = (
    r"""(() => {
  const dlg = [...document.querySelectorAll('[role="dialog"]')]
    .find(d => """
    + RATE_LIMIT_RE
    + r""".test(d.textContent || ''));
  if (!dlg) return JSON.stringify({ok: false});
  const btn = [...dlg.querySelectorAll('button')]
    .find(b => /^(got it|ok|dismiss|close|知道了|了解|关闭|關閉|확인|알겠습니다|閉じる)$/i.test((b.textContent || '').trim()));
  if (btn) { btn.click(); return JSON.stringify({ok: true}); }
  return JSON.stringify({ok: false});
})()"""
)

#: What the composer holds: a count and an order-sensitive hash. The Rust twin
#: is `domain.turn.composer_fingerprint`; the two must agree.
JS_COMPOSER_FINGERPRINT = (
    "(() => {"
    + JS_COMPOSER_HELPER
    + "\n  const PILLS = "
    + PILL_SELECTOR
    + ";"
    + r"""
  const c = __cguComposer();
  // Connector pills (an @-mentioned app) are not message text.
  let t = '';
  if (c) {
    const k = c.cloneNode(true);
    k.querySelectorAll(PILLS).forEach(n => n.remove());
    t = k.innerText || k.textContent || '';
  }
  const isWs = (u) =>
    (u >= 0x09 && u <= 0x0d) || u === 0x20 || u === 0x85 || u === 0xa0 ||
    u === 0x1680 || (u >= 0x2000 && u <= 0x200a) || u === 0x2028 ||
    u === 0x2029 || u === 0x202f || u === 0x205f || u === 0x3000 || u === 0xfeff;
  let n = 0;
  let h = 0x811c9dc5;
  for (let i = 0; i < t.length; i++) {
    const u = t.charCodeAt(i);
    if (isWs(u)) continue;
    n++;
    h = (h ^ (u & 0xff)) >>> 0;
    h = Math.imul(h, 0x01000193) >>> 0;
    h = (h ^ (u >>> 8)) >>> 0;
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return JSON.stringify({n: n, h: h});
})()"""
)

#: The access token of the signed-in session, cached in the page for five
#: minutes.
JS_TOKEN_PRELUDE = r"""
const __cguToken = async () => {
  try {
    const now = Date.now();
    const c = window.__cguTok;
    if (c && c.token && c.until > now) return c.token;
    const s = await fetch('/api/auth/session', {credentials: 'include'}).then(r => r.json());
    if (!s || !s.accessToken) return null;
    const exp = Date.parse(s.expires || '');
    const cap = now + 300000;
    const until = Number.isFinite(exp) ? Math.min(exp - 60000, cap) : cap;
    window.__cguTok = {token: s.accessToken, until: until};
    return s.accessToken;
  } catch (e) {
    return null;
  }
};
"""

#: Open a fresh chat through the app's own "New chat" control — one backend
#: request instead of the forty-five a navigation costs.
JS_NEW_CHAT_IN_PLACE = r"""(() => {
  if (!/(^|\.)chatgpt\.com$/.test(location.hostname)) {
    return JSON.stringify({ok: false, error: 'not on chatgpt.com'});
  }
  const cands = [...document.querySelectorAll('a, button, [role="button"]')];
  const hit = cands.find(el => {
    const al = (el.getAttribute('aria-label') || '').trim();
    const tx = (el.textContent || '').trim();
    return /^new chat$/i.test(al) || /^new chat$/i.test(tx);
  });
  if (!hit) return JSON.stringify({ok: false, error: 'no new-chat control'});
  hit.click();
  return JSON.stringify({ok: true});
})()"""


def js_project_ready(gizmo_id: str) -> str:
    """Is the composer the PROJECT's composer?

    `chrome-use open` can return while the previous top-level page is still
    showing its composer; a bare composer check passes against THAT, and the
    next turn would then be composed outside the project. So the gate is the
    URL as well: the project page is `/g/<gizmo_id>/project` and stays on that
    path until the prompt is sent.
    """
    return (
        "(() => {"
        + JS_COMPOSER_HELPER
        + "\n  const gid = "
        + json.dumps(gizmo_id)
        + ";\n"
        + r"""
  return JSON.stringify({
    composer: !!__cguComposer(),
    in_project: (location.href || '').includes(gid),
  });
})()"""
    )


def js_open_and_refresh(name: str) -> str:
    """Open the connector's detail pane and click its Refresh button.

    One self-contained page script, because both buttons respond to a JS
    `.click()`: the connector's own button opens the detail, and the detail's
    `Refresh` button re-runs `tools/list` against our server.
    """
    return (
        r"""(async () => {
  const name = """
        + json.dumps(name)
        + r""".toLowerCase();
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const dialog = () => document.querySelector('[role="dialog"]');

  // Wait for the settings modal to render after navigation.
  let d = null;
  for (let i = 0; i < 20; i++) { d = dialog(); if (d && /connector|apps/i.test(d.textContent||'')) break; await sleep(300); }
  if (!d) return JSON.stringify({ok: false, step: 'no-settings-dialog', controls: []});

  const buttonsIn = root => [...root.querySelectorAll('button')]
    .filter(b => b.getAttribute('role') !== 'tab');
  const labels = root => buttonsIn(root).map(b => (b.textContent||'').trim()).filter(t => t && t.length <= 40);

  // Step 1: open the connector whose button text STARTS WITH the name
  // (tolerates a trailing "DEV"/badge). Skip the nav tabs and unrelated rows.
  let connBtn = null;
  for (const b of buttonsIn(d)) {
    const t = (b.textContent || '').trim().toLowerCase();
    if (t.startsWith(name) && t.length <= name.length + 12) { connBtn = b; break; }
  }
  if (!connBtn) return JSON.stringify({ok: false, step: 'connector-not-found', controls: labels(d).slice(0,25)});
  const connLabel = (connBtn.textContent||'').trim();
  connBtn.click();

  // Step 2: wait for the detail pane, then click the Refresh button.
  let refreshBtn = null;
  for (let i = 0; i < 20; i++) {
    await sleep(300);
    const dd = dialog(); if (!dd) continue;
    for (const b of buttonsIn(dd)) {
      const t = (b.textContent || '').trim();
      if (/^(refresh|re-?sync|reconnect|reload)$/i.test(t)) { refreshBtn = b; break; }
    }
    if (refreshBtn) break;
  }
  if (!refreshBtn) return JSON.stringify({ok: false, step: 'refresh-not-found', controls: labels(dialog()||d).slice(0,25)});
  const rLabel = (refreshBtn.textContent||'').trim();
  refreshBtn.click();
  await sleep(1500);
  return JSON.stringify({ok: true, connector: connLabel, refresh: rLabel});
})()"""
    )


def js_insert_text(text: str) -> str:
    """The script that puts `text` into the composer.

    The text is inserted with `execCommand('insertText')` and never typed: a
    typed newline in the ProseMirror editor is a submit.
    """
    return (
        "(() => {\n"
        + JS_COMPOSER_HELPER
        + "\n  const c = __cguComposer();\n"
        + "  if (!c) return JSON.stringify({ok: false, error: 'composer not found'});\n"
        + "  c.focus();\n"
        + "  const ok = document.execCommand('insertText', false, "
        + json.dumps(text)
        + ");\n"
        + "  return JSON.stringify({ok});\n"
        + "})()"
    )


def js_open_convo_in_place(convo_id: str) -> str:
    """Switch to an already-open conversation through the SPA's own sidebar
    link, rather than navigating: nine backend requests instead of forty-five.
    """
    return (
        r"""(() => {
  if (!/(^|\.)chatgpt\.com$/.test(location.hostname)) {
    return JSON.stringify({ok: false, error: 'not on chatgpt.com'});
  }
  const want = """
        + json.dumps(convo_id)
        + r""";
  const link = [...document.querySelectorAll('a[href*="/c/"]')]
    .find(a => (a.getAttribute('href') || '').includes(want));
  if (!link) return JSON.stringify({ok: false, error: 'conversation not in the sidebar'});
  link.click();
  return JSON.stringify({ok: true});
})()"""
    )


def js_open_project_in_place(gizmo_id: str) -> str:
    """Open a Project through its sidebar link instead of navigating to it."""
    return (
        r"""(() => {
  if (!/(^|\.)chatgpt\.com$/.test(location.hostname)) {
    return JSON.stringify({ok: false, error: 'not on chatgpt.com'});
  }
  const want = """
        + json.dumps(gizmo_id)
        + r""";
  // Only the link to the project PAGE. The sidebar also lists conversations
  // inside the project, whose hrefs carry the same gizmo id; clicking one opens
  // that old conversation, and the readiness check (URL contains the gizmo id)
  // would pass on it, so the new prompt would land in the old chat.
  const link = [...document.querySelectorAll('a[href*="/g/"]')]
    .find(a => {
      const href = a.getAttribute('href') || '';
      return href.includes(want) && /\/project\/?$/.test(href);
    });
  if (!link) return JSON.stringify({ok: false, error: 'project not in the sidebar'});
  link.click();
  return JSON.stringify({ok: true});
})()"""
    )


def js_server_final(convo_id: str) -> str:
    """What the conversation record says about the last turn.

    The record is a TREE — editing a prompt or regenerating forks it — so the
    live thread is `current_node`'s parent chain, not `Object.values(mapping)`.
    The walk breaks at the first user message, which is what keeps the
    previous turn's reply from being reported as this turn's answer.
    """
    return (
        r"""(async () => {
  """
        + JS_TOKEN_PRELUDE
        + r"""
  try {
    const tok = await __cguToken();
    if (!tok) return JSON.stringify({ok: false, error: 'not signed in'});
    const r = await fetch('/backend-api/conversation/' + """
        + json.dumps(convo_id)
        + r""", {
      credentials: 'include',
      headers: {Authorization: 'Bearer ' + tok},
    });
    if (!r.ok) return JSON.stringify({ok: false, error: 'HTTP ' + r.status});
    const j = await r.json();
    const map = j.mapping || {};
    const chain = [];
    const seen = {};
    let cur = j.current_node;
    while (cur && map[cur] && !seen[cur]) { seen[cur] = 1; chain.push(map[cur]); cur = map[cur].parent; }
    const textOf = (c2) => {
      if (!c2) return '';
      if (Array.isArray(c2.parts)) {
        return c2.parts.map(p => typeof p === 'string' ? p : (p && p.text) || '')
          .filter(Boolean).join('\n').trim();
      }
      return typeof c2.content === 'string' ? c2.content.trim() : '';
    };
    // chain is leaf -> root, so the first qualifying assistant message is the last one.
    // Only messages AFTER the latest user turn belong to this turn: walking past
    // it would find the previous turn's reply and report it as this one, done.
    for (const n of chain) {
      const m = n.message;
      if (!m || !m.author) continue;
      if (m.author.role === 'user') break;
      if (m.author.role !== 'assistant') continue;
      // A stopped or length-capped turn is closed (end_turn true) but its text
      // is partial; only finish_details tells it from a real finish. Report it
      // even with no text, which is how a turn stopped early looks.
      const fd = (m.metadata && m.metadata.finish_details) || {};
      if (fd.type === 'interrupted' || fd.type === 'max_tokens') {
        return JSON.stringify({ok: true, done: true, text: textOf(m.content), finish: fd.type,
                                reason: fd.reason || null, async_status: null});
      }
      if (m.weight === 0) continue;
      const ct = m.content && m.content.content_type;
      if (ct === 'reasoning_recap' || ct === 'thoughts') continue;
      const t = textOf(m.content);
      if (!t) continue;
      return JSON.stringify({ok: true, done: m.end_turn === true, text: t,
                              finish: fd.type || null, reason: fd.reason || null,
                              async_status: j.async_status === undefined ? null : j.async_status});
    }
    return JSON.stringify({ok: true, done: false, text: '',
                            async_status: j.async_status === undefined ? null : j.async_status});
  } catch (e) {
    return JSON.stringify({ok: false, error: String(e)});
  }
})()"""
    )


def js_file_into_project(convo_id: str, gizmo_id: str) -> str:
    """Move an existing conversation into a Project, server-side.

    The escape hatch for when ChatGPT's project PAGE will not render: the
    conversation can be created in a plain chat and filed afterwards.
    """
    return (
        r"""(async () => {
  """
        + JS_TOKEN_PRELUDE
        + r"""
  try {
    const tok = await __cguToken();
    if (!tok) return JSON.stringify({ok: false, error: 'not signed in'});
    const r = await fetch('/backend-api/conversation/' + """
        + json.dumps(convo_id)
        + r""", {
      method: 'PATCH',
      credentials: 'include',
      headers: {Authorization: 'Bearer ' + tok, 'Content-Type': 'application/json'},
      body: JSON.stringify({gizmo_id: """
        + json.dumps(gizmo_id)
        + r"""}),
    });
    if (!r.ok) return JSON.stringify({ok: false, error: 'HTTP ' + r.status});
    return JSON.stringify({ok: true});
  } catch (e) {
    return JSON.stringify({ok: false, error: String(e)});
  }
})()"""
    )


def js_ensure_project(name: str) -> str:
    """Resolve or create a ChatGPT Project by exact display name."""
    return (
        r"""(async () => {
  """
        + JS_TOKEN_PRELUDE
        + r"""
  try {
    const name = """
        + json.dumps(name)
        + r""";
    const tok = await __cguToken();
    if (!tok) return JSON.stringify({ok: false, error: 'no accessToken in /api/auth/session'});
    const h = {Authorization: 'Bearer ' + tok, 'Content-Type': 'application/json'};
    const find = async () => {
      const r = await fetch(
        '/backend-api/gizmos/snorlax/sidebar?conversations_per_gizmo=0',
        {credentials: 'include', headers: h});
      if (!r.ok) throw new Error('project list HTTP ' + r.status);
      for (const it of (await r.json()).items || []) {
        const g = it.gizmo && it.gizmo.gizmo;
        if (g && g.display && g.display.name === name) return g.id;
      }
      return null;
    };
    let id = await find();
    if (id) return JSON.stringify({ok: true, id, created: false});
    const mk = await fetch('/backend-api/projects', {
      method: 'POST', credentials: 'include', headers: h,
      body: JSON.stringify({name: name, instructions: ''})});
    if (!mk.ok) return JSON.stringify({ok: false, error: 'project create HTTP ' + mk.status});
    const j = await mk.json().catch(() => null);
    id = j && ((j.gizmo && (j.gizmo.id || (j.gizmo.gizmo && j.gizmo.gizmo.id))) || j.id);
    if (!id) id = await find();
    if (!id) return JSON.stringify({ok: false, error: 'created but could not resolve id'});
    return JSON.stringify({ok: true, id, created: true});
  } catch (e) { return JSON.stringify({ok: false, error: String(e)}); }
})()"""
    )


class Page(Protocol):
    """What the turn state machine may ask of a page.

    Every call carries the caller's remaining budget: a probe that outlives
    the turn is a probe that has to be killed, and the budget is what says
    how long that may take.
    """

    async def composer(self, timeout: float) -> ComposerState:
        """Is there a composer to type into?"""
        ...

    async def state(self, timeout: float) -> PageState | None:
        """What is the page showing right now? `None` when it could not be read."""
        ...

    async def user_turns(self, timeout: float) -> UserTurns:
        """The user turns the page is showing."""
        ...

    async def fingerprint(self, timeout: float) -> Fingerprint | None:
        """What the composer holds."""
        ...

    async def login(self, timeout: float) -> LoginProbe:
        """Is this the signed-out page?"""
        ...

    async def blocking_dialog(self, timeout: float) -> str:
        """The text of a visible dialog, if any."""
        ...

    async def last_assistant(self, timeout: float) -> str:
        """The text of the last assistant message."""
        ...

    async def convo_id(self, timeout: float) -> str:
        """The conversation id this tab is showing, or ""."""
        ...

    async def insert_text(self, text: str, timeout: float) -> bool:
        """Put `text` into the composer."""
        ...

    async def clear_composer(self, timeout: float) -> bool:
        """Empty the composer."""
        ...

    async def dispatch_enter(self, timeout: float) -> bool:
        """Press Enter in the composer, synthetically."""
        ...

    async def click(self, selector: str, timeout: float) -> None:
        """Click the first element matching `selector`."""
        ...

    async def click_stop(self, timeout: float) -> bool:
        """Press the stop button — the only way to end a generation."""
        ...

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        """Is the composer the project's own composer?"""
        ...

    async def press(self, key: str, timeout: float) -> None:
        """Press a key."""
        ...

    async def new_chat_in_place(self, timeout: float) -> bool:
        """Start a fresh chat through the app's own control."""
        ...

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        """Switch to an open conversation through the sidebar."""
        ...

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        """Open a project through the sidebar."""
        ...

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        """The id of the project called `name`, creating it if needed."""
        ...

    async def file_into_project(self, convo_id: str, gizmo_id: str, timeout: float) -> bool:
        """Move a conversation into a project, server-side."""
        ...

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        """What the conversation record says about the last turn."""
        ...

    async def dismiss_dialog(self, timeout: float) -> bool:
        """Dismiss the rate-limit dialog."""
        ...

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        """Open a URL in this tab."""
        ...

    async def close(self, timeout: float) -> None:
        """Close this tab."""
        ...


class ChromeUsePage:
    """A page driven through `chrome-use`."""

    def __init__(self, chrome: ChromeUse) -> None:
        self.chrome = chrome

    async def composer(self, timeout: float) -> ComposerState:
        value = await self.chrome.eval(JS_COMPOSER, timeout=timeout)
        data = _mapping(value) or {}
        return ComposerState(
            composer=_bool(data.get("composer")),
            limited=_bool(data.get("limited")),
        )

    async def state(self, timeout: float) -> PageState | None:
        value = await self.chrome.eval(JS_STATE, timeout=timeout)
        data = _mapping(value)
        if data is None:
            return None
        return PageState(
            stop=_bool(data.get("stop")),
            tool_active=_bool(data.get("tool_active")),
            convo=_text(data.get("convo")),
            user_count=_int(data.get("user_count")),
            assistant_count=_int(data.get("assistant_count")),
            limited=_bool(data.get("limited")),
            atext=_text(data.get("atext")),
        )

    async def user_turns(self, timeout: float) -> UserTurns:
        value = await self.chrome.eval(JS_USER_TURNS, timeout=timeout)
        data = _mapping(value) or {}
        return UserTurns(
            count=_int(data.get("count")),
            ids=tuple(_text(item) for item in _list(data.get("ids"))),
            known=tuple(_text(item) for item in _list(data.get("known"))),
        )

    async def fingerprint(self, timeout: float) -> Fingerprint | None:
        value = await self.chrome.eval(JS_COMPOSER_FINGERPRINT, timeout=timeout)
        data = _mapping(value)
        if data is None:
            return None
        return Fingerprint(n=_int(data.get("n")), h=_int(data.get("h")))

    async def login(self, timeout: float) -> LoginProbe:
        try:
            value = await self.chrome.eval(JS_WANTS_LOGIN, timeout=timeout)
        except AppError as exc:
            if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
                # A timeout or a cancellation says the browser did not answer,
                # not that the page is readable — it is not evidence about the
                # page at all, so it is not swallowed. The Rust reference
                # treats the same two as fatal (`fatal_eval_error`).
                raise
            # A login claim needs positive evidence: an unreadable page is not
            # a login page.
            return LoginProbe(readable=False)
        except Exception:
            return LoginProbe(readable=False)
        data = _mapping(value)
        if data is None:
            return LoginProbe(readable=False)
        return LoginProbe(
            login=_bool(data.get("login")),
            path=_text(data.get("path")),
            title=_text(data.get("title")),
        )

    async def blocking_dialog(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_BLOCKING_DIALOG, timeout=timeout)
        data = _mapping(value) or {}
        return _text(data.get("text"))

    async def last_assistant(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_LAST_ASSISTANT, timeout=timeout)
        return _text(value)

    async def convo_id(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_CONVO_ID, timeout=timeout)
        return _text(value)

    async def insert_text(self, text: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_insert_text(text), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def clear_composer(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_CLEAR_COMPOSER, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def dispatch_enter(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_DISPATCH_ENTER, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def click(self, selector: str, timeout: float) -> None:
        await self.chrome.click(selector, timeout=timeout)

    async def click_stop(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_CLICK_STOP, timeout=timeout)
        return _bool((_mapping(value) or {}).get("clicked"))

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_project_ready(gizmo_id), timeout=timeout)
        data = _mapping(value) or {}
        return _bool(data.get("composer")) and _bool(data.get("in_project"))

    async def press(self, key: str, timeout: float) -> None:
        await self.chrome.press(key, timeout=timeout)

    async def new_chat_in_place(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_NEW_CHAT_IN_PLACE, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_open_convo_in_place(convo_id), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_open_project_in_place(gizmo_id), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        value = await self.chrome.eval(js_ensure_project(name), timeout=timeout)
        data = _mapping(value)
        if data is None or not _bool(data.get("ok")):
            return None
        return _text(data.get("id")), _bool(data.get("created"))

    async def file_into_project(self, convo_id: str, gizmo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_file_into_project(convo_id, gizmo_id), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        value = await self.chrome.eval(js_server_final(convo_id), timeout=timeout)
        data = _mapping(value)
        if data is None or not _bool(data.get("ok")):
            return None
        return ServerTurn(
            done=_bool(data.get("done")),
            text=_text(data.get("text")),
            finish=_text(data.get("finish")) or None,
            reason=_text(data.get("reason")) or None,
        )

    async def dismiss_dialog(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_DISMISS_DIALOG, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        await self.chrome.open(url, timeout=timeout, profile=profile)

    async def close(self, timeout: float) -> None:
        await self.chrome.close()

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        """Open the connector's settings page and click its Refresh button.

        The bounds are the Rust reference's: a navigation and a page script
        each get at most thirty seconds and at least five.
        """
        seconds = max(5.0, min(30.0, timeout))
        await self.open(url, seconds)
        value = await self.chrome.eval(js_open_and_refresh(connector), timeout=seconds)
        data = _mapping(value) or {}
        if _bool(data.get("ok")):
            return RefreshOutcome(
                ok=True,
                connector=_text(data.get("connector")),
                refresh=_text(data.get("refresh")) or "Refresh",
            )
        return RefreshOutcome(
            ok=False,
            step=_text(data.get("step")) or "unknown",
            controls=tuple(_text(item) for item in _list(data.get("controls"))),
        )


def _mapping(value: Any) -> dict[str, Any] | None:
    """The value as an object, or `None` when it is not one."""
    if isinstance(value, dict):
        return value
    return None


def _bool(value: Any) -> bool:
    return bool(value) if isinstance(value, bool) else False


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
