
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
