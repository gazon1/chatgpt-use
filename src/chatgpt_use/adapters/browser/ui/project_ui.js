// The Project operations, through the visible UI only.
//
// Finding a project by its display name, creating one, and filing a
// conversation into one are all reads of the page's own controls. No
// private endpoint is involved, and a control that cannot be found is
// reported -- never guessed at.
//
// The steps:
//   lookup      the page's own list of projects, matched by exact name
//   open_new    the new-project control
//   name_field  the name field of the dialog that control opens
//   confirm     the dialog's own create control
//   menu        the chat's own menu
//   move        that menu's move-to-project entry
//   pick        the project in the picker, matched by exact name
//   member      whether the conversation is in the project
//
// A step that reports 'wait' has touched nothing: the control it needs
// is not on the page yet, and asking again is safe. A step that fails
// outright is not asked again -- it may have clicked something, and a
// second click would do it twice.
//
// Every popup a step works in is the popup that step's own action
// opened -- and the DOM has to say so: the control names the popup,
// or the popup sits in the control's own row. A menu, a dialog, a
// picker that was already on the page belongs to somebody else, and
// is never used; a popup that merely appeared after the click is not
// ours either, and the step waits instead of touching it.
//
// The configuration is baked into the script, except that a page that sets
// `window.__cguProject` overrides it -- that is how the offline DOM
// fixtures drive one probe through many cases.
(() => {
__CGU_DOM_HELPERS__
  const cfg = Object.assign(
    {
      step: __CGU_STEP__,
      name: __CGU_NAME__,
      convo: __CGU_CONVO_ID__,
      gizmo: __CGU_GIZMO_ID__,
      op: __CGU_OP_ID__,
    },
    window.__cguProject || {},
  );

  const CLICKABLE = 'button, [role="button"], [role="menuitem"], [role="option"], a';
  // The area the page keeps its project list in. The area is not the
  // proof: what it holds is. An area without a project link and
  // without the control that creates one is not the list.
  const PROJECT_AREA = 'nav, aside, [role="navigation"], [data-testid*="sidebar" i]';
  // The region that shows where the conversation lives: the breadcrumb.
  //
  // A link in the body of a chat is not a place -- a message may link to
  // a project without the conversation being in it. Only the page's own
  // breadcrumb says which project the conversation is in.
  const BREADCRUMB = '[aria-label*="breadcrumb" i], [data-testid*="breadcrumb" i]';
  // The shape of the list of a project's conversations.
  //
  // A list is not any block of the page that happens to hold links: a
  // message with two links in it is not a list, and neither is an
  // unrelated block of the page. The page has to NAME the container as a
  // collection of conversations, and the container has to belong to the
  // project in front of us. Everything else says nothing, and nothing is
  // not a no.
  // The name of a COLLECTION of conversations.
  //
  // The name has to describe a collection: a block called 'conversation
  // details' is one conversation and its details, and a row called
  // 'conversation' is a row. Neither of them is the list of the
  // conversations, and a container that says nothing about itself is not
  // a list either.
  const CONVO_COLLECTION =
    /conversations\b|conversation[-_ ]?(list|history|collection|items|chats|index)/i;
  // A MESSAGE of the chat. A link in a message is a mention: the message
  // talks about the conversation, it does not list it.
  const MESSAGE = '[data-message-author-role]';
  // A failure the page answered with.
  //
  // The kind says WHICH of the four problems it is, so that a caller can
  // tell a control that is not there from one that cannot be pressed:
  // the first may still appear, the second never becomes pressable.
  const fail = (kind, error, count, ready, why) =>
    JSON.stringify({
      ok: false,
      error: error,
      kind: kind,
      count: count || 0,
      ready: !!ready,
      evidence: __cguNoEvidence(kind, why || error),
    });
  // Nothing was touched: the page is not ready for this step yet.
  const wait = (kind, error, why) =>
    JSON.stringify({
      ok: false,
      error: error,
      kind: kind,
      count: 0,
      wait: true,
      evidence: __cguNoEvidence(kind, why || error),
    });
  // The page's own links to its projects.
  const project_links = () =>
    __cguAll('a[href]').filter((a) => {
      if (!__cguOnScreen(a)) return false;
      const href = a.getAttribute('href') || '';
      if (!/\/g\/[^/]+\/project\/?$/.test(__cguPath(href))) return false;
      return !!__cguUrlIds(href).project;
    });
  // The page's own control that creates a project.
  // The control that creates a project, whether it can be pressed or not.
  //
  // A control that is there but disabled is a different answer from a
  // control that is not there, and the caller has to be able to say which
  // one it is: only the first is worth reporting as "not actionable".
  const create_controls = () =>
    __cguAll(CLICKABLE).filter(
      (n) =>
        __cguOnScreen(n) &&
        /^(new|create)\s+project$/i.test(__cguLabel(n) || __cguText(n)),
    );
  // The one container the project list is in.
  //
  // The list is found by what it holds: the project's own links, or
  // the control that creates one. A link elsewhere on the page is not
  // a list, and a navigation area that holds neither is not one either.
  // Two areas that both hold project links do not say which one is the
  // list, so the list is not found at all.
  const project_area = () => {
    const linkAreas = [];
    for (const a of project_links()) {
      const area = a.closest(PROJECT_AREA);
      if (area && linkAreas.indexOf(area) < 0) linkAreas.push(area);
    }
    if (linkAreas.length === 1) return linkAreas[0];
    if (linkAreas.length > 1) return null;
    const controlAreas = [];
    for (const c of create_controls()) {
      const area = c.closest(PROJECT_AREA);
      if (area && controlAreas.indexOf(area) < 0) controlAreas.push(area);
    }
    return controlAreas.length === 1 ? controlAreas[0] : null;
  };
  // The page's own list of projects, read as name and id.
  const project_entries = () => {
    const area = project_area();
    if (!area) return [];
    return project_links()
      .filter((a) => area.contains(a))
      .map((a) => ({
        id: __cguUrlIds(a.getAttribute('href') || '').project,
        name: __cguText(a),
      }));
  };
  // Does the page name this container a collection of conversations?
  //
  // The page names a container by its label, its test id OR its id -- the
  // three names NAMING lists -- and a collection that is named by its id
  // is named as well (review, round twelve).
  //
  // A ROW is not a collection: a link, a button, a list item -- an
  // HTML one or one the page marks with a row-like role (listitem, row,
  // gridcell, treeitem, ...) -- whose id happens to hold the words of a
  // collection is a row of the list, not the list (review, rounds thirteen
  // and fourteen).
  const ROW =
    'a, button, li, ' +
    '[role="button"], [role="link"], [role="menuitem"], ' +
    '[role="menuitemcheckbox"], [role="menuitemradio"], [role="option"], ' +
    '[role="listitem"], [role="row"], [role="rowgroup"], [role="gridcell"], ' +
    '[role="cell"], [role="rowheader"], [role="columnheader"], ' +
    '[role="treeitem"], [role="tab"], [role="switch"], ' +
    '[role="radio"], [role="checkbox"]';
  const is_convo_collection = (n) => {
    if (n.matches(ROW)) return false;
    for (const attr of NAMING) {
      const value = (n.getAttribute(attr) || '').trim();
      if (value && CONVO_COLLECTION.test(value)) return true;
    }
    return false;
  };
  // The links that can be ITEMS of a list of conversations.
  //
  // A link in a MESSAGE is a mention of a conversation, not an item of
  // any list. The search for the project's list and the check that a
  // list holds nothing have to count THE SAME links: when one path
  // ignored a mention and the other counted it, the same container was
  // full for one and empty for the other, and the page could answer
  // two different things about one list (review, round sixteen).
  const content_list_links = () =>
    __cguContentLinks().filter((a) => !a.closest(MESSAGE));
  // The attributes that carry the IDENTITY of a project.
  //
  // Their value IS the project, and it is compared exactly: an id that
  // merely CONTAINS the project's id -- "archive-gizmo-1-wrapper" -- names
  // something else, and a collection inside it is not this project's
  // collection (review, round ten).
  const IDENTITY = [
    'data-project-id',
    'data-gizmo-id',
    'data-project-name',
  ];
  // The attributes a container can be NAMED by.
  //
  // The name of a container is what the page calls it: its label, its test
  // id, its id. The project it belongs to is told by those names -- and by
  // nothing else.
  const NAMING = [
    'aria-label',
    'data-testid',
    'id',
  ];
  // The words the page uses for a COLLECTION of conversations.
  //
  // A name of the project followed by these words is still the name of the
  // project: "chatgpt-use conversations" is the list of the conversations of
  // the project "chatgpt-use".
  const COLLECTION_WORD = /^(conversations?|list|history|collection|items|chats|index)$/i;
  // Does this name name the project we are asking about?
  //
  // The name of the project is what the page shows of it, and it is what a
  // container that belongs to the project carries. It is matched WHOLE: the
  // name is the name of the project, or the name of the project followed by
  // the words of a collection of it.
  //
  // A name that merely HOLDS the name of the project is not that: the
  // project "Work" is not the project "Work Archive", and a container of
  // "Work Archive" that says "Work Archive conversations" is not a
  // container of "Work" (review, round fourteen).
  const names_the_project = (value) => {
    const name = (cfg.name || '').trim();
    if (name.length < 3) return false;
    const v = (value || '').trim();
    if (!v) return false;
    const lower = v.toLowerCase();
    const wanted = name.toLowerCase();
    if (lower === wanted) return true;
    if (!lower.startsWith(wanted)) return false;
    const words = lower.slice(wanted.length).split(/[^\p{L}\p{N}]+/u).filter(Boolean);
    return words.length > 0 && words.every((w) => COLLECTION_WORD.test(w));
  };
  // Is this container one the page marks as the project's OWN content?
  //
  // An identity attribute on an ancestor is only a proof when the ancestor
  // is a container the page means by the project, and the page says that by
  // NAMING it: a wrapper that is named after the project and that carries
  // the project's identity is the project's own content, and a collection
  // inside it is the project's list.
  //
  // A container that merely carries the identity is not enough: the page
  // never said what that container IS. It may be an unrelated panel that
  // happens to hold the id -- and then a stale link in it, or its
  // emptiness, would decide whether a conversation is moved (review, round
  // eleven).
  const is_project_content = (area) => {
    const gizmo = (cfg.gizmo || '').trim();
    for (const attr of NAMING) {
      const value = (area.getAttribute(attr) || '').trim();
      if (!value) continue;
      if (gizmo && value === gizmo) return true;
      if (names_the_project(value)) return true;
    }
    return false;
  };
  // Does this container belong to the project we are asking about?
  //
  // The page has to SAY so, and it says it in one of two ways:
  //
  // - the container, or an ancestor the page marks as the project's own
  //   content, carries the IDENTITY of the project -- an exact match of
  //   the project's id or name;
  // - the container ITSELF is named after the project.
  //
  // An ancestor that merely mentions the project -- an id like
  // "archive-gizmo-1-wrapper", or a wrapper whose label happens to hold the
  // project's name -- is not a proof: the page never said that this is the
  // project's content (review, round ten). And an ancestor that carries
  // the project's identity but that the page names as something else is
  // not a proof either (review, round eleven).
  //
  // The global navigation is never the project's own list: it is on every
  // page and lists the conversations of every project.
  const belongs_to_project = (n) => {
    const gizmo = (cfg.gizmo || '').trim();
    const name = (cfg.name || '').trim();
    // Does this value name OUR project?
    const is_ours = (value) =>
      (gizmo && value === gizmo) || (name && value.toLowerCase() === name.toLowerCase());
    // The VETO first: the whole ancestry is read before anything is
    // accepted -- every ancestor of the container, the body and the
    // document element included. A container that says it is ours is not
    // enough while an ancestor of it says it belongs to ANOTHER project:
    // the page contradicts itself, and the contradiction is read to the
    // end (review, rounds sixteen and seventeen).
    for (let area = n; area; area = area.parentElement) {
      for (const attr of IDENTITY) {
        const value = (area.getAttribute(attr) || '').trim();
        if (!value) continue;
        if (is_ours(value)) continue;
        // The identity of ANOTHER project. A value can only be called
        // somebody else's when there is something to compare it with: an
        // id we do not know cannot be compared with anything, and a name
        // we were not given cannot either (review, round fifteen).
        const comparable = attr === 'data-project-name' ? !!name : !!gizmo;
        if (comparable) {
          return false;
        }
      }
    }
    // The PROOF: the identity of the project -- an exact match, on the
    // container or on an ancestor the page marks as the project's own
    // content.
    for (let area = n; area && area !== document.body; area = area.parentElement) {
      if (area.matches(PROJECT_AREA)) return false;
      let ours = false;
      for (const attr of IDENTITY) {
        const value = (area.getAttribute(attr) || '').trim();
        if (!value) continue;
        if (is_ours(value)) ours = true;
      }
      if (ours) {
        // An ancestor's identity counts only when the page marks that
        // ancestor as the project's own content.
        if (area === n || is_project_content(area)) return true;
      }
      // A name: only the container itself may be named after the project.
      if (area === n) {
        for (const attr of NAMING) {
          const value = area.getAttribute(attr) || '';
          if (!value) continue;
          if (names_the_project(value)) return true;
        }
      }
    }
    return false;
  };
  // The container that holds the project's own conversations, when the page
  // names one that belongs to this project.
  //
  // The page has to name the container as a collection of conversations AND
  // tie it to this project. A container the page merely MARKS as a list is
  // not enough: an unrelated list of the page -- one that holds a
  // conversation of this project, say -- is a list of something else, and
  // the conversation it does not hold proves nothing.
  //
  // A collection that is not the project's own does not end the search: a
  // generic list nested INSIDE the project's own list is not a list of the
  // project, and the list around it is (review, round eleven).
  const project_collection = (n) => {
    for (let area = n; area && area !== document.body; area = area.parentElement) {
      if (area.matches(PROJECT_AREA)) return null;
      if (is_convo_collection(area) && belongs_to_project(area)) return area;
    }
    return null;
  };
  // The one list of a project's own conversations, when the page shows one.
  //
  // The list is what the page says it is AND whose it is: a container the
  // page names as a collection of conversations and that belongs to this
  // project, holding this project's conversation links. A link that stands
  // alone -- a link in a message, a link somebody mentioned, a leftover of
  // an earlier render -- is not a list, and it says nothing about what the
  // project holds: the absence of the conversation in it is not evidence
  // either. An unrelated list of the page is not the project's list either:
  // it holds a conversation of this project, and that is not enough -- the
  // page never said that it is the list OF this project (review, round
  // nine).
  const project_convo_list = (gizmo) => {
    const links = content_list_links().filter((a) => {
      const ids = __cguUrlIds(a.getAttribute('href') || '');
      return ids.project === gizmo && !!ids.conversation;
    });
    // The list may have rendered and be empty: a list the page names as a
    // collection of conversations, that belongs to this project, and that
    // holds no link at all.
    if (!links.length) return empty_convo_list() ? [] : null;
    // The list of every link: the container the page names as a collection
    // of conversations and that belongs to this project.
    const areas = [];
    for (const a of links) {
      const area = project_collection(a);
      if (area && areas.indexOf(area) < 0) areas.push(area);
    }
    // A container that holds only SOME of the links is a part of the page,
    // not the list of them. And more than one list says nothing either:
    // the page does not show THE list of this project.
    const whole = areas.filter((area) => links.every((a) => area.contains(a)));
    if (whole.length !== 1) return null;
    return links.filter((a) => whole[0].contains(a));
  };
  // The list of a project's conversations, rendered and empty.
  //
  // A list the page NAMES as a collection of conversations, that belongs to
  // this project, and that holds no link at all, has rendered and holds
  // nothing: the project holds no conversations.
  //
  // A container that is merely a list -- an empty <ul> of the page, a
  // section of it -- is not evidence of anything: it may be a list of
  // something else, or a block of the page that has not filled yet, and
  // the project may have shown no list at all. A named list that belongs
  // to somebody else -- the global "Recent conversations" of the page --
  // is not the list of this project either, and a page with more than one
  // of the project's own lists does not say which one it is.
  const empty_convo_list = () => {
    const candidates = [];
    const seen = __cguAll('[aria-label], [data-testid], [id]');
    for (const n of seen) {
      if (candidates.indexOf(n) >= 0) continue;
      // The page has to say what the container is: a list it marks as one
      // says nothing about what it holds, and an empty list of the page is
      // not the list of the project's conversations.
      if (!is_convo_collection(n)) continue;
      if (!__cguOnScreen(n)) continue;
      if (__cguInPopup(n)) continue;
      // And it has to be the list of THIS project: a named list of the page
      // that belongs to somebody else says nothing about what this project
      // holds.
      if (!belongs_to_project(n)) continue;
      // The links of the CONTENT of the page are the links that count: a
      // hidden template, a link that is off the screen, or a link of the
      // navigation is not a conversation the page shows, and it is not an
      // item of the list either (review, round fifteen). A mention in a
      // message is not an item either, and it does not make the list hold
      // something: the two paths count the same links (review, rounds
      // sixteen and seventeen).
      if (content_list_links().some((a) => n.contains(a))) continue;
      candidates.push(n);
    }
    return candidates.length === 1;
  };
  // The collections of the project that the page shows.
  //
  // A collection is what the page says it is AND whose it is: the page
  // names it as a collection of conversations, it belongs to this
  // project, it is on the screen and it is not in a popup. A container
  // the page merely marks as a list is not one of them -- it says
  // nothing about what the project holds.
  const project_collections = () => {
    const out = [];
    for (const n of __cguAll('[aria-label], [data-testid], [id]')) {
      if (out.indexOf(n) >= 0) continue;
      if (!is_convo_collection(n)) continue;
      if (!__cguOnScreen(n)) continue;
      if (__cguInPopup(n)) continue;
      if (!belongs_to_project(n)) continue;
      out.push(n);
    }
    return out;
  };
  // The collections of the project that hold the conversation IN the
  // project -- the entries that agree about where it lives.
  //
  // Two collections that hold one another are one collection: a list
  // inside the list around it is not a second rendering of it.
  const project_holders = (links, gizmo, convo) => {
    const out = [];
    for (const area of project_collections()) {
      const holds = links.some(
        (a) => {
          if (!area.contains(a)) return false;
          const ids = __cguUrlIds(a.getAttribute('href') || '');
          return ids.project === gizmo && ids.conversation === convo;
        },
      );
      if (holds) out.push(area);
    }
    return out.filter((a) => !out.some((b) => b !== a && b.contains(a)));
  };
  // Does any collection of the project hold the conversation under
  // ANOTHER project?
  //
  // Such an entry contradicts the collection it sits in: the page says
  // the conversation lives elsewhere while the list says it lives here.
  // A page that contradicts itself says nothing -- and an unknown is not
  // a not_member.
  const contradicts = (links, convo) =>
    project_collections().some((area) =>
      links.some((a) => {
        if (!area.contains(a)) return false;
        return __cguUrlIds(a.getAttribute('href') || '').conversation === convo;
      }),
    );
  // Has the page's own list of projects rendered?
  //
  // A sidebar that has not rendered yet says nothing about the name
  // asked for; a rendered one does. The list shows either a project or
  // the control that creates one.
  const list_rendered = () => {
    const area = project_area();
    if (!area) return false;
    if (project_entries().length) return true;
    return create_controls().some((c) => area.contains(c));
  };
  // The control that creates a project: the list's own, or -- when the
  // list keeps it outside itself -- the only one on the page that is
  // not in a popup of somebody else's.
  const create_control = () => {
    const area = project_area();
    const controls = create_controls();
    const inside = area ? controls.filter((c) => area.contains(c)) : [];
    if (inside.length) return inside;
    return controls.filter((c) => !__cguInPopup(c));
  };

  if (cfg.step === 'lookup') {
    const hits = project_entries().filter((e) => e.name === cfg.name);
    if (hits.length === 1) {
      return JSON.stringify({ok: true, id: hits[0].id, count: 1, ready: true});
    }
    if (hits.length > 1) {
      return fail(
        'ambiguous',
        hits.length + ' projects are named ' + JSON.stringify(cfg.name),
        hits.length,
        true,
      );
    }
    // The list may still be rendering: the absence of the name is evidence
    // only when the list is there and does not hold it.
    return fail(
      'not_found',
      'no project is named ' + JSON.stringify(cfg.name),
      0,
      list_rendered(),
    );
  }

  if (cfg.step === 'open_new') {
    // The control is already with the browser: what the page shows now
    // is what the press did.
    if (__cguActed(cfg.op, 'p-create')) return JSON.stringify({ok: true});
    const controls = create_control();
    if (controls.length > 1) {
      return fail(
        'ambiguous',
        controls.length + ' new-project controls are on the page',
        controls.length,
      );
    }
    if (controls.length === 0) {
      // The page's own list of projects has not rendered yet: the absence
      // of the control says nothing, and asking again is safe.
      if (!list_rendered()) return wait('not_found', 'the page has no project list yet');
      return fail('not_found', 'the page has no new-project control');
    }
    // The control is there, but a control no user could press is not a
    // control to press. The page can answer that much itself.
    if (!__cguPressable(controls[0])) {
      return fail('not_actionable', 'the new-project control cannot be pressed');
    }
    // The dialog this control opens is ours: it is the one that appears
    // after this press. The control itself is the browser's to press.
    __cguArm(cfg.op, 'p-create', controls[0], null);
    return __cguAct(
      cfg.op,
      'p-create',
      controls[0],
      __cguEvidence('the project list', 'the only new-project control on the page'),
    );
  }

  if (cfg.step === 'name_field') {
    // The dialog the new-project control opened -- and only that one.
    const popups = __cguOwned(cfg.op, 'p-create');
    if (popups.length > 1) {
      return fail(
        'ambiguous',
        popups.length + ' dialogs could be the new-project dialog',
        popups.length,
      );
    }
    const popup = popups[0];
    if (!popup) return wait('not_found', 'the new-project dialog has not opened');
    const usable = (n) => __cguOnScreen(n) && !n.disabled && !n.readOnly;
    const named = (n) =>
      /name/i.test(n.getAttribute('placeholder') || '') || /name/i.test(__cguLabel(n));
    const fields = __cguAll('input, textarea', popup).filter(usable);
    const names = fields.filter(named);
    if (names.length > 1) {
      return fail(
        'ambiguous',
        names.length + ' fields are named the project name',
        names.length,
      );
    }
    let field = names.length ? names[0] : null;
    if (!field && fields.length > 1) {
      return fail(
        'ambiguous',
        fields.length + ' fields are in the new-project dialog',
        fields.length,
      );
    }
    if (!field && fields.length === 1) field = fields[0];
    if (!field) return wait('not_found', 'the new-project dialog has not opened a name field');
    const proto =
      field.tagName === 'TEXTAREA'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    // The native setter, so that the page's own change handler sees the
    // value the way a typed name would reach it.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(field, cfg.name);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    // The value the page holds is the value that was asked for. A page
    // that rewrites or clears it in its own handler has not taken the
    // name, and the create control must not be pressed.
    if (!field.isConnected) {
      return fail('not_found', 'the name field is gone after the value was set');
    }
    if (field.value !== cfg.name) {
      // The field is there and it is the dialog's own, but the page did
      // not take the name: it cannot be committed.
      return fail(
        'not_actionable',
        'the name field holds ' + JSON.stringify(field.value) + ', not the name',
      );
    }
    return JSON.stringify({ok: true, value: field.value});
  }

  if (cfg.step === 'confirm') {
    // The create control is already with the browser.
    if (__cguActed(cfg.op, 'p-confirm')) return JSON.stringify({ok: true});
    // The create control of the dialog that holds the name field.
    const popups = __cguOwned(cfg.op, 'p-create');
    if (popups.length > 1) {
      return fail(
        'ambiguous',
        popups.length + ' dialogs could be the new-project dialog',
        popups.length,
      );
    }
    const popup = popups[0];
    if (!popup) return wait('not_found', 'the new-project dialog has not opened');
    const buttons = __cguAll('button, [role="button"]', popup).filter(
      (n) =>
        __cguOnScreen(n) &&
        /^(create|create project|save|done|ok)$/i.test(__cguText(n) || __cguLabel(n)),
    );
    if (buttons.length === 0) {
      return wait('not_found', 'the new-project dialog has no create control');
    }
    if (buttons.length > 1) {
      return fail(
        'ambiguous',
        buttons.length + ' create-project controls are in the dialog',
        buttons.length,
      );
    }
    const btn = buttons[0];
    if (!__cguPressable(btn)) {
      return fail('not_actionable', 'the create-project control is disabled');
    }
    return __cguAct(
      cfg.op,
      'p-confirm',
      btn,
      __cguEvidence('the new-project dialog', 'the only create control in that dialog'),
    );
  }

  if (cfg.step === 'menu') {
    // The menu control is already with the browser.
    if (__cguActed(cfg.op, 'p-menu:' + cfg.convo)) return JSON.stringify({ok: true});
    // The menu of THIS conversation: the sidebar entry of that
    // conversation, and the control inside its own row. Another
    // conversation's menu is never the one that gets filed.
    const entries = __cguSidebarConvoLinks(cfg.convo);
    if (entries.length === 0) {
      return wait('not_found', 'the page has no entry for the conversation');
    }
    if (entries.length > 1) {
      return fail(
        'ambiguous',
        entries.length + ' sidebar entries are the conversation',
        entries.length,
      );
    }
    const found = __cguMenuButton(entries[0]);
    if (!found.button) {
      // The page does not say whose the control is, or says there is one
      // and cannot use it: the kind carries which of the two it is.
      return fail(found.kind, 'the conversation has no menu of its own', 0, false, found.why);
    }
    __cguMarkRow(cfg.op, cfg.convo, found.scope);
    // The menu this press opens is ours; a menu that was already open
    // belongs to somebody else. The button itself is the browser's to
    // press.
    __cguArm(cfg.op, 'p-menu', found.button, found.scope);
    return __cguAct(
      cfg.op,
      'p-menu:' + cfg.convo,
      found.button,
      __cguEvidence('the conversation ' + cfg.convo, found.why),
    );
  }

  if (cfg.step === 'move') {
    // The entry is already with the browser.
    if (__cguActed(cfg.op, 'p-move:' + cfg.convo)) return JSON.stringify({ok: true});
    // The move-to-project entry, in the menu this conversation opened.
    const popups = __cguOwned(cfg.op, 'p-menu');
    if (popups.length > 1) {
      return fail(
        'ambiguous',
        popups.length + ' menus could be the chat menu',
        popups.length,
      );
    }
    const menu = popups[0];
    if (!menu) return wait('not_found', 'the chat menu has not opened');
    const hits = __cguPopupHits(
      menu,
      '[role="menuitem"], button, [role="option"]',
      (n) => __cguOnScreen(n) && /move to project|add to project|move to/i.test(__cguText(n)),
    );
    if (hits.length === 0) return wait('not_found', 'the chat menu has not opened');
    if (hits.length > 1) {
      return fail(
        'ambiguous',
        hits.length + ' entries offer to move the chat',
        hits.length,
      );
    }
    if (!__cguPressable(hits[0])) {
      return fail('not_actionable', 'the move-to-project entry cannot be pressed');
    }
    // The picker this press opens is ours.
    __cguArm(cfg.op, 'p-move', hits[0], menu);
    return __cguAct(
      cfg.op,
      'p-move:' + cfg.convo,
      hits[0],
      __cguEvidence('the chat menu', 'the only entry that offers to move the chat'),
    );
  }

  if (cfg.step === 'pick') {
    // The project is already with the browser.
    if (__cguActed(cfg.op, 'p-pick:' + cfg.convo)) return JSON.stringify({ok: true});
    // The project in the picker the move opened, matched by exact name.
    const popups = __cguOwned(cfg.op, 'p-move');
    if (popups.length > 1) {
      return fail(
        'ambiguous',
        popups.length + ' pickers could be the project picker',
        popups.length,
      );
    }
    const picker = popups[0];
    if (!picker) return wait('not_found', 'the project picker has not opened');
    const hits = __cguPopupHits(
      picker,
      CLICKABLE,
      (n) => __cguOnScreen(n) && __cguText(n) === cfg.name,
    );
    if (hits.length > 1) {
      return fail(
        'ambiguous',
        hits.length + ' entries in the picker are named ' + JSON.stringify(cfg.name),
        hits.length,
      );
    }
    if (hits.length === 1) {
      if (!__cguPressable(hits[0])) {
        return fail('not_actionable', 'the project in the picker cannot be pressed');
      }
      return __cguAct(
        cfg.op,
        'p-pick:' + cfg.convo,
        hits[0],
        __cguEvidence('the project picker', 'the only entry named ' + JSON.stringify(cfg.name)),
      );
    }
    // A picker that has rendered and holds no project with that name is
    // evidence: another project is not this one. A picker that is still
    // empty says nothing, and asking again is safe.
    const shown = __cguPopupHits(picker, CLICKABLE, (n) => __cguOnScreen(n)).length;
    if (shown === 0) return wait('not_found', 'the project picker has not opened');
    return fail(
      'not_found',
      'the picker holds no project named ' + JSON.stringify(cfg.name),
      0,
    );
  }

  if (cfg.step === 'member') {
    // Membership is the conversation IN the project, and three things can
    // prove it:
    //
    //   1. the page itself is the conversation in the project -- the URL
    //      carries both ids;
    //   2. the page is the conversation, and its own breadcrumb shows
    //      the project it is in -- a link to that project in the
    //      breadcrumb, not in a message and not in the sidebar;
    //   3. the page is the project, and the project's own list does NOT
    //      hold the conversation -- a list that has rendered says what
    //      the project holds.
    //
    // What the list HOLDS is not a proof of its own. An entry that sits
    // in a rendered collection may be a leftover of an earlier render,
    // and a leftover looks exactly like a current entry: the page has no
    // second statement about the conversation to tell the two apart. So
    // a collection that holds the conversation is an UNKNOWN -- the page
    // cannot say whether the entry is current -- and an unknown never
    // moves a conversation (review, round nineteen). A membership is
    // claimed by the page that IS the conversation, or by the breadcrumb
    // of its own page: those are the statements about a conversation
    // that do not come out of a collection.
    //
    // A link the app left behind proves nothing: the page is not the
    // project, so a link to the conversation in it is stale.
    //
    // The answer has three values, not two. "Not in the project" and "the
    // page has not shown it yet" are not the same answer, and a caller
    // that cannot tell them apart moves a conversation on the strength of
    // a page that said nothing. So the state is one of 'member',
    // 'not_member' and 'unknown' -- and only 'not_member' says that the
    // conversation is somewhere else.
    const answer = (state) =>
      JSON.stringify({ok: true, member: state === 'member', state: state});
    if (!cfg.gizmo || !cfg.convo) return answer('unknown');
    const here = __cguUrlIds(location.href || '');
    if (here.project === cfg.gizmo && here.conversation === cfg.convo) {
      return answer('member');
    }
    if (here.conversation === cfg.convo) {
      // The breadcrumb of the conversation's own page: the one place that
      // says which project the conversation is in.
      const crumbs = __cguAll(BREADCRUMB).filter((n) => {
        if (!__cguOnScreen(n)) return false;
        if (__cguInPopup(n)) return false;
        // A breadcrumb that sits inside the project's own list is the
        // list, not the place the conversation lives.
        const area = n.closest(PROJECT_AREA);
        return !area || area === n;
      });
      const project_link = (crumb) =>
        __cguAll('a[href]', crumb).some((a) => {
          if (!__cguOnScreen(a)) return false;
          if (__cguInPopup(a)) return false;
          const ids = __cguUrlIds(a.getAttribute('href') || '');
          return !!ids.project && !ids.conversation;
        });
      if (crumbs.some(project_link)) {
        const ours = crumbs.some((crumb) =>
          __cguAll('a[href]', crumb).some((a) => {
            if (!__cguOnScreen(a)) return false;
            if (__cguInPopup(a)) return false;
            const ids = __cguUrlIds(a.getAttribute('href') || '');
            return ids.project === cfg.gizmo && !ids.conversation;
          }),
        );
        if (ours) return answer('member');
        // The breadcrumb names another project: the page itself says
        // where the conversation lives, and it is not ours.
        return answer('not_member');
      }
      if (here.project) {
        // The app opened the conversation under another project.
        return answer('not_member');
      }
      // Nothing on the page says where the conversation lives. The
      // sidebar is not a witness: a link the app left behind there is
      // stale after a move, and its absence proves nothing either. A
      // page that says nothing says UNKNOWN -- and an unknown is not a
      // not_member, so nothing is moved on the strength of it.
      return answer('unknown');
    }
    if (here.project === cfg.gizmo && !here.conversation) {
      // The page is the LISTING of the project: its own list holds the
      // conversation, or it does not -- but only when the page shows a
      // list at all. The list is the page's own content: the sidebar is
      // on every page and lists the conversations of every project, so a
      // link in it says nothing about what THIS project shows. And the
      // list is what the page says it is: a block of the page that
      // happens to hold links is not a list, and a link that stands
      // alone -- in a message, in an unrelated block, left over from an
      // earlier render -- is not one either: they say nothing about what
      // the project holds, and the absence of the conversation in them is
      // not evidence.
      const collections = project_collections();
      if (!collections.length) return answer('unknown');
      const links = content_list_links();
      const holders = project_holders(links, cfg.gizmo, cfg.convo);
      if (holders.length > 1) {
        // Two independent renderings of the conversations of the project
        // hold the conversation: they agree about it, and a leftover of
        // an earlier render sits in ONE rendering, not in two.
        return answer('member');
      }
      if (holders.length === 1) {
        // ONE rendering holds the conversation. The entry may be a
        // leftover of an earlier render, and nothing on this page tells
        // a leftover from a current entry: the page says UNKNOWN, and an
        // unknown never moves a conversation (review, round nineteen).
        return answer('unknown');
      }
      // A collection that holds the conversation under ANOTHER project
      // contradicts itself: the page says nothing about where the
      // conversation lives, and nothing is not a not_member.
      if (contradicts(links, cfg.convo)) return answer('unknown');
      // The project's own list has rendered -- it holds the other
      // conversations, or it holds nothing at all -- and it does not hold
      // this conversation: it is somewhere else.
      return answer('not_member');
    }
    // The page is about neither of them -- or it is a CONVERSATION of the
    // project, which is not the listing of it. A conversation page under
    // the project may hold a collection of its own, and that collection
    // says nothing about what the project holds: the page cannot say, and
    // an unknown is not a not_member (review, round seventeen).
    return answer('unknown');
  }

  if (cfg.step === 'cleanup') {
    // The operation is over: the state it left on the page goes with it.
    // Only its own state goes -- the markers of another operation are not
    // ours to remove.
    __cguCleanup(cfg.op);
    return JSON.stringify({ok: true});
  }

  return fail('unknown_step', 'unknown project step: ' + cfg.step);
})()
