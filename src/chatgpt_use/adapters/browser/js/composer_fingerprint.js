(() => {__CGU_COMPOSER_HELPER__
  const PILLS = __CGU_PILLS__;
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
})()