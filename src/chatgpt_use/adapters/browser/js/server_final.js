(async () => {
  __CGU_TOKEN_PRELUDE__
  try {
    const tok = await __cguToken();
    if (!tok) return JSON.stringify({ok: false, error: 'not signed in'});
    const r = await fetch('/backend-api/conversation/' + __CGU_CONVO_ID__, {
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
})()