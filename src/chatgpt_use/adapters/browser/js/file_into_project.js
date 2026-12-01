(async () => {
  __CGU_TOKEN_PRELUDE__
  try {
    const tok = await __cguToken();
    if (!tok) return JSON.stringify({ok: false, error: 'not signed in'});
    const r = await fetch('/backend-api/conversation/' + __CGU_CONVO_ID__, {
      method: 'PATCH',
      credentials: 'include',
      headers: {Authorization: 'Bearer ' + tok, 'Content-Type': 'application/json'},
      body: JSON.stringify({gizmo_id: __CGU_GIZMO_ID__}),
    });
    if (!r.ok) return JSON.stringify({ok: false, error: 'HTTP ' + r.status});
    return JSON.stringify({ok: true});
  } catch (e) {
    return JSON.stringify({ok: false, error: String(e)});
  }
})()