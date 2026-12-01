(async () => {
  __CGU_TOKEN_PRELUDE__
  try {
    const name = __CGU_NAME__;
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
})()