(() => {
  // Prepare the visible composer for an image upload: stamp the composer
  // form's own multi-file input as `[data-cgu-upload]`, which is what
  // chrome-use's `upload` targets.
  //
  // It does NOT touch attachments that are already there. The tiles in a
  // composer belong to whoever put them there, and this tool cannot tell its
  // own leftovers from files the user attached by hand — so clearing the
  // composer is a decision for `_upload_images`, which refuses instead. The
  // previous version clicked what it guessed were remove buttons, which
  // silently deleted a user's attachments (PR #48 review, round six).
  const composer = document.querySelector('[data-cgu-composer]');
  const form = composer && composer.closest('form');
  if (!form) return JSON.stringify({ok: false, error: 'composer form not found'});
  document.querySelectorAll('[data-cgu-upload]').forEach(e => e.removeAttribute('data-cgu-upload'));
  const inputs = [...form.querySelectorAll('input[type="file"]')];
  const input = inputs.find(i => i.multiple && i.accept === '')
    || inputs.find(i => i.multiple && /image/.test(i.accept) && !/video/.test(i.accept));
  if (!input) {
    return JSON.stringify({
      ok: false,
      error: 'no file input on the composer (' + inputs.length + ' inputs)',
    });
  }
  input.setAttribute('data-cgu-upload', '1');
  return JSON.stringify({ok: true});
})()
