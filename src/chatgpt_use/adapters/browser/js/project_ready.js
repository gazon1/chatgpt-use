(() => {__CGU_COMPOSER_HELPER__
  const gid = __CGU_GIZMO_ID__;

  return JSON.stringify({
    composer: !!__cguComposer(),
    in_project: (location.href || '').includes(gid),
  });
})()