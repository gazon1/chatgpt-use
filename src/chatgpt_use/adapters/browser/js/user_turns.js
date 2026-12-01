(() => {__CGU_TURN_HELPERS__
  const {ids, known} = __cguUserIds();
  return JSON.stringify({count: __cguUsers().length, ids, known});
})()