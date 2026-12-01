(() => {
  const m = location.pathname.match(/\/c\/([0-9a-f-]{36})/i);
  return JSON.stringify(m ? m[1] : "");
})()