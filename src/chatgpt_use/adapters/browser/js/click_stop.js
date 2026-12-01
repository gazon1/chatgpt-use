(() => {
  const b = document.querySelector('button[data-testid="stop-button"], button[data-testid="composer-stop-button"], ' +
    'form button[type="button"][aria-label="Stop"], button[aria-label="Stop streaming"], button[aria-label="Stop generating"]');
  if (b) b.click();
  return JSON.stringify({clicked: !!b});
})()