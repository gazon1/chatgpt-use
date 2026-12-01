(() => JSON.stringify({login:
  /\/auth\/|auth\.openai\.com/.test(location.href) ||
  !!document.querySelector('[data-testid="login-button"],[data-testid="signup-button"]'),
  path: location.pathname, title: document.title.slice(0, 80)}))()