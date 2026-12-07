// Runs the page probes of an implementation against DOM fixtures of each
// ChatGPT renderer we know of. Offline: jsdom, no browser, no chatgpt.com.
// Run through scripts/check-dom.sh, which points this at a probe set.
//
// The same fixture file serves two probe sets: the checked-in baseline
// (scripts/probe-js, the probes the retired Rust reference produced) and the
// Python port (src/chatgpt_use, dumped to build/probe-js-py). A probe the set
// does not have (the port has no model-picker or upload probes yet) makes its
// case skip rather than fail — the case is about a feature, not about the
// probe set.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { JSDOM } from "jsdom";

const dir = process.argv[2];

// Which implementation's probes these are. The two differ on purpose in one
// place: the reference clears existing attachment tiles, the port refuses a
// non-empty composer instead of deleting somebody's files. A fixture that
// touches that difference asserts per set rather than pretending they agree.
const PORT = /py|chatgpt_use/.test(dir);

class MissingProbe extends Error {}
const probe = (name) => {
  const file = path.join(dir, `${name}.js`);
  if (!fs.existsSync(file)) throw new MissingProbe(name);
  return fs.readFileSync(file, "utf8");
};

// `root` puts attributes on the roots of the document itself -- the body
// and the html element -- so a fixture can put an identity where a real
// page would put one. The ancestry of a container reaches them, and the
// ancestry is what the ownership rule reads.
function page(html, url, root) {
  const dom = new JSDOM(`<body>${html}</body>`, {
    runScripts: "outside-only",
    url: url || "https://chatgpt.com/c/11111111-2222-3333-4444-555555555555",
  });
  if (root) {
    for (const [name, attrs] of Object.entries(root)) {
      const target = name === "html" ? dom.window.document.documentElement : dom.window.document.body;
      for (const [key, value] of Object.entries(attrs || {})) target.setAttribute(key, value);
    }
  }
  // jsdom has no layout, so no innerText; textContent is close enough here.
  dom.window.eval(
    "Object.defineProperty(HTMLElement.prototype,'innerText',{get(){return this.textContent}})",
  );
  // jsdom has no execCommand: record what the probe asked for, against which node.
  dom.window.eval(`document.execCommand = (cmd, ui, value) => {
    (window.__exec = window.__exec || []).push([cmd, value === undefined ? null : value]); return true; };`);
  // The probes hand a control to the browser instead of pressing it
  // themselves: `element.click()` dispatches an event without the
  // browser's hit testing, so it can act on a control no user could
  // press. The fixture plays the browser: it presses the control the
  // probe chose, and asks the probe again for what the page shows after
  // that press.
  const run = (name) => {
    const source = probe(name);
    let answer = JSON.parse(dom.window.eval(source));
    for (let i = 0; i < 4 && answer && answer.act; i += 1) {
      // The browser presses what the page proved: a target whose
      // identity was not proved is not pressed at all.
      const proof = answer.evidence;
      if (proof && (proof.found !== true || proof.unique !== true)) {
        answer = {ok: false, error: "the control was not proved, so the browser did not press it"};
        break;
      }
      const el = dom.window.document.querySelector(answer.act.selector);
      if (!el) {
        answer = {ok: false, error: "the control is gone before the browser pressed it"};
        break;
      }
      el.click();
      answer = JSON.parse(dom.window.eval(source));
    }
    return answer;
  };
  run.doc = dom.window.document;
  run.window = dom.window;
  return run;
}

// The user turns of a page. The port's probe also reports the text of the
// last turns: the submit evidence is bound to the message that was sent, and
// a new turn alone says only that SOMETHING was submitted. The baseline
// probe does not report it, so the text is asserted for the port only -- the
// same per-set rule the attachment difference uses.
const userTurns = (run) => {
  const {texts, ...turns} = run("user_turns");
  return {turns, texts};
};

const assertUserTurns = (run, turns, texts) => {
  const got = userTurns(run);
  assert.deepEqual(got.turns, turns);
  if (PORT) assert.deepEqual(got.texts, texts);
};

// The conversations of a project, rendered TWICE.
//
// Two collections that are not one inside the other may be two paintings
// of ONE state: the page may keep one cache and render it twice, and the
// DOM cannot tell that apart from two independent snapshots. So the
// number of containers is never a proof -- two renderings that agree
// about a conversation prove nothing that one rendering does not (review,
// round twenty).
const twice = (items, label = "chatgpt-use conversations", id = "gizmo-1") => {
  const identity = id ? ` data-project-id="${id}"` : "";
  return `
  <div${identity} aria-label="${label}">${items}</div>
  <div${identity} aria-label="${label}">${items}</div>`;
};

// A case that is about a probe only the port has.
const portOnly = () => {
  if (!PORT) throw new MissingProbe("user turn texts");
};

const cases = [];
const test = (name, fn) => cases.push([name, fn]);

test("author-role renderer", () => {
  const run = page(`
    <article data-turn-id="t1" data-turn-id-container="t1"><div data-message-author-role="user">q1</div></article>
    <article data-turn-id="t2" data-turn-id-container="t2"><div data-message-author-role="assistant">a1</div></article>
    <article data-turn-id="t3" data-turn-id-container="t3"><div data-message-author-role="user">q2</div></article>
    <article data-turn-id="t4" data-turn-id-container="t4"><div data-message-author-role="assistant">a2</div></article>`);
  assertUserTurns(run, { count: 2, ids: ["t1", "t3"], known: ["t1", "t2", "t3", "t4"] }, ["q1", "q2"]);
  assert.equal(run("assistant_count"), 2);
  assert.equal(run("last_assistant"), "a2");
  const st = run("state");
  assert.equal(st.user_count, 2);
  assert.equal(st.atext, "a2");
  assert.equal(st.convo, "11111111-2222-3333-4444-555555555555");
});

test("one reply split over sections sharing a turn id is read whole", () => {
  const run = page(`
    <section data-turn-id="u1"><div data-message-author-role="user">q</div></section>
    <section data-turn-id="r1"><div data-message-author-role="assistant">part one</div></section>
    <section data-turn-id="r1"><div data-message-author-role="assistant">part two</div></section>`);
  assert.equal(run("last_assistant"), "part one\n\npart two");
});

test("a reused turn id does not pull in the previous question's reply", () => {
  const run = page(`
    <section data-turn-id="u1"><div data-message-author-role="user">q1</div></section>
    <section data-turn-id="r"><div data-message-author-role="assistant">old</div></section>
    <section data-turn-id="u2"><div data-message-author-role="user">q2</div></section>
    <section data-turn-id="r"><div data-message-author-role="assistant">new</div></section>`);
  assert.equal(run("last_assistant"), "new");
});

test("just submitted: a new user turn and no reply yet reads no reply text", () => {
  const run = page(`
    <section data-turn-id="u1"><div data-message-author-role="user">q1</div></section>
    <section data-turn-id="r1"><div data-message-author-role="assistant">old</div></section>
    <section data-turn-id="u2"><div data-message-author-role="user">q2</div></section>`);
  assert.equal(run("user_turns").count, 2);
  assert.equal(run("assistant_count"), 1);
  assert.equal(run("last_assistant"), "");
});

test("grouped renderer: one turn-key per exchange, no author roles", () => {
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>hello</div><div data-conversation-role="assistant">one</div></div>
    <div data-turn-key="k2"><div data-user-message-bubble>q2</div>
      <div data-conversation-role="assistant">part A</div><div data-conversation-role="assistant">part B</div></div>`);
  assertUserTurns(run, { count: 2, ids: ["group:k1", "group:k2"], known: ["group:k1", "group:k2"] }, ["hello", "q2"]);
  assert.equal(run("assistant_count"), 2);
  assert.equal(run("last_assistant"), "part A\n\npart B");
});

test("grouped renderer: a turn with only the question has no reply", () => {
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>hello</div><div data-conversation-role="assistant">one</div></div>
    <div data-turn-key="k2"><div data-user-message-bubble>q2</div></div>`);
  assert.equal(run("user_turns").count, 2);
  assert.equal(run("assistant_count"), 1);
  assert.equal(run("state").atext, "", "the previous reply is not this question's");
});

test("search-unit renderer inside a turn-key, role only in the unit key", () => {
  const run = page(`
    <div data-turn-key="k1">
      <div data-content-search-unit-key="m1:user"><div data-user-message-bubble><div class="whitespace-pre-wrap">q</div></div></div>
      <div data-content-search-unit-key="m2:assistant"><div class="markdown">the answer</div></div>
    </div>`);
  assert.deepEqual(run("user_turns").ids, ["group:k1"]);
  assert.equal(run("assistant_count"), 1);
  assert.equal(run("last_assistant"), "the answer");
});

test("search-unit rows outside any turn-key", () => {
  const run = page(`
    <div data-chatgpt-search-unit-key="a:user">q1</div>
    <div data-chatgpt-search-unit-key="b:assistant">r1</div>
    <div data-chatgpt-search-unit-key="c:user">q2</div>`);
  assertUserTurns(run, { count: 2, ids: ["unit:a:user", "unit:c:user"], known: [] }, ["q1", "q2"]);
  assert.equal(run("assistant_count"), 1);
});

test("nested role markers count and read once", () => {
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble><div data-message-author-role="user">q</div></div>
      <div data-conversation-role="assistant" data-content-search-unit-key="x:assistant">
        <div data-message-author-role="assistant">only once</div></div></div>`);
  assert.equal(run("user_turns").count, 1);
  assert.equal(run("assistant_count"), 1);
  assert.equal(run("last_assistant"), "only once");
});

test("a grouped turn never reads the user's own words as the reply", () => {
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>secret question</div>
      <div data-chatgpt-agent-turn-start></div></div>`);
  assert.equal(run("assistant_count"), 1);
  assert.equal(run("last_assistant"), "");
});

test("the reply is cut at the last user turn even with no turn ids", () => {
  const grouped = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>q1</div><div data-conversation-role="assistant">old</div></div>
    <div data-turn-key="k2"><div data-user-message-bubble>q2</div></div>`);
  assert.equal(grouped("last_assistant"), "", "no new reply yet: neither the old reply nor q2");
  assert.equal(grouped("assistant_count"), 1);
  const legacy = page(`
    <div data-message-author-role="user">q1</div><div data-message-author-role="assistant">old</div>
    <div data-message-author-role="user">q2</div>`);
  assert.equal(legacy("last_assistant"), "");
  assert.equal(legacy("state").atext, "");
});

test("raw search units with no turn ids: a stale reply is cut, a new one read whole", () => {
  const stale = page(`
    <div data-chatgpt-search-unit-key="a:user">q1</div>
    <div data-chatgpt-search-unit-key="b:assistant">stale answer</div>
    <div data-content-search-unit-key="c:user">q2</div>`);
  assert.equal(stale("last_assistant"), "");
  assert.equal(stale("state").atext, "");
  const fresh = page(`
    <div data-chatgpt-search-unit-key="a:user">q1</div>
    <div data-chatgpt-search-unit-key="b:assistant">stale answer</div>
    <div data-content-search-unit-key="c:user">q2</div>
    <div data-content-search-unit-key="d:assistant">new part 1</div>
    <div data-content-search-unit-key="e:assistant">new part 2</div>`);
  assert.equal(fresh("last_assistant"), "new part 1\n\nnew part 2");
});

test("repeated wrappers around one reply keep all of its text", () => {
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>q</div>
      <div data-conversation-role="assistant"><div data-content-search-unit-key="m:assistant">
        <div class="markdown"><p>first para</p></div><div class="markdown"><p>second para</p></div>
      </div></div>
      <div data-conversation-role="assistant"><div class="markdown">tail</div></div></div>`);
  assert.equal(run("assistant_count"), 1);
  const text = run("last_assistant");
  for (const part of ["first para", "second para", "tail"]) assert.ok(text.includes(part), text);
  assert.equal(text.split("first para").length, 2, "read once: " + text);
});

test("virtualized turns stay known by their container", () => {
  const run = page(`
    <div data-turn-id-container="old1"></div>
    <article data-turn-id="t2" data-turn-id-container="t2"><div data-message-author-role="user">q</div></article>`);
  assertUserTurns(run, { count: 1, ids: ["t2"], known: ["old1", "t2"] }, ["q"]);
});

test("the text of a user turn is the message, not the answer next to it", () => {
  portOnly();
  // A grouped turn holds the question AND the answer. The answer must not
  // be mistaken for the message that was sent: the answer may well repeat
  // the question, and then every turn would look like our prompt.
  const run = page(`
    <div data-turn-key="k1"><div data-user-message-bubble>what is 2 + 2?</div>
      <div data-conversation-role="assistant">what is 2 + 2? it is 4</div></div>`);
  assert.deepEqual(userTurns(run).texts, ["what is 2 + 2?"]);
});

test("the buttons of a user turn are not the message", () => {
  portOnly();
  const run = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">the message
      <button type="button">Copy</button><button type="button">Edit</button>
    </div></article>`);
  assert.deepEqual(userTurns(run).texts, ["the message"]);
});

test("the answer of a turn without a bubble is not the message", () => {
  portOnly();
  // A turn that carries the user role in a search unit, and the answer next
  // to it: the answer must not be read as the message that was sent, or
  // every turn whose answer repeats the question would be a receipt.
  const run = page(`
    <div data-turn-key="k1">
      <div data-content-search-unit-key="m1:user">what is 2 + 2?</div>
      <div data-conversation-role="assistant">what is 2 + 2? it is 4</div>
    </div>`);
  assert.deepEqual(userTurns(run).texts, ["what is 2 + 2?"]);
});

test("the text of every turn the page names is what the page shows", () => {
  portOnly();
  const run = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">first</div></article>
    <article data-turn-id="t2"><div data-message-author-role="user">second</div></article>
    <article data-turn-id="t3"><div data-message-author-role="user">third</div></article>
    <article data-turn-id="t4"><div data-message-author-role="user">fourth</div></article>`);
  // EVERY turn is reported, in the order of the identities: a window of
  // the last few would lose the prompt when other turns arrive after it,
  // and the receipt would be missed -- and a missed receipt authorizes a
  // second send of the same prompt.
  assert.deepEqual(userTurns(run).texts, ["first", "second", "third", "fourth"]);
});

test("a message of several paragraphs keeps the break between them", () => {
  portOnly();
  // The page renders a message of several paragraphs as several blocks,
  // and the text of those blocks has to keep the break: textContent runs
  // them together ("one" + "two" -> "onetwo"), and then a message that
  // was sent with a paragraph break is not the message the page shows --
  // the receipt of the prompt is missed, and a missed receipt is what
  // authorizes sending the same prompt a second time.
  const run = page(`
    <article data-turn-id="t1"><div data-message-author-role="user"><p>one</p><p>two</p></div></article>`);
  assert.deepEqual(userTurns(run).texts, ["one\n\ntwo"]);
  const blocks = page(`
    <article data-turn-id="t1"><div data-message-author-role="user"><div>one</div><div>two</div></div></article>`);
  assert.deepEqual(userTurns(blocks).texts, ["one\n\ntwo"]);
  const br = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">one<br><br>two</div></article>`);
  assert.deepEqual(userTurns(br).texts, ["one\n\ntwo"]);
});

test("two words are two words, not one", () => {
  portOnly();
  // The break between blocks is kept, and a space inside a block is kept:
  // "a b" is not "ab", and folding the difference away would let a turn
  // that merely holds the same letters stand in for our prompt.
  const run = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">ab</div></article>`);
  assert.deepEqual(userTurns(run).texts, ["ab"]);
  const words = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">a b</div></article>`);
  assert.deepEqual(userTurns(words).texts, ["a b"]);
});

test("a turn the page does not name has no text to report", () => {
  portOnly();
  // A turn with no identity of its own: there is nothing to pair its text
  // with, so it is left out -- the texts and the identities stay in step,
  // and the page says it cannot name that turn.
  const run = page(`
    <article data-turn-id="t1"><div data-message-author-role="user">named</div></article>
    <div data-message-author-role="user">unnamed</div>`);
  const got = userTurns(run);
  assert.equal(got.turns.count, 2, "both turns are on the page");
  assert.deepEqual(got.turns.ids, ["t1"], "only the named one has an identity");
  assert.deepEqual(got.texts, ["named"], "and only the named one has a text");
});

test("streaming vs done: each stop-button form is seen and clickable", () => {
  for (const button of [
    '<button type="button" data-testid="stop-button">x</button>',
    '<button type="button" data-testid="composer-stop-button">x</button>',
    '<button type="button" aria-label="Stop streaming">x</button>',
  ]) {
    const run = page(`<div data-turn-key="k"><div data-user-message-bubble>q</div></div><form>${button}</form>`);
    assert.equal(run("state").stop, true, button);
    assert.equal(run("click_stop").clicked, true, button);
  }
  for (const sendBtn of [
    '<button data-testid="send-button">s</button>',
    '<button data-testid="fruitjuice-send-button">s</button>',
    '<button aria-label="Send prompt">s</button>',
    '<button aria-label="发送">s</button>',
  ]) {
    const done = page(`<div data-turn-key="k"><div data-user-message-bubble>q</div>
      <div data-conversation-role="assistant">done</div></div><form>${sendBtn}</form>`);
    assert.equal(done("state").stop, false, sendBtn);
    assert.equal(done("click_stop").clicked, false, sendBtn);
  }
});

test("a running tool chip is active; the reply's own prose is not", () => {
  const chip = page(`<div data-turn-key="k"><div data-user-message-bubble>q</div><button>Running tests</button></div>`);
  assert.equal(chip("state").tool_active, true);
  const prose = page(`<div data-turn-key="k"><div data-user-message-bubble>q</div>
    <div data-conversation-role="assistant"><button>Running cargo test</button></div></div>`);
  assert.equal(prose("state").tool_active, false);
});

test("rate-limit dialog in each language is detected and dismissed", () => {
  for (const [text, ok] of [
    ["Too many requests. You're making requests too quickly.", "Got it"],
    ["请求过多 太多请求", "知道了"],
    ["リクエストが多すぎます", "閉じる"],
    ["요청이 너무 많습니다", "알겠습니다"],
  ]) {
    const run = page(`<div role="dialog">${text}<button>${ok}</button></div><div id="prompt-textarea"></div>`);
    assert.deepEqual(run("composer"), { composer: true, limited: true }, text);
    assert.equal(run("state").limited, true, text);
    assert.equal(run("dismiss_dialog").ok, true, text);
  }
  const quiet = page(`<div role="dialog">Okay, here is the answer<button>Look</button></div>`);
  assert.equal(quiet("state").limited, false);
  assert.equal(quiet("dismiss_dialog").ok, false);
});

const stamped = (run) => [...run.doc.querySelectorAll("[data-cgu-composer]")];

test("composer: the ProseMirror box with #prompt-textarea", () => {
  const run = page(`<form><div id="prompt-textarea" contenteditable="true">draft</div></form>`);
  assert.equal(run("composer").composer, true);
  assert.deepEqual(stamped(run).map(n => n.id), ["prompt-textarea"]);
});

test("composer: the Lexical editor with no #prompt-textarea at all", () => {
  const run = page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox">a b</div></form>`);
  assert.equal(run("composer").composer, true);
  assert.equal(stamped(run).length, 1);
  assert.equal(run("composer_fingerprint").n, 2, "reads the Lexical editor's text");
  const ins = run("insert_hello");
  assert.equal(ins.ok, true, JSON.stringify(ins));
  assert.deepEqual(JSON.parse(JSON.stringify(run.window.__exec.at(-1))), ["insertText", "hello"]);
  assert.equal(run("clear_composer").ok, true);
});

test("composer: a hidden kept page's stale editor is never chosen", () => {
  const run = page(`
    <div data-app-shell-page-surface style="display:none"><form><div id="prompt-textarea" contenteditable="true">old</div></form></div>
    <div data-app-shell-page-surface><form data-chatgpt-composer>
      <div contenteditable="true" data-lexical-editor="true" role="textbox" id="live">new</div></form></div>`);
  assert.equal(run("composer").composer, true);
  assert.deepEqual(stamped(run).map(n => n.id), ["live"]);
  assert.equal(run("composer_fingerprint").n, 3, "the visible one's text, not the stale one's");
});

test("composer: a wrapper and its inner editor resolve to the inner one", () => {
  const run = page(`<form><div id="prompt-textarea"><div contenteditable="true" data-lexical-editor="true" id="inner"></div></div></form>`);
  assert.equal(run("composer").composer, true);
  assert.deepEqual(stamped(run).map(n => n.id), ["inner"]);
});

test("composer: two visible editors are ambiguous and read as none", () => {
  const run = page(`
    <form><div id="prompt-textarea" contenteditable="true"></div></form>
    <form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox"></div></form>`);
  assert.equal(run("composer").composer, false);
  assert.equal(stamped(run).length, 0);
  assert.equal(run("insert_hello").error, "composer not found");
  assert.equal(run.window.__exec, undefined, "nothing typed anywhere");
});

test("composer: an edit box inside a conversation turn is not the composer", () => {
  const run = page(`
    <div data-turn-key="k"><div data-user-message-bubble><form data-chatgpt-composer>
      <div contenteditable="true" role="textbox" data-lexical-editor="true">editing q</div></form></div></div>
    <form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox" id="main"></div></form>`);
  assert.deepEqual(stamped(run).length ? [stamped(run)[0].id] : [], []);
  assert.equal(run("composer").composer, true);
  assert.deepEqual(stamped(run).map(n => n.id), ["main"]);
});

test("composer: the stamp follows the composer and never lingers", () => {
  const run = page(`<form><div id="prompt-textarea" contenteditable="true"></div></form>`);
  run("composer");
  run.doc.querySelector("#prompt-textarea").closest("form").style.display = "none";
  run.doc.querySelector("form").setAttribute("hidden", "");
  assert.equal(run("composer").composer, false);
  assert.equal(stamped(run).length, 0, "the hidden node lost its stamp");
});

test("composer: no editor at all (a page still loading)", () => {
  const run = page(`<main>loading</main>`);
  assert.deepEqual(run("composer"), { composer: false, limited: false });
});

/// jsdom has no layout: give every element a 10x10 box at the top-left,
/// except anything inside [hidden], which gets an empty one.
function withLayout(run) {
  run.window.eval(`HTMLElement.prototype.getBoundingClientRect = function () {
    const hidden = !!this.closest('[hidden]');
    return {top: 0, left: 0, width: hidden ? 0 : 10, height: hidden ? 0 : 10};
  };`);
  return run;
}

/// jsdom has no hit testing either, and the Retry probe asks the browser what
/// a click at the control's centre would reach. This is that answer: the
/// topmost element whose box holds the point, minus anything a clipping
/// ancestor hides — which is what a browser does. A fixture that puts
/// something on top of the control says so with its own boxes.
function withHitTest(run) {
  run.window.eval(`document.elementFromPoint = (x, y) => {
    let top = null;
    for (const el of document.querySelectorAll('*')) {
      const b = el.getBoundingClientRect();
      if (!(b.width > 0 && b.height > 0)) continue;
      if (x < b.left || x > b.left + b.width) continue;
      if (y < b.top || y > b.top + b.height) continue;
      let clipped = false;
      for (let p = el.parentElement; p; p = p.parentElement) {
        const s = getComputedStyle(p);
        const clips = s.overflowX === 'hidden' || s.overflowX === 'clip' ||
          s.overflowY === 'hidden' || s.overflowY === 'clip' ||
          /(^|\\s)(hidden|clip)(\\s|$)/.test(s.overflow || '');
        if (!clips) continue;
        const pb = p.getBoundingClientRect();
        if (x < pb.left || x > pb.left + pb.width ||
            y < pb.top || y > pb.top + pb.height) { clipped = true; break; }
      }
      if (clipped) continue;
      top = el;
    }
    return top;
  };`);
  return run;
}

/// A page with the layout and the hit test the Retry probe needs.
function limitPage(html) {
  return withHitTest(withLayout(page(html)));
}

test("picker: found by its test id, before any structural guess", () => {
  const run = withLayout(page(`<form data-chatgpt-composer>
    <button data-testid="composer-plus-btn" aria-haspopup="menu">+</button>
    <button aria-haspopup="menu">Tools</button>
    <button data-testid="model-switcher-dropdown-button" aria-haspopup="menu">5.6 Sol</button></form>`));
  const p = run("find_picker");
  assert.equal(p.ok, true, JSON.stringify(p));
  assert.equal(p.via, "testid");
  assert.equal(p.label, "5.6 Sol");
});

test("picker: the old composer-row rule still works as a fallback", () => {
  const run = withLayout(page(`<form>
    <button data-testid="composer-plus-btn" aria-haspopup="menu">+</button>
    <button aria-haspopup="menu">Instant</button></form>`));
  const p = run("find_picker");
  assert.equal(p.ok, true, JSON.stringify(p));
  assert.equal(p.via, "row");
});

test("picker: two visible candidates of a kind are not guessed between", () => {
  const run = withLayout(page(`
    <button data-testid="model-switcher-dropdown-button" aria-haspopup="menu">a</button>
    <button data-testid="model-switcher-dropdown-button" aria-haspopup="menu">b</button>`));
  assert.equal(run("find_picker").ok, false);
});

// The Nov 2026 composer as captured in issue #18 (English Plus account,
// generated classes and ids removed): no composer-plus-btn, no picker test id.
const PICKER_2026_11 = `<button type="button" aria-label="Select ChatGPT model" aria-haspopup="menu"
  aria-expanded="false" data-composer-navigation-target="reasoning"
  data-selected-reasoning-effort="none">Instant</button>`;

test("picker: the Nov 2026 composer, found by its reasoning attributes with no plus button", () => {
  const run = withLayout(page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
    <button type="button" aria-label="Add files and more" aria-haspopup="menu">+</button>
    ${PICKER_2026_11}</form>`));
  const p = run("find_picker");
  assert.equal(p.ok, true, JSON.stringify(p));
  assert.equal(p.via, "reasoning");
  assert.equal(p.label, "Instant");
});

test("picker: the Nov 2026 button is not matched on its translated label", () => {
  const run = withLayout(page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
    ${PICKER_2026_11.replace("Select ChatGPT model", "选择 ChatGPT 模型").replace(">Instant<", ">即时<")}</form>`));
  const p = run("find_picker");
  assert.equal(p.via, "reasoning", JSON.stringify(p));
  assert.equal(p.label, "即时");
});

test("picker: a hidden earlier composer's picker is not chosen, nor counted as a second", () => {
  const run = withLayout(page(`
    <div hidden><form data-chatgpt-composer>
      <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
      ${PICKER_2026_11.replace(">Instant<", ">stale<")}</form></div>
    <div inert><form>${PICKER_2026_11.replace(">Instant<", ">inert<")}</form></div>
    <form data-chatgpt-composer>
      <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
      ${PICKER_2026_11}</form>`));
  const p = run("find_picker");
  assert.equal(p.via, "reasoning", JSON.stringify(p));
  assert.equal(p.label, "Instant");
});

test("picker: the composer's own picker wins over the same markup elsewhere on the page", () => {
  const run = withLayout(page(`
    <div>${PICKER_2026_11.replace(">Instant<", ">elsewhere<")}</div>
    <form data-chatgpt-composer>
      <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
      ${PICKER_2026_11}</form>`));
  assert.equal(run("find_picker").label, "Instant");
});

test("picker: unknown markup with no plus button says what the composer form held", () => {
  const run = withLayout(page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
    <button aria-haspopup="menu">Add files and more</button><button aria-haspopup="menu">?</button></form>`));
  const p = run("find_picker");
  assert.equal(p.ok, false);
  assert.match(p.error, /^composer toolbar not found \(.*2 menu button\(s\) in the composer form\)$/);
});

// The open menu from the same capture: the arrow keys belong to the menu row,
// the slider span is aria-hidden and only carries the value, and an inert
// subtree holds model radios that are not on screen.
const MENU_2026_11 = `<div role="menu">
  <div role="menuitem" aria-label="Power" data-reasoning-slider="true" aria-keyshortcuts="ArrowLeft ArrowRight" id="power">Power</div>
  <span role="status">Instant, 1 of 3.</span>
  <span role="slider" aria-valuemin="0" aria-valuemax="2" aria-valuenow="0" aria-hidden="true" id="value"></span>
  <div aria-hidden="true" data-active="false" inert>
    <div role="menuitemradio" aria-checked="true">Latest</div>
    <div role="menuitemradio" aria-checked="false">GPT-5.5</div></div></div>`;

test("picker menu: the Nov 2026 menu reads its 3-step slider and focuses the menu row", () => {
  const run = page(MENU_2026_11);
  // Only the row has a box: the value span is visually hidden.
  run.window.eval(`HTMLElement.prototype.getBoundingClientRect = function () {
    return this.id === 'power' ? {top: 100, left: 40, width: 200, height: 30}
                               : {top: 0, left: 0, width: 0, height: 0};
  };`);
  const m = run("picker_menu");
  assert.equal(m.open, true);
  assert.equal(m.slider.now, 0);
  assert.equal(m.slider.min, 0);
  assert.equal(m.slider.max, 2);
  assert.equal(m.slider.focus, "row");
  assert.deepEqual([m.slider.thumbX, m.slider.thumbY], [140, 115]);
  assert.equal(m.level, "Instant, 1 of 3.");
  assert.deepEqual(JSON.parse(JSON.stringify(m.radios)), [], "the inert radios are not offered");
});

test("picker menu: an inert subtree's radios cannot be clicked", () => {
  const run = page(MENU_2026_11 + `<div role="menu"><div role="menuitemradio" id="live">Latest</div></div>`);
  let clicked = [];
  for (const el of run.doc.querySelectorAll('[role="menuitemradio"]')) {
    el.addEventListener("click", () => clicked.push(el.id || "inert"));
  }
  assert.equal(run("click_radio_latest").ok, true);
  assert.deepEqual(clicked, ["live"]);
  const none = page(MENU_2026_11);
  assert.equal(none("click_radio_latest").ok, false);
});

test("picker menu: the older slider is still focused on its thumb", () => {
  const run = withLayout(page(`<div data-testid="composer-intelligence-picker-content">
    <div data-model-reasoning-effort-slider><div role="slider" aria-valuenow="2" aria-valuemin="0" aria-valuemax="4"></div></div></div>`));
  assert.equal(run("picker_menu").slider.focus, "thumb");
});

test("picker menu: open when the content is a plain test-id container, not role=menu", () => {
  const run = withLayout(page(`<div data-testid="composer-intelligence-picker-content">
    <div data-model-reasoning-effort-slider><div role="slider" aria-valuenow="2" aria-valuemin="0" aria-valuemax="4"></div></div>
    <div role="menuitemradio" aria-checked="true">Latest</div></div>`));
  const m = run("picker_menu");
  assert.equal(m.open, true);
  assert.equal(m.slider.now, 2);
  assert.equal(m.slider.max, 4);
  assert.deepEqual(JSON.parse(JSON.stringify(m.radios)), [{ text: "Latest", checked: true }]);
});

test("picker menu: the slider inside the picker wins over any other slider", () => {
  const run = withLayout(page(`
    <div role="slider" aria-valuenow="9" aria-valuemin="0" aria-valuemax="9"></div>
    <div role="group"><div data-model-picker-power-slider>
      <div role="slider" aria-valuenow="1" aria-valuemin="0" aria-valuemax="4"></div></div></div>`));
  const m = run("picker_menu");
  assert.equal(m.open, true);
  assert.equal(m.slider.now, 1);
});

test("picker menu: closed when nothing is open", () => {
  const run = withLayout(page(`<form><button aria-haspopup="menu">Instant</button></form>`));
  assert.equal(run("picker_menu").open, false);
});

// Image attachments (`ask --image`). No DOM capture of these exists in the
// repo: the markup below is built from the selectors the feature's author
// recorded on a live English page (tile class, progressbar, file inputs), with
// the labels translated to check that none of them is read.
const composerWith = (inner) => `<form data-chatgpt-composer>
  <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>${inner}
  <input type="file" multiple accept="" id="any">
  <input type="file" accept="image/*" id="single">
  <button aria-label="发送">s</button></form>`;
const tile = (name, extra = "") => `<div class="wrap"><div role="button" class="composer-attachment-surface"
  aria-label="${name}">${name}${extra}</div><button aria-label="移除 ${name}" class="rm">x</button></div>`;

test("upload: the visible composer's multi-file input is stamped, never a hidden composer's", () => {
  const run = page(`
    <div hidden><form><div id="prompt-textarea" contenteditable="true"></div>
      <input type="file" multiple accept="" id="stale" data-cgu-upload="1"></form></div>
    ${composerWith("")}`);
  assert.equal(run("composer").composer, true);
  const t = run("tag_upload");
  assert.equal(t.ok, true);
  assert.deepEqual([...run.doc.querySelectorAll("[data-cgu-upload]")].map(n => n.id), ["any"]);
});

test("upload: no composer stamp, or no usable input, is an error", () => {
  const none = page(composerWith(""));
  assert.equal(none("tag_upload").ok, false, "composer probe has not run");
  const bare = page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
    <input type="file" accept="image/*"></form>`);
  bare("composer");
  const t = bare("tag_upload");
  assert.equal(t.ok, false);
  assert.match(t.error, /no file input on the composer \(1 inputs\)/);
});

test("upload: existing attachments are never clicked away", () => {
  // The tiles belong to whoever put them there. The port cannot tell its own
  // leftovers from a user's hand-attached files, so it does not touch them
  // (PR #48 review, round six).
  const run = page(composerWith(tile("old-a.png") + tile("old-b.png")));
  run("composer");
  let clicks = 0;
  for (const b of run.doc.querySelectorAll("button")) b.addEventListener("click", () => clicks++);
  const t = run("tag_upload");
  assert.equal(t.ok, true, "the input is still stamped for the caller");
  if (PORT) {
    // The port keeps the tiles and tells the caller, which refuses to upload.
    assert.equal(clicks, 0, "no tile, and no button near one, is pressed");
  } else {
    // The reference clears them, which is the behaviour the port refuses to
    // inherit (see DELIBERATE_DIVERGENCE in tests/python/test_dom_fixtures.py).
    assert.equal(t.removed, 2, "the reference removes both");
  }
  assert.equal(run.doc.querySelectorAll('[role="button"].composer-attachment-surface').length, 2);
  assert.equal(run("upload_state").tiles, 2, "and the caller can see why it refuses");
});

test("upload: a lone Send or menu button near a tile is never pressed", () => {
  for (const near of [
    `<button type="submit">x</button>`, `<button data-testid="send-button">x</button>`,
    `<button aria-haspopup="menu">x</button>`, `<button id="composer-submit-button">x</button>`,
  ]) {
    const run = page(composerWith(`<div><div role="button" class="composer-attachment-surface">old.png</div>${near}</div>`));
    run("composer");
    let clicks = 0;
    for (const b of run.doc.querySelectorAll("button")) b.addEventListener("click", () => clicks++);
    assert.equal(clicks, 0, near);
  }
});

test("upload state: a progressbar counts whatever its label's language", () => {
  for (const label of ["Uploading login-failed.PNG", "正在上传 login-failed.PNG", ""]) {
    const run = page(composerWith(tile("login-failed.PNG", `<div role="progressbar" aria-label="${label}"></div>`)));
    run("composer");
    assert.deepEqual(run("upload_state"), { form: true, tiles: 1, uploading: 1, failed: 0 }, label);
  }
});

test("upload state: done, and a file name that says 'failed' or 'error' is not a failure", () => {
  const run = page(composerWith(tile("login-failed.PNG")));
  run("composer");
  assert.deepEqual(run("upload_state"), { form: true, tiles: 1, uploading: 0, failed: 0 });
  const stem = page(composerWith(tile("Login-Failed")));
  stem("composer");
  assert.equal(stem("upload_state").failed, 0, "name shown without its extension");
});

test("upload state: a failed tile is seen by its text or its markup", () => {
  for (const extra of ["<span>Upload failed</span>", `<span role="alert">上传失败</span>`, `<span aria-invalid="true"></span>`]) {
    const run = page(composerWith(tile("login-failed.PNG", extra)));
    run("composer");
    assert.equal(run("upload_state").failed, 1, extra);
  }
});

test("upload state: a short or failure-like file name does not hide a real failure", () => {
  for (const name of ["a.png", "error.png"]) {
    const ok = page(composerWith(tile(name)));
    ok("composer");
    assert.equal(ok("upload_state_short").failed, 0, name);
    const cut = page(composerWith(tile("err…")));
    cut("composer");
    assert.equal(cut("upload_state_short").failed, 0, "an ellipsised name");
    for (const extra of ["<span>Upload failed</span>", `<span>Unable to upload ${name}</span>`, "<span>Error</span><i>!</i>"]) {
      const bad = page(composerWith(tile(name, extra)));
      bad("composer");
      assert.equal(bad("upload_state_short").failed, 1, name + " " + extra);
    }
  }
});

test("upload: a lone Send or menu button near a tile is never taken for its remove control", () => {
  for (const near of [
    `<button type="submit">x</button>`, `<button data-testid="send-button">x</button>`,
    `<button aria-haspopup="menu">x</button>`, `<button id="composer-submit-button">x</button>`,
  ]) {
    const run = page(composerWith(`<div><div role="button" class="composer-attachment-surface">old.png</div>${near}</div>`));
    run("composer");
    let clicks = 0;
    for (const b of run.doc.querySelectorAll("button")) b.addEventListener("click", () => clicks++);
    assert.equal(clicks, 0, near);
    assert.equal(clicks, 0, near);
  }
  // A box that reaches the editor is the composer itself, not the tile's own.
  const wide = page(`<form data-chatgpt-composer><div>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div>
    <div role="button" class="composer-attachment-surface">old.png</div><button id="go">go</button></div>
    <input type="file" multiple accept=""></form>`);
  wide("composer");
  let went = 0;
  wide.doc.querySelector("#go").addEventListener("click", () => went++);
  assert.equal(wide("tag_upload").ok, true);
  assert.equal(went, 0);
});

test("upload state: only the visible composer's tiles count, and no composer reads as unknown", () => {
  const run = page(`<div hidden><form><div id="prompt-textarea" contenteditable="true"></div>${tile("stale.png")}</form></div>
    ${composerWith(tile("login-failed.PNG"))}`);
  run("composer");
  assert.equal(run("upload_state").tiles, 1);
  const none = page(`<main>loading</main>`);
  assert.deepEqual(none("upload_state"), { form: false, tiles: 0, uploading: 0, failed: 0 });
});

test("mention menu: exactly one row titled as the app, badge allowed, highlight read", () => {
  const run = page(`<div data-mention-list-scroll-area>
    <button data-list-navigation-item="true">chatgpt-use-old\nlegacy</button>
    <button data-list-navigation-item="true" data-highlighted>Gmail\nmail</button>
    <button data-list-navigation-item="true">chatgpt-use DEV\nLocal project tools</button></div>`);
  const m = run("mention_menu");
  assert.equal(m.count, 1, JSON.stringify(m));
  assert.equal(m.highlighted, false, "Gmail is highlighted, not ours");
  run.doc.querySelectorAll("button")[1].removeAttribute("data-highlighted");
  run.doc.querySelectorAll("button")[2].setAttribute("aria-current", "true");
  assert.equal(run("mention_menu").highlighted, true);
});

test("mention menu: the other row markup, and no match / two matches", () => {
  const one = page(`<div role="listbox"><div class="__menu-item" tabindex="0">chatgpt-use</div></div>`);
  assert.equal(one("mention_menu").count, 1);
  const none = page(`<div role="listbox"><div class="__menu-item" tabindex="0">chatgpt-user</div><div class="__menu-item" tabindex="0">Drive</div></div>`);
  const m = none("mention_menu");
  assert.equal(m.count, 0);
  assert.deepEqual(JSON.parse(JSON.stringify(m.titles)), ["chatgpt-user", "Drive"]);
  const two = page(`<div role="menu"><div class="__menu-item" tabindex="0">chatgpt-use</div><div class="__menu-item" tabindex="0">chatgpt-use DEV</div></div>`);
  assert.equal(two("mention_menu").count, 2, "ambiguous: not chosen");
  const hidden = page(`<div hidden role="listbox"><div class="__menu-item" tabindex="0">chatgpt-use</div></div>`);
  assert.equal(hidden("mention_menu").count, 0);
});

test("mention menu: the sidebar's __menu-item rows are never read as the menu", () => {
  // As seen live: no popup open, sidebar entries share the class.
  const run = page(`<nav aria-label="Chat history">
    <a class="__menu-item" tabindex="0">New chat</a><a class="__menu-item" tabindex="0">Search</a>
    <div class="group __menu-item" tabindex="0">chatgpt-use</div></nav>
    <div class="__menu-item" tabindex="0">chatgpt-use</div>`);
  const m = run("mention_menu");
  assert.equal(m.count, 0, JSON.stringify(m));
  assert.deepEqual(JSON.parse(JSON.stringify(m.titles)), [], "outside a popup nothing counts");
});

test("connector pill: found in the composer by either markup", () => {
  for (const pill of [
    `<span data-id="plugin:asdk_app_1" data-keyword="chatgpt-use">chatgpt-use</span>`,
    `<span app-mention-path="app://x" app-mention-display-name="chatgpt-use" contenteditable="false">chatgpt-use</span>`,
  ]) {
    const run = page(`<form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox">${pill} </div></form>`);
    assert.equal(run("connector_pill").ok, true, pill);
  }
  const other = page(`<form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox">
    <span data-id="plugin:x" data-keyword="Gmail">Gmail</span></div></form>`);
  const r = other("connector_pill");
  assert.equal(r.ok, false);
  assert.deepEqual(JSON.parse(JSON.stringify(r.pills)), ["Gmail"]);
});

test("connector flow: the mention is typed, the menu offers the app, and the chosen app leaves a pill", () => {
  // The whole flow of `ask --connector`: the mention goes into the composer,
  // the menu offers the app, the app is chosen, and the composer ends up
  // holding a pill for it. The page below is that flow, step by step.
  const run = page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox">@chatgpt-use</div>
    <div data-mention-list-scroll-area>
      <button data-list-navigation-item="true">Gmail\nmail</button>
      <button data-list-navigation-item="true" data-highlighted>chatgpt-use DEV\nLocal project tools</button>
    </div></form>`);
  const menu = run("mention_menu");
  assert.equal(menu.count, 1, JSON.stringify(menu));
  assert.equal(menu.highlighted, true, "the app's own row is the highlighted one");
  // The app is chosen: the menu closes and the composer holds a pill.
  run.doc.querySelector("[data-mention-list-scroll-area]").remove();
  run.doc
    .querySelector("[contenteditable]")
    .insertAdjacentHTML(
      "beforeend",
      '<span data-id="plugin:asdk_app_1" data-keyword="chatgpt-use" contenteditable="false">chatgpt-use</span> ',
    );
  const pill = run("connector_pill");
  assert.equal(pill.ok, true, JSON.stringify(pill));
  assert.deepEqual(JSON.parse(JSON.stringify(pill.pills)), ["chatgpt-use"]);
  // A menu that never offered the app leaves no pill behind.
  const other = page(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox">@chatgpt-use</div>
    <div data-mention-list-scroll-area><button data-list-navigation-item="true">Gmail\nmail</button></div></form>`);
  assert.equal(other("mention_menu").count, 0);
  assert.equal(other("connector_pill").ok, false);
});
test("fingerprint: a connector pill is not message text", () => {
  const run = page(`<form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox">
    <span data-id="plugin:a" data-keyword="chatgpt-use" contenteditable="false">chatgpt-use</span> ab</div></form>`);
  assert.equal(run("composer_fingerprint").n, 2, "only 'ab' counts");
  const bare = page(`<form data-chatgpt-composer><div contenteditable="true" data-lexical-editor="true" role="textbox">ab</div></form>`);
  assert.equal(run("composer_fingerprint").h, bare("composer_fingerprint").h, "same hash as the text alone");
});

// Issue #32: the chat-specific temporary load limit, the account-wide
// throttle, a login page and an unknown dialog are four different pages, and
// the recovery policy is decided by telling them apart. No DOM capture of the
// retry panel exists in the repo: the markup below is the shape the issue
// describes (the message and a button inside the same panel).
const LIMIT = "A temporary limit is preventing this chat from loading. Try again later.";

test("chat loading: the limit is seen, and separated from the account throttle", () => {
  const limited = limitPage(`<main><div role="alert"><p>${LIMIT}</p>
    <button type="button">Retry</button></div></main>`);
  const probe = limited("chat_loading");
  assert.equal(probe.loading, true, JSON.stringify(probe));
  assert.equal(probe.message, LIMIT);
  assert.equal(probe.retry, true, "the panel's own Retry is usable");
  // The account-wide throttle is a different message and must not match.
  const throttled = limitPage(`<main><div role="alert">Too many requests. Try again later.</div></main>`);
  assert.equal(throttled("chat_loading").loading, false);
  // A clean, ready page says nothing.
  const ready = limitPage(`<form data-chatgpt-composer>
    <div contenteditable="true" data-lexical-editor="true" role="textbox"></div></form>`);
  assert.equal(ready("chat_loading").loading, false);
  assert.equal(ready("chat_loading").retry, false);
});

test("chat loading: Retry is only usable when it is inside the limit's own panel", () => {
  // A Retry elsewhere on the page belongs to something else and is refused.
  const elsewhere = limitPage(`<main><div role="alert"><p>${LIMIT}</p></div>
    <footer><button type="button">Retry</button></footer></main>`);
  assert.equal(elsewhere("chat_loading").loading, true);
  assert.equal(elsewhere("chat_loading").retry, false, "a Retry outside the panel is not ours");

  // An absent, disabled or hidden control is not a control.
  for (const [label, button] of [
    ["no button", ""],
    ["disabled", '<button type="button" disabled>Retry</button>'],
    ["aria-disabled", '<button type="button" aria-disabled="true">Retry</button>'],
    ["hidden", '<div hidden><button type="button">Retry</button></div>'],
    ["another action", '<button type="button">Reload</button>'],
  ]) {
    const run = limitPage(`<main><div role="alert"><p>${LIMIT}</p>${button}</div></main>`);
    assert.equal(run("chat_loading").loading, true, label);
    assert.equal(run("chat_loading").retry, false, label);
    assert.equal(run("click_retry").clicked, false, label);
  }
});

test("chat loading: the Retry is clicked once, and only the panel's own", () => {
  const run = limitPage(`<main><div role="alert"><p>${LIMIT}</p>
    <button type="button">Retry</button></div></main>`);
  let panelClicks = 0;
  let otherClicks = 0;
  run.doc.querySelector('[role="alert"] button').addEventListener("click", () => panelClicks++);
  run.doc.body.insertAdjacentHTML("beforeend", '<button type="button">Retry</button>');
  // The other Retry sits elsewhere on the page, as it would in a real one.
  run.doc.querySelectorAll("body > button").forEach((b) => {
    b.getBoundingClientRect = () => ({top: 400, left: 400, width: 70, height: 40});
    b.addEventListener("click", () => otherClicks++);
  });
  const clicked = run("click_retry");
  assert.equal(clicked.clicked, true);
  assert.equal(panelClicks, 1, "the panel's Retry was pressed");
  assert.equal(otherClicks, 0, "the page's other Retry was not");
});

test("chat loading: the panel is reported after the retry was pressed, clicked false", () => {
  // The page drops the Retry the moment it is used: the probe still says what
  // it saw, so the caller knows the click landed on something.
  const run = limitPage(`<main><div role="alert"><p>${LIMIT}</p>
    <button type="button">Retry</button></div></main>`);
  run.doc.querySelector('[role="alert"] button').addEventListener("click", (e) => e.target.remove());
  const clicked = run("click_retry");
  assert.equal(clicked.clicked, true);
  assert.equal(clicked.message, LIMIT);
  // And now the button is gone, so a second press is refused.
  assert.equal(run("chat_loading").retry, false);
  assert.equal(run("click_retry").clicked, false);
});

test("chat loading: a broad ancestor never lends its unrelated Retry", () => {
  // The message sits in a plain `section` next to another function's Retry.
  // A layout element is not an error boundary, so that button is not ours.
  const section = limitPage(`<section><div><p>${LIMIT}</p></div>
    <div class="other"><button type="button">Retry</button></div></section>`);
  assert.equal(section("chat_loading").loading, true);
  assert.equal(section("chat_loading").retry, false, "a section is layout, not an error panel");
  assert.equal(section("click_retry").clicked, false);

  // The same for an article, and for the whole main.
  for (const wrap of ["article", "main"]) {
    const run = limitPage(`<${wrap}><p>${LIMIT}</p><button>Retry</button></${wrap}>`);
    assert.equal(run("chat_loading").loading, true, wrap);
    assert.equal(run("chat_loading").retry, false, wrap);
  }
});

test("chat loading: only the panel that shows the message, when there are several", () => {
  // Two error surfaces; only the one with the chat-loading message can lend a
  // Retry, and the other's button is never pressed.
  const run = limitPage(`
    <div role="alert"><p>A temporary limit is preventing this chat from loading. Try again later.</p></div>
    <div role="alert"><p>Something else went wrong.</p><button>Retry</button></div>`);
  assert.equal(run("chat_loading").loading, true);
  assert.equal(run("chat_loading").retry, false, "the other panel's Retry is not ours");
  let other = 0;
  run.doc.querySelectorAll('[role="alert"]')[1].querySelector("button")
    .addEventListener("click", () => other++);
  assert.equal(run("click_retry").clicked, false);
  assert.equal(other, 0);
});

test("chat loading: a nested dialog resolves to the innermost declared panel", () => {
  const run = limitPage(`<div role="dialog"><div><p>${LIMIT}</p></div>
    <button type="button">Retry</button></div>`);
  assert.equal(run("chat_loading").retry, true);
  const clicked = run("click_retry");
  assert.equal(clicked.clicked, true);
  assert.equal(clicked.message, LIMIT);
});

test("chat loading: a control with no rendered box is not clickable", () => {
  for (const [label, style, button] of [
    ["display none", "display:none", '<button type="button" style="display:none">Retry</button>'],
    ["visibility hidden", "visibility:hidden", '<button type="button" style="visibility:hidden">Retry</button>'],
  ]) {
    const run = limitPage(`<div role="alert"><p>${LIMIT}</p>${button}</div>`);
    assert.equal(run("chat_loading").retry, false, label);
    assert.equal(run("click_retry").clicked, false, label);
  }
});

test("chat loading: a dialog holding another action does not lend its Retry", () => {
  // The message and an unrelated control share one dialog. The dialog is a
  // BOUND on the search, not proof that every button in it is the error's.
  const stray = limitPage(`<div role="dialog">
    <div><p>${LIMIT}</p></div>
    <button type="button">Retry</button>
    <button type="button">Buy more credits</button></div>`);
  assert.equal(stray("chat_loading").loading, true);
  assert.equal(stray("chat_loading").retry, false, "another action in the dialog is not ours");
  assert.equal(stray("click_retry").clicked, false);

  // Two Retry buttons in one dialog: which one is the error's cannot be known.
  const ambiguous = limitPage(`<div role="dialog"><p>${LIMIT}</p>
    <button type="button">Retry</button><button type="button">Retry</button></div>`);
  // Side by side, as they would be on a real page: both are on screen, so
  // both are usable — and two usable ones are not a choice.
  ambiguous.doc.querySelectorAll("button").forEach((b, i) => {
    b.getBoundingClientRect = () => ({top: 0, left: i * 40, width: 30, height: 20});
  });
  assert.equal(ambiguous("chat_loading").loading, true);
  assert.equal(ambiguous("click_retry").clicked, false, "ambiguous: nothing is pressed");

  // The same message, wrapped in a nested component inside the dialog, with
  // the Retry beside it: that is the real shape and it still works.
  const nested = limitPage(`<div role="dialog">
    <div class="body"><div class="error"><p>${LIMIT}</p>
      <button type="button">Retry</button></div></div></div>`);
  assert.equal(nested("chat_loading").retry, true);
  assert.equal(nested("click_retry").clicked, true);
});

test("chat loading: a transparent or off-screen Retry is not clickable", () => {
  // `opacity: 0` is how a page keeps a control in the DOM without offering it.
  const transparent = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <button type="button" style="opacity:0">Retry</button></div>`);
  assert.equal(transparent("chat_loading").retry, false, "opacity 0 is not visible");
  assert.equal(transparent("click_retry").clicked, false);

  // A control scrolled out of the viewport is not on screen either.
  const offscreen = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <button type="button" id="off">Retry</button></div>`);
  offscreen.doc.getElementById("off").getBoundingClientRect = () =>
    ({top: -500, bottom: -460, left: 10, right: 80, width: 70, height: 40});
  assert.equal(offscreen("chat_loading").retry, false, "off screen is not visible");
  assert.equal(offscreen("click_retry").clicked, false);
});

test("chat loading: a control the page hides around it is not clickable", () => {
  // `opacity` is not inherited: a button inside a faded box keeps its own
  // opacity, so only the ancestor tells that nothing is shown.
  const faded = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <div style="opacity:0"><button type="button">Retry</button></div></div>`);
  assert.equal(faded("chat_loading").retry, false, "a faded ancestor hides the Retry");
  assert.equal(faded("click_retry").clicked, false);

  // `display: none` removes the whole subtree: the button still has its own
  // style and its own box, and is still not on the page.
  const unrendered = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <div style="display:none"><button type="button">Retry</button></div></div>`);
  assert.equal(unrendered("chat_loading").retry, false, "an unrendered ancestor hides the Retry");
  assert.equal(unrendered("click_retry").clicked, false);

  // A container that clips its content hides what falls outside it.
  const clipped = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <div id="clip" style="overflow:hidden"><button type="button" id="out">Retry</button></div></div>`);
  clipped.doc.getElementById("clip").getBoundingClientRect = () =>
    ({top: 0, bottom: 20, left: 0, right: 100, width: 100, height: 20});
  clipped.doc.getElementById("out").getBoundingClientRect = () =>
    ({top: 200, bottom: 240, left: 10, right: 90, width: 80, height: 40});
  assert.equal(clipped("chat_loading").retry, false, "a clipped Retry is not visible");
  assert.equal(clipped("click_retry").clicked, false);

  // A control with no area at all is not a control.
  const flat = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <button type="button" id="flat">Retry</button></div>`);
  flat.doc.getElementById("flat").getBoundingClientRect = () =>
    ({top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0});
  assert.equal(flat("chat_loading").retry, false, "a Retry with no box is not visible");
  assert.equal(flat("click_retry").clicked, false);
});

test("chat loading: a Retry the page clips in half is not clickable", () => {
  // The button sticks out of a clipping container, and the click would land
  // on the part that is not there. The browser's own hit test knows that —
  // hand-rolled rectangle arithmetic only guessed at it.
  const run = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <div id="clip" style="overflow:hidden"><button type="button" id="half">Retry</button></div></div>`);
  run.doc.getElementById("clip").getBoundingClientRect = () =>
    ({top: 0, bottom: 20, left: 0, right: 100, width: 100, height: 20});
  // The button spans 10..50, so its centre (30) is below the clip.
  run.doc.getElementById("half").getBoundingClientRect = () =>
    ({top: 10, bottom: 50, left: 10, right: 90, width: 80, height: 40});
  assert.equal(run("chat_loading").retry, false, "a half-clipped Retry is not visible");
  assert.equal(run("click_retry").clicked, false);
});

test("chat loading: a Retry that something else covers is not clickable", () => {
  // A click at the button's centre would reach the element on top of it, so
  // pressing "Retry" would press that instead.
  const run = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <button type="button" id="retry">Retry</button>
    <div id="cover"></div></div>`);
  run.doc.getElementById("cover").getBoundingClientRect = () =>
    ({top: 0, bottom: 10, left: 0, right: 10, width: 10, height: 10});
  assert.equal(run("chat_loading").retry, false, "a covered Retry is not visible");
  assert.equal(run("click_retry").clicked, false);
});

test("chat loading: a page that cannot hit-test refuses to press anything", () => {
  // No hit test means no answer, and no answer is not a click: the recovery
  // would rather reattach than press a control it cannot see.
  const run = limitPage(`<div role="alert"><p>${LIMIT}</p>
    <button type="button">Retry</button></div>`);
  run.window.eval("delete document.elementFromPoint");
  assert.equal(run("chat_loading").retry, false, "no hit test, no click");
  assert.equal(run("click_retry").clicked, false);
});


// -- the incoming-message rejection (issue #33) ------------------------------
//
// The reducer's whole permission to retry comes from this probe finding the
// refusal and NOT finding something else. These cases pin where it looks: the
// composer's own neighbourhood, not the whole page, so a notice elsewhere is
// never read as a refusal of the message just typed.

const TOO_LONG = "The message you submitted was too long, please edit it and resubmit";

test("rejection: the inline refusal beside the composer is found", () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert">${TOO_LONG}</div>`);
  assert.equal(run("rejection").text, TOO_LONG);
});

test("rejection: an alertdialog carrying the refusal is found", () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alertdialog">${TOO_LONG}</div>`);
  assert.equal(run("rejection").text, TOO_LONG);
});

test("rejection: a page with no refusal reads as nothing", () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert">Some other notice entirely</div>`);
  assert.equal(run("rejection").text, "Some other notice entirely");
});

test("rejection: hidden alerts are not read", () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert" style="display:none">${TOO_LONG}</div>`);
  assert.equal(run("rejection").text, "");
});

test("rejection: the same phrase twice is counted twice", () => {
  // The old notice stays on the page and the next attempt is refused with
  // identical wording. A count is what makes the second refusal visible.
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert">${TOO_LONG}</div>
    <div role="alert">${TOO_LONG}</div>`);
  assert.equal(run("rejection").text, TOO_LONG, "the phrase is listed once");
  assert.equal(run("rejection").counts[TOO_LONG], 2, "but counted twice");
});

test("rejection: an unrelated alert near the composer hides nothing", () => {
  // The composer's neighbourhood has a notice that is not a refusal, and the
  // real refusal is further down the page. Stopping at the first notice found
  // would have missed it.
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert">Your subscription renews on Monday</div>
    <div id="far" role="alert">${TOO_LONG}</div>`);
  const r = run("rejection");
  assert.equal(r.counts[TOO_LONG], 1, "the refusal further down is counted");
  assert.ok(r.text.includes(TOO_LONG));
});

test("rejection: one notice reads as one", () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert">${TOO_LONG}</div>`);
  assert.equal(run("rejection").counts[TOO_LONG], 1);
});

// A refusal that reuses the notice it already had leaves the count alone:
// the phrase is on the page exactly as often as before. What tells it apart
// is the WRITE, so the probe watches for one.

test("rejection: a notice filled again is a rewrite", async () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert" id="n">${TOO_LONG}</div>`);
  const first = run("rejection");
  assert.equal(first.counts[TOO_LONG], 1);
  assert.deepEqual(first.rewrites, {}, "nothing was written yet");
  // The page fills the same notice again, with the same wording.
  run.doc.getElementById("n").textContent = TOO_LONG;
  await new Promise((resolve) => setTimeout(resolve, 0));
  const second = run("rejection");
  assert.equal(second.rewrites[TOO_LONG], 1, "the write is what the count cannot show");
  assert.equal(second.counts[TOO_LONG], 1, "and the count did not change");
});

test("rejection: another notice filled again is not a refusal", async () => {
  const run = page(`
    <form><div data-cgu-composer contenteditable="true"></div></form>
    <div role="alert" id="n">${TOO_LONG}</div>
    <div role="alert" id="other">Your subscription renews on Monday</div>`);
  run("rejection");
  run.doc.getElementById("other").textContent = "Your subscription renews on Tuesday";
  await new Promise((resolve) => setTimeout(resolve, 0));
  const second = run("rejection");
  assert.deepEqual(second.rewrites, {}, "a notice that is not a refusal is not a rewrite");
});


// -- the Project operations (issue #70) ------------------------------------
//
// The project probe drives the page's own controls: the list of projects in
// the sidebar, the dialog the new-project control opens, and the chat menu
// that files a conversation into a project. The markup below is the shape
// those controls have; no private endpoint is involved anywhere in it.

// The probe reads its configuration from the page, so one dumped probe
// serves every case.
const project = (run, cfg) => {
  run.window.__cguProject = cfg;
  return run("project_ui");
};

// The conversation the fixtures talk about.
const CHAT_CONVO = "11111111-2222-3333-4444-555555555555";

test("project lookup: the exact name is found, and a similar name is a different project", () => {
  const run = page(`<nav><a href="/g/aaa/project">chatgpt-use</a>
    <a href="/g/bbb/project">chatgpt-use DEV</a>
    <a href="/g/ccc/c/111">chatgpt-use</a></nav>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(found.ok, true, JSON.stringify(found));
  assert.equal(found.id, "aaa");
  assert.equal(project(run, {step: "lookup", name: "chatgpt-use DEV"}).id, "bbb");
  const missing = project(run, {step: "lookup", name: "chatgpt"});
  assert.equal(missing.ok, false);
  assert.equal(missing.count, 0);
});

test("project lookup: two projects with one name are ambiguous, not a guess", () => {
  const run = page(`<nav><a href="/g/a/project">chatgpt-use</a><a href="/g/b/project">chatgpt-use</a></nav>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(found.ok, false);
  assert.equal(found.count, 2);
});

test("project create: the control opens the dialog, the name goes in, and the project appears", () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
  });
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, true, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "chatgpt-use");
  run.doc.querySelector('[role="dialog"] button').addEventListener("click", () => {
    run.doc.querySelector("nav").insertAdjacentHTML(
      "beforeend", '<a href="/g/new1/project">chatgpt-use</a>');
  });
  assert.equal(project(run, {step: "confirm", name: "chatgpt-use"}).ok, true);
  assert.equal(project(run, {step: "lookup", name: "chatgpt-use"}).id, "new1");
});

test("project create: the sidebar's search box is never taken for the name field", () => {
  const run = page(`<input placeholder="Search chats"/>`);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "");
});

test("project create: a control that is not there is reported, not worked around", () => {
  const run = page(`<nav></nav>`);
  for (const step of ["open_new", "name_field", "confirm"]) {
    const answer = project(run, {step, name: "chatgpt-use"});
    assert.equal(answer.ok, false, step);
    assert.ok(answer.error, step);
  }
});

test("the conversation's own menu is opened, not another one's", () => {
  const run = page(`<nav>
      <div class="row"><a href="/c/aaaaaaaa-1111-2222-3333-444444444444">Other chat</a>
        <button aria-label="More">…</button></div>
      <div class="row"><a href="/c/${CHAT_CONVO}">The chat</a>
        <button aria-label="More">…</button></div>
    </nav>
    <div role="menu" hidden><button role="menuitem">Rename</button></div>`);
  const rows = run.doc.querySelectorAll(".row");
  rows[0].querySelector("button").addEventListener("click", () => {
    run.doc.body.dataset.opened = "other chat";
  });
  rows[1].querySelector("button").addEventListener("click", () => {
    run.doc.body.dataset.opened = "the chat";
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  const answer = chatTitle(run, {step: "menu"});
  assert.equal(answer.ok, true, JSON.stringify(answer));
  assert.equal(run.doc.body.dataset.opened, "the chat", "another conversation's menu was opened");
  run.window.__cguTitle = {convo: "bbbbbbbb-1111-2222-3333-444444444444", step: "menu"};
  const missing = JSON.parse(run.window.eval(probe("chat_title")));
  assert.equal(missing.ok, false, "a conversation the page does not show has no menu");
});

test("a conversation without a menu of its own is reported", () => {
  const run = page(`<nav><div class="row"><a href="/c/${CHAT_CONVO}">The chat</a></div></nav>`);
  const answer = chatTitle(run, {step: "menu"});
  assert.equal(answer.ok, false);
  assert.ok(answer.error);
});

test("filing: the membership needs the project AND the conversation", () => {
  // A project page whose own list has not rendered says nothing about the
  // conversation: a page that says nothing is not a page that says no.
  const projectPage = page(
    `<main><a href="/g/gizmo-1/project">chatgpt-use</a></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const onProject = project(projectPage, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(onProject.state, "unknown", JSON.stringify(onProject));

  // Another conversation of the same project is not this conversation.
  const otherChat = page(`<nav><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Other</a></nav>`);
  const other = project(otherChat, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(other.state, "unknown", JSON.stringify(other));

  // The page IS this conversation under another project: the page itself
  // says where the conversation lives, and it is not ours.
  const otherProject = page(
    `<nav><a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a></nav>`,
    "https://chatgpt.com/g/gizmo-2/c/" + CHAT_CONVO,
  );
  const elsewhere = project(otherProject, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(elsewhere.state, "not_member", JSON.stringify(elsewhere));

  // A sidebar link is not proof: the page is not the project, so a link
  // the app left behind says nothing about where the conversation lives.
  const inside = page(`<nav><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></nav>`);
  const member = project(inside, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(member.state, "unknown", JSON.stringify(member));

  // The project's own page, listing the conversation in the page's own
  // list -- in two renderings of that list that agree about it. The
  // sidebar is not: it is on every page and lists the conversations of
  // every project. And the list itself does not prove membership: an
  // entry of a collection may be a leftover of an earlier render, and
  // two renderings may be two paintings of ONE state (review, rounds
  // nineteen and twenty).
  const listed = page(
    `<main>${twice(`<ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
    </ul>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inList = project(listed, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inList.state, "unknown", JSON.stringify(inList));

  // ONE rendering of the list says the same: an entry that sits in it may
  // be a leftover of an earlier render, and a leftover looks exactly like
  // a current entry. The page cannot tell the two apart, so it says
  // unknown -- and an unknown never moves a conversation (review, round
  // nineteen).
  const once = page(
    `<main><div aria-label="chatgpt-use conversations"><ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
    </ul></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inOne = project(once, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inOne.state, "unknown", JSON.stringify(inOne));

  // The conversation's own page, with the breadcrumb that shows the
  // project it is in, is proof.
  const shows = page(
    `<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>
     <nav aria-label="Breadcrumb"><a href="/g/gizmo-1/project">chatgpt-use</a></nav>`,
  );
  const inProject = project(shows, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(inProject.state, "member", JSON.stringify(inProject));

  // And the active page says so: the page IS the conversation in the project.
  const moved = page(
    `<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>`,
    "https://chatgpt.com/g/gizmo-1/c/" + CHAT_CONVO,
  );
  const onIt = project(moved, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(onIt.state, "member", JSON.stringify(onIt));
});

test("filing: a page that says nothing says unknown, never not_member", () => {
  // A stale link to ANOTHER project in the sidebar: the page is the
  // conversation, and the sidebar is not a witness. Nothing says where
  // the conversation lives, so nothing is concluded.
  const stale = page(`<nav><a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a></nav>`);
  const staleAnswer = project(stale, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(staleAnswer.state, "unknown", JSON.stringify(staleAnswer));

  // A sidebar that lists OTHER conversations says nothing about this one.
  const others = page(
    `<nav><a href="/c/aaaaaaaa-1111-2222-3333-444444444444">Other</a></nav>`,
  );
  const othersAnswer = project(others, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(othersAnswer.state, "unknown", JSON.stringify(othersAnswer));

  // The project's own page, whose list has not rendered yet: the absence
  // of the conversation proves nothing.
  const notRendered = page(`<main><h1>chatgpt-use</h1></main>`, "https://chatgpt.com/g/gizmo-1/project");
  const notRenderedAnswer = project(notRendered, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(notRenderedAnswer.state, "unknown", JSON.stringify(notRenderedAnswer));

  // A breadcrumb without a link to a project names no project.
  const bareCrumb = page(
    `<nav aria-label="Breadcrumb"><span>The chat</span></nav>`,
  );
  const bareCrumbAnswer = project(bareCrumb, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(bareCrumbAnswer.state, "unknown", JSON.stringify(bareCrumbAnswer));

  // A breadcrumb that names ANOTHER project is proof that the
  // conversation is somewhere else.
  const otherCrumb = page(
    `<nav aria-label="Breadcrumb"><a href="/g/gizmo-2/project">other</a></nav>`,
  );
  const otherCrumbAnswer = project(otherCrumb, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(otherCrumbAnswer.state, "not_member", JSON.stringify(otherCrumbAnswer));

  // The page IS the conversation under another project.
  const underOther = page(
    `<nav><a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a></nav>`,
    "https://chatgpt.com/g/gizmo-2/c/" + CHAT_CONVO,
  );
  const underOtherAnswer = project(underOther, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(underOtherAnswer.state, "not_member", JSON.stringify(underOtherAnswer));

  // The page IS the conversation in the project: the exact URL is proof.
  const exact = page(
    `<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>`,
    "https://chatgpt.com/g/gizmo-1/c/" + CHAT_CONVO,
  );
  const exactAnswer = project(exact, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(exactAnswer.state, "member", JSON.stringify(exactAnswer));
});

test("filing: the project's own list is the only witness on the project's page", () => {
  // The project's list rendered and it holds the conversation in two
  // renderings that agree about it -- and that is still no proof: the
  // page may keep ONE state and paint it twice, and the DOM cannot tell
  // two paintings of one state from two states (review, round twenty).
  const holds = page(
    `<main>${twice(`<ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
    </ul>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inIt = project(holds, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inIt.state, "unknown", JSON.stringify(inIt));

  // The project's list rendered and it does NOT hold the conversation:
  // the conversation is somewhere else. This is the one case where the
  // project page may say no -- because the list is the list.
  const without = page(
    `<main><div aria-label="chatgpt-use conversations"><ul>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
      <li><a href="/g/gizmo-1/c/bbbbbbbb-1111-2222-3333-444444444444">A third</a></li>
    </ul></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const notInIt = project(without, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(notInIt.state, "not_member", JSON.stringify(notInIt));

  // A link in a MESSAGE is not the project's list: a message may mention
  // a conversation of the project without the conversation being in it.
  const inMessage = page(
    `<main><div data-message-author-role="user">
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">a link in a message</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const mentioned = project(inMessage, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(mentioned.state, "unknown", JSON.stringify(mentioned));

  // An unrelated block of the page is not the list either.
  const inBlock = page(
    `<main><div class="block">
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">a link in a block</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const blocked = project(inBlock, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(blocked.state, "unknown", JSON.stringify(blocked));

  // A stale link the app left behind after a move that never happened is
  // not the list either -- not even when it is a link to THIS
  // conversation: a link that stands alone says nothing about what the
  // project holds.
  const stale = page(
    `<main><a href="/g/gizmo-1/c/${CHAT_CONVO}">an old link</a></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const staleAnswer = project(stale, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(staleAnswer.state, "unknown", JSON.stringify(staleAnswer));
});

test("filing: a block of the page that holds links is not the project's list", () => {
  // A message that mentions two conversations of the project is not the
  // project's list: the message talks about them, it does not list them.
  const inMessage = page(
    `<main><div data-message-author-role="user"><p>see
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">this</a> and
      <a href="/g/gizmo-1/c/bbbbbbbb-1111-2222-3333-444444444444">that</a>
    </p></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const mentioned = project(inMessage, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(mentioned.state, "unknown", JSON.stringify(mentioned));

  // An unrelated block that holds two links is not a list either: the page
  // never said that it was one.
  const inBlock = page(
    `<main><div class="block">
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">one</a>
      <a href="/g/gizmo-1/c/bbbbbbbb-1111-2222-3333-444444444444">two</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const blocked = project(inBlock, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(blocked.state, "unknown", JSON.stringify(blocked));
});

test("filing: an ancestor that names another project outranks the container that names ours", () => {
  // The container says it is ours, but the page wraps it in a section
  // that says it belongs to ANOTHER project. The page contradicts
  // itself, and a contradiction is not a proof: the whole ancestry is
  // read before anything is accepted (review, round sixteen).
  const populated = page(
    `<section data-gizmo-id="gizmo-2"><main>
      <div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"><ul>
        <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
      </ul></div></main></section>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const conflicted = project(populated, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(conflicted.state, "unknown", JSON.stringify(conflicted));

  // The same contradiction with an empty list: the empty list of another
  // project is not this project's empty list, and it says nothing about
  // what this project holds.
  const empty = page(
    `<section data-gizmo-id="gizmo-2"><main>
      <div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"></div>
    </main></section>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const emptyConflict = project(empty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(emptyConflict.state, "unknown", JSON.stringify(emptyConflict));

  // A name of another project on an ancestor vetoes as well: the value
  // of the attribute IS the project, and it is compared exactly.
  const named = page(
    `<section data-project-name="other"><main>
      <div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"><ul>
        <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
      </ul></div></main></section>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const namedConflict = project(named, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(namedConflict.state, "unknown", JSON.stringify(namedConflict));

  // An ancestor that says nothing about any project vetoes nothing: the
  // list of ours is still the list of ours -- and two renderings of it
  // are not two witnesses (review, round twenty).
  const plain = page(
    `<section class="panel"><main>${twice(`<ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul>`)}</main></section>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const ours = project(plain, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(ours.state, "unknown", JSON.stringify(ours));
});

test("filing: a mention in a message is not an item of the list, and it does not fill it either", () => {
  // The list of the project shows nothing but a mention in a message: a
  // mention is not an item of a list, so the list holds no items. The two
  // paths count the SAME links -- the one that looks for the list and
  // the one that looks for an empty list (review, round sixteen).
  const mentioned = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <div data-message-author-role="user">
        <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">a mention</a>
      </div></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const answer = project(mentioned, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(answer.state, "not_member", JSON.stringify(answer));

  // The list of the project holds a real item AND a mention: the mention
  // is not an item, and the item is still an item -- in two renderings
  // that are not two witnesses (review, round twenty).
  const both = page(
    `<main>${twice(`<div data-message-author-role="user">
        <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">a mention</a>
      </div>
      <ul><li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li></ul>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const withItem = project(both, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(withItem.state, "unknown", JSON.stringify(withItem));
});

test("filing: a conversation page of the project is not the listing of the project", () => {
  // The page is a DIFFERENT conversation of the project. It may hold a
  // collection of its own, and that collection says nothing about what
  // the project holds: only the LISTING of the project may answer that
  // (review, round seventeen).
  const other = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"><ul>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
    </ul></div></main>`,
    "https://chatgpt.com/g/gizmo-1/c/bbbbbbbb-1111-2222-3333-444444444444",
  );
  const answered = project(other, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(answered.state, "unknown", JSON.stringify(answered));

  // The same collection on the LISTING of the project does not answer
  // either: two renderings of the list may be two paintings of one state,
  // and an entry of a collection may be a leftover of an earlier render
  // (review, round twenty).
  const listing = page(
    `<main>${twice(`<ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const listed = project(listing, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(listed.state, "unknown", JSON.stringify(listed));
});

test("filing: a body that names another project vetoes the list as well", () => {
  // The ancestry of the container reaches the body of the document, and
  // the body is part of it: a body that says it belongs to ANOTHER
  // project contradicts the container, and the contradiction is read to
  // the end (review, round seventeen).
  const populated = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"><ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
    {body: {"data-gizmo-id": "gizmo-2"}},
  );
  const conflicted = project(populated, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(conflicted.state, "unknown", JSON.stringify(conflicted));

  // The same contradiction with an empty list says nothing either.
  const empty = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
    {body: {"data-gizmo-id": "gizmo-2"}},
  );
  const emptyConflict = project(empty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(emptyConflict.state, "unknown", JSON.stringify(emptyConflict));

  // The document element is an ancestor as well.
  const onHtml = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations"><ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
    {html: {"data-gizmo-id": "gizmo-2"}},
  );
  const htmlConflict = project(onHtml, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(htmlConflict.state, "unknown", JSON.stringify(htmlConflict));

  // A body that says nothing about any project vetoes nothing -- but two
  // renderings of the list are not two witnesses (review, round twenty).
  const plain = page(
    `<main>${twice(`<ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
    {body: {"class": "app"}},
  );
  const ours = project(plain, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(ours.state, "unknown", JSON.stringify(ours));
});

// The harness has no layout of its own, so a fixture that talks about
// WHERE an element is has to give the page one: the element of the
// document itself carries the size of the window.
const withGeometry = (run, width = 1024, height = 768) => {
  run.doc.documentElement.getBoundingClientRect = () => ({
    top: 0,
    left: 0,
    bottom: height,
    right: width,
    width: width,
    height: height,
  });
  return run;
};

// The box of a link, and the placing of one: the layout of the page is
// given to the fixture, and what the layout says is what counts.
const box = (top) => ({
  top: top,
  left: 0,
  bottom: top + 20,
  right: 120,
  width: 120,
  height: 20,
});
const place = (run, selector, rect) => {
  for (const el of run.doc.querySelectorAll(selector)) {
    el.getBoundingClientRect = () => rect;
  }
};

test("filing: a link the page does not show is not a conversation it holds", () => {
  // The layout of the page is given to the fixture, and every link is
  // given a box: the page has a geometry now, and what the geometry says
  // is what counts (review, rounds seventeen and eighteen).
  // The list holds a link that is far below the window: the page does
  // not show it, so it is not an item of the list, and it cannot say
  // that the conversation is in the project.
  const far = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a class="below" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(far);
  place(far, ".below", box(4000));
  place(far, ".here", box(20));
  const offScreen = project(far, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(offScreen.state, "not_member", JSON.stringify(offScreen));

  // The other way round: the visible link is the conversation, and the
  // link that is out of sight does not take it away -- but a list that
  // HOLDS the conversation does not prove membership either: an entry of
  // a collection may be a leftover of an earlier render, and two
  // renderings may be two paintings of ONE state (review, round twenty).
  const farOther = page(
    `<main>${twice(`
      <a class="below" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
      <a class="here" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(farOther);
  place(farOther, ".below", box(4000));
  place(farOther, ".here", box(20));
  const onScreen = project(farOther, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(onScreen.state, "unknown", JSON.stringify(onScreen));

  // A hidden template and a link of the navigation are not conversations
  // the page shows either: only the visible link of the content counts.
  const mixed = page(
    `<nav><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></nav>
    <main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a hidden href="/g/gizmo-1/c/template">Template</a>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(mixed);
  place(mixed, ".here", box(20));
  const onlyVisible = project(mixed, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(onlyVisible.state, "not_member", JSON.stringify(onlyVisible));

  // An element of no size is not an element the user can see: the page
  // has a layout here, so the size is the layout's answer and not the
  // absence of one.
  const flat = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a class="flat" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(flat);
  place(flat, ".flat", {
    top: 0,
    left: 0,
    bottom: 0,
    right: 0,
    width: 0,
    height: 0,
  });
  place(flat, ".here", box(20));
  const withoutSize = project(flat, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(withoutSize.state, "not_member", JSON.stringify(withoutSize));

  // The window may well hold the box of a link that the page has
  // scrolled out of the box of an ancestor: the ancestor clips it, and a
  // clipped link is not a conversation the page shows.
  const clipped = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <div class="scroller" style="overflow: hidden">
        <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(clipped);
  place(clipped, ".scroller", {
    top: 0,
    left: 0,
    bottom: 200,
    right: 300,
    width: 300,
    height: 200,
  });
  place(clipped, ".item", box(400));
  place(clipped, ".here", box(20));
  const outOfBox = project(clipped, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(outOfBox.state, "not_member", JSON.stringify(outOfBox));

  // A scrollport of NO SIZE shows nothing of its content: there is no
  // room in it for the link, so the link is out of sight -- and a list
  // that holds an out-of-sight link does not hold a conversation the page
  // shows (review, round twenty).
  const noWidth = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <div class="scroller" style="overflow: hidden">
        <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(noWidth);
  place(noWidth, ".scroller", {
    top: 0,
    left: 0,
    bottom: 200,
    right: 0,
    width: 0,
    height: 200,
  });
  place(noWidth, ".item", box(20));
  place(noWidth, ".here", box(20));
  const inNoWidth = project(noWidth, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inNoWidth.state, "not_member", JSON.stringify(inNoWidth));

  // The same with no height: a scrollport of no height shows nothing of
  // its content either.
  const noHeight = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <div class="scroller" style="overflow: hidden">
        <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
      <a class="here" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(noHeight);
  place(noHeight, ".scroller", {
    top: 0,
    left: 0,
    bottom: 0,
    right: 300,
    width: 300,
    height: 0,
  });
  place(noHeight, ".item", box(20));
  place(noHeight, ".here", box(20));
  const inNoHeight = project(noHeight, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inNoHeight.state, "not_member", JSON.stringify(inNoHeight));

  // Two renderings of ONE invisible entry are not two witnesses either:
  // the page does not show the entry at all.
  const invisibleTwice = page(
    `<main>${twice(
      `<div class="scroller" style="overflow: hidden">
        <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>`,
    )}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(invisibleTwice);
  place(invisibleTwice, ".scroller", {
    top: 0,
    left: 0,
    bottom: 200,
    right: 0,
    width: 0,
    height: 200,
  });
  place(invisibleTwice, ".item", box(20));
  const twiceInvisible = project(invisibleTwice, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(twiceInvisible.state, "unknown", JSON.stringify(twiceInvisible));
});

test("filing: a collection the page does not show says nothing", () => {
  // The list of the project is below the window: the page does not show
  // it, so what it does not hold is not evidence that the project does
  // not hold it (review, round twenty).
  const below = page(
    `<main><div class="list" data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(below);
  place(below, ".list", box(2000));
  place(below, ".item", box(2000));
  const outOfSight = project(below, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(outOfSight.state, "unknown", JSON.stringify(outOfSight));

  // The same with another conversation in it: a list nobody can see does
  // not say that the project holds no conversation of ours -- it says
  // nothing at all, and nothing is not a "no".
  const other = page(
    `<main><div class="list" data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a class="item" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(other);
  place(other, ".list", box(2000));
  place(other, ".item", box(2000));
  const notSeen = project(other, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(notSeen.state, "unknown", JSON.stringify(notSeen));

  // A list that a scrollport clips away is a list the page does not show
  // either, however much of the window its box is in.
  const clippedAway = page(
    `<main><div class="scroller" style="overflow: hidden">
      <div class="list" data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
        <a class="item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(clippedAway);
  place(clippedAway, ".scroller", {
    top: 0,
    left: 0,
    bottom: 200,
    right: 300,
    width: 300,
    height: 200,
  });
  place(clippedAway, ".list", box(400));
  place(clippedAway, ".item", box(400));
  const clipped = project(clippedAway, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(clipped.state, "unknown", JSON.stringify(clipped));

  // A list that the page SHOWS and that holds another conversation is
  // still the list of the project, and what it does not hold it does not
  // hold: that answer survives.
  const shown = page(
    `<main><div class="list" data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a class="item" href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  withGeometry(shown);
  place(shown, ".list", box(20));
  place(shown, ".item", box(20));
  const inTheList = project(shown, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inTheList.state, "not_member", JSON.stringify(inTheList));
});

test("filing: a list the page names is a list, whatever it holds", () => {
  // The page names the container as a list of conversations: that is the
  // page's own word for it, and one item is still an item of a list.
  // The list is rendered twice, and the two renderings agree about the
  // conversation -- which is no proof: they may be two paintings of ONE
  // state (review, round twenty).
  const named = page(
    `<main>${twice(`<a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inIt = project(named, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inIt.state, "unknown", JSON.stringify(inIt));

  // A list the page names and that holds nothing at all has rendered and
  // holds nothing: the project holds no conversations.
  const empty = page(
    `<main><div aria-label="chatgpt-use conversations"></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const emptyAnswer = project(empty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(emptyAnswer.state, "not_member", JSON.stringify(emptyAnswer));

  // An empty container that says nothing about itself is not known to be a
  // list at all, and it says nothing.
  const unnamed = page(
    `<main><div class="list"></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const unnamedAnswer = project(unnamed, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(unnamedAnswer.state, "unknown", JSON.stringify(unnamedAnswer));

  // A link that stands alone in a container that says nothing about itself
  // is not a list: it cannot be told apart from a leftover of an earlier
  // render, so the page says nothing rather than no.
  const lone = page(
    `<main><div class="row">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const loneAnswer = project(lone, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(loneAnswer.state, "unknown", JSON.stringify(loneAnswer));
});

test("filing: a list that belongs to somebody else is not the project's list", () => {
  // The page holds a list of conversations of THIS project -- and it is not
  // the list OF this project: the page never said whose list it is. It may
  // be a leftover of another render, or a list of something else, and the
  // absence of the conversation in it proves nothing (review, round nine).
  const other = page(
    `<main><ul>
      <li><a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a></li>
    </ul></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const otherAnswer = project(other, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(otherAnswer.state, "unknown", JSON.stringify(otherAnswer));

  // The very same list, but it holds THIS conversation: it is still not the
  // project's own list, and it cannot make the conversation a member.
  const mine = page(
    `<main><ul>
      <li><a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a></li>
    </ul></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const mineAnswer = project(mine, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(mineAnswer.state, "unknown", JSON.stringify(mineAnswer));

  // A named collection that belongs to somebody else -- the global "recent
  // conversations" of the page -- is not the list of this project either,
  // and an empty one of those says nothing about what the project holds.
  const recent = page(
    `<main><div aria-label="Recent conversations"></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const recentAnswer = project(recent, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(recentAnswer.state, "unknown", JSON.stringify(recentAnswer));

  // The project's OWN list: the page names the collection and names the
  // project it belongs to. That is the list -- and it is rendered twice,
  // which is no proof of anything: the two may be two paintings of ONE
  // state (review, round twenty).
  const own = page(
    `<main>${twice(`<a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const ownAnswer = project(own, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(ownAnswer.state, "unknown", JSON.stringify(ownAnswer));

  // The same list, owned by the project by its ID rather than by its name:
  // the page says whose list it is either way.
  const byId = page(
    `<main><div data-project-id="gizmo-1" aria-label="Conversations">
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const byIdAnswer = project(byId, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(byIdAnswer.state, "not_member", JSON.stringify(byIdAnswer));

  // An ancestor whose id merely CONTAINS the project's id is not the
  // project's content: "archive-gizmo-1-wrapper" is something else that
  // happens to hold the id as a substring, and the collection inside it
  // proves nothing (review, round ten).
  const substring = page(
    `<main><div id="archive-gizmo-1-wrapper">
      <section aria-label="Conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const substringAnswer = project(substring, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(substringAnswer.state, "unknown", JSON.stringify(substringAnswer));

  // And an ancestor that merely MENTIONS the project by name is no proof
  // either: the page never said that this is the project's content.
  const wrapper = page(
    `<main><div id="chatgpt-use-archive">
      <section aria-label="Conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const wrapperAnswer = project(wrapper, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(wrapperAnswer.state, "unknown", JSON.stringify(wrapperAnswer));

  // The same collection, inside a container the page marks as the
  // project's own content: the container carries the project's identity
  // AND is named after the project, so the page said whose content it is.
  // That IS the project's list, and it says the project holds no
  // conversations.
  const owned = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <section aria-label="Conversations"></section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const ownedAnswer = project(owned, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(ownedAnswer.state, "not_member", JSON.stringify(ownedAnswer));

  // An ancestor that carries the project's identity but that the page
  // names as something else is not the project's content: the page never
  // said whose content it is. It may hold a stale link, and its emptiness
  // proves nothing either -- so the project says unknown, and nothing is
  // moved (review, round eleven).
  const unrelated = page(
    `<main><div aria-label="Unrelated panel" data-project-id="gizmo-1">
      <section aria-label="Conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const unrelatedAnswer = project(unrelated, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(unrelatedAnswer.state, "unknown", JSON.stringify(unrelatedAnswer));

  // The same, with an EMPTY collection: an unrelated panel that happens to
  // hold the project's id says nothing about what the project holds.
  const unrelatedEmpty = page(
    `<main><div aria-label="Unrelated panel" data-project-id="gizmo-1">
      <section aria-label="Conversations"></section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const unrelatedEmptyAnswer = project(unrelatedEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(unrelatedEmptyAnswer.state, "unknown", JSON.stringify(unrelatedEmptyAnswer));

  // An ancestor that carries the identity and that the page does not name
  // at all: the page said which project, but never said what the
  // container is, so it is not the project's content either.
  const unnamed = page(
    `<main><div data-gizmo-id="gizmo-1">
      <section aria-label="Conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const unnamedAnswer = project(unnamed, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(unnamedAnswer.state, "unknown", JSON.stringify(unnamedAnswer));

  // A generic list nested INSIDE the project's own list: the inner one is
  // not the project's list, and the list around it is (review, round
  // eleven). The list around it is rendered twice -- and two renderings
  // are not two witnesses (review, round twenty).
  const nested = page(
    `<main>${twice(`<div aria-label="Conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>`, "chatgpt-use conversations", null)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const nestedAnswer = project(nested, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(nestedAnswer.state, "unknown", JSON.stringify(nestedAnswer));
});

test("filing: a collection named by its id is the project's list", () => {
  // The page names a container in three ways: its label, its test id and
  // its id. A collection that is named by its id is named as well -- and
  // the container the page marks as the project's own content is still
  // required (review, round twelve). The list is rendered twice, and the
  // two renderings agree about the conversation -- which proves nothing:
  // they may be two paintings of ONE state (review, round twenty).
  const owned = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <section id="gizmo-1-conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <section id="gizmo-1-conversations-b">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const ownedAnswer = project(owned, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(ownedAnswer.state, "unknown", JSON.stringify(ownedAnswer));

  // The same, empty: a collection the page names -- by its id -- that
  // belongs to this project and that holds no link has rendered and holds
  // nothing.
  const empty = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <section id="gizmo-1-conversations"></section>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const emptyAnswer = project(empty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(emptyAnswer.state, "not_member", JSON.stringify(emptyAnswer));

  // A ROW whose id happens to hold the words of a collection is a row of
  // the list, not the list: it does not make the page show a list.
  const row = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <a id="conversation-list-item" href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const rowAnswer = project(row, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(rowAnswer.state, "unknown", JSON.stringify(rowAnswer));

  // A ROW that the page marks with role="listitem" is a row as well: its
  // id may hold the words of a collection and the name of the project,
  // and it is still a row of the list, not the list (review, round
  // thirteen).
  const rowItem = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="listitem" id="gizmo-1-conversation-list">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const rowItemAnswer = project(rowItem, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(rowItemAnswer.state, "unknown", JSON.stringify(rowItemAnswer));

  // The other row-like role of ARIA: a row of a grid is a row as well.
  const gridRow = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="row" id="gizmo-1-conversation-list">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const gridRowAnswer = project(gridRow, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(gridRowAnswer.state, "unknown", JSON.stringify(gridRowAnswer));

  // And the same, empty: a row that holds nothing says nothing about what
  // the project holds.
  const gridRowEmpty = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="row" id="gizmo-1-conversation-list"></div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const gridRowEmptyAnswer = project(gridRowEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(gridRowEmptyAnswer.state, "unknown", JSON.stringify(gridRowEmptyAnswer));

  // The same, empty: a row that holds nothing is still a row, and says
  // nothing about what the project holds.
  const rowItemEmpty = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="listitem" id="gizmo-1-conversation-list"></div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const rowItemEmptyAnswer = project(rowItemEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(rowItemEmptyAnswer.state, "unknown", JSON.stringify(rowItemEmptyAnswer));

  // The project "Work" is not the project "Work Archive": a name that
  // HOLDS the name of the project is not the name of the project, and a
  // collection of the other one says nothing about this one (review, round
  // fourteen).
  const archive = page(
    `<main><section id="Work-Archive-conversations" data-project-id="gizmo-2">
      <a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const archiveAnswer = project(archive, {
    step: "member",
    name: "Work",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(archiveAnswer.state, "unknown", JSON.stringify(archiveAnswer));

  // The same, empty: the list of the other project, rendered and empty, is
  // not the list of this one.
  const archiveEmpty = page(
    `<main><section id="Work-Archive-conversations" data-project-id="gizmo-2"></section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const archiveEmptyAnswer = project(archiveEmpty, {
    step: "member",
    name: "Work",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(archiveEmptyAnswer.state, "unknown", JSON.stringify(archiveEmptyAnswer));

  // The same, with no identity at all: the NAME is what says it, and a
  // name that holds the name of the project is not the name of the
  // project.
  const archiveOnly = page(
    `<main><section id="Work-Archive-conversations">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const archiveOnlyAnswer = project(archiveOnly, {
    step: "member",
    name: "Work",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(archiveOnlyAnswer.state, "unknown", JSON.stringify(archiveOnlyAnswer));

  // And a container that carries the identity of ANOTHER project is not
  // ours, even when its name is exactly the name of ours.
  const namesake = page(
    `<main><section id="Work-conversations" data-project-id="gizmo-2">
      <a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const namesakeAnswer = project(namesake, {
    step: "member",
    name: "Work",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(namesakeAnswer.state, "unknown", JSON.stringify(namesakeAnswer));

  // A container that carries the identity of ANOTHER project and a link to
  // a conversation of OURS: the link says that the conversation is here, and
  // the identity says that this is not our project. The identity wins: the
  // page has not shown us OUR list (review, round fourteen).
  const foreignNamesake = page(
    `<main><section id="Work-conversations" data-project-id="gizmo-2">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const foreignNamesakeAnswer = project(foreignNamesake, {
    step: "member",
    name: "Work",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(foreignNamesakeAnswer.state, "unknown", JSON.stringify(foreignNamesakeAnswer));

  // And the id of a collection of somebody ELSE says nothing about this
  // project: the ownership is still required.
  const foreign = page(
    `<main><section id="other-project-conversations">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const foreignAnswer = project(foreign, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(foreignAnswer.state, "unknown", JSON.stringify(foreignAnswer));
});

test("filing: an entry in the collection of the project is not the membership of the conversation", () => {
  // ONE rendering of the collection holds the conversation. The entry may
  // be a leftover of an earlier render, and a leftover looks exactly like
  // a current entry: the page cannot tell the two apart, so it says
  // unknown -- and an unknown never moves a conversation (review, round
  // nineteen).
  const once = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inOne = project(once, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inOne.state, "unknown", JSON.stringify(inOne));

  // TWO renderings that hold the same entry in the same place are NOT two
  // witnesses: the page may keep ONE state and paint it twice, and the DOM
  // cannot tell two paintings of one state from two states. So the entry
  // that sits in both is still only an entry of a collection, and an entry
  // of a collection is not the membership of a conversation (review, round
  // twenty).
  const twiceRendered = page(
    `<main>${twice(`<a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const corroborated = project(twiceRendered, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(corroborated.state, "unknown", JSON.stringify(corroborated));

  // The collection has rendered and does NOT hold the conversation: the
  // project holds no such conversation, and the conversation is somewhere
  // else. That answer survives: the collection is the list of the project,
  // and what it does not hold it does not hold.
  const without = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const notInIt = project(without, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(notInIt.state, "not_member", JSON.stringify(notInIt));

  // An entry that puts the conversation under ANOTHER project contradicts
  // the collection it sits in: the page says nothing about where the
  // conversation lives, and nothing is not a not_member.
  const elsewhere = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a href="/g/gizmo-2/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const contradicted = project(elsewhere, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(contradicted.state, "unknown", JSON.stringify(contradicted));

  // The page that IS the conversation in the project says so on its own,
  // without a collection: the URL is the statement, and it is not a
  // leftover of an earlier render.
  const onIt = page(
    `<main><div data-project-id="gizmo-1" aria-label="chatgpt-use conversations">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/c/" + CHAT_CONVO,
  );
  const itsOwnPlace = project(onIt, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(itsOwnPlace.state, "member", JSON.stringify(itsOwnPlace));
});

test("filing: two containers of one stale entry do not prove membership", () => {
  // Two containers that hold the SAME stale entry -- the leftover of an
  // earlier render -- are not two witnesses. The page may keep ONE state
  // and paint it twice, and the DOM cannot tell two renderings of one
  // state from two states. A membership that rests on the NUMBER of
  // containers is not a membership at all: when the independence of the
  // snapshots cannot be established, the answer is unknown (review, round
  // twenty).
  const stale = page(
    `<main>${twice(`<a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inBoth = project(stale, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inBoth.state, "unknown", JSON.stringify(inBoth));

  // The same two containers without the conversation in them: the page
  // shows TWO lists, and the DOM cannot say which of them is THE list of
  // the project. A negative answer needs that proof -- the list has to be
  // this project's list, and it has to have rendered -- so the answer is
  // unknown as well.
  const others = page(
    `<main>${twice(`<a href="/g/gizmo-1/c/aaaaaaaa-1111-2222-3333-444444444444">Another</a>`)}</main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const inNeither = project(others, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(inNeither.state, "unknown", JSON.stringify(inNeither));
});

test("filing: contradictory evidence says nothing at all", () => {
  // A container that says it is OURS in one attribute and ANOTHER project
  // in another says nothing that can be trusted: the other identity is
  // the veto (review, round fifteen).
  const conflicting = page(
    `<main><section aria-label="chatgpt-use conversations"
        data-project-id="gizmo-1" data-gizmo-id="gizmo-2">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const conflictingAnswer = project(conflicting, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(conflictingAnswer.state, "unknown", JSON.stringify(conflictingAnswer));

  // The same, empty: a list that belongs to nobody in particular says
  // nothing about what this project holds.
  const conflictingEmpty = page(
    `<main><section aria-label="chatgpt-use conversations"
        data-project-id="gizmo-1" data-gizmo-id="gizmo-2"></section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const conflictingEmptyAnswer = project(conflictingEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(conflictingEmptyAnswer.state, "unknown", JSON.stringify(conflictingEmptyAnswer));

  // A ROWHEADER is a row of a table, not the list of the conversations: a
  // row is never a collection, however its id reads (review, round
  // fifteen).
  const rowHeader = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="rowheader" id="gizmo-1-conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const rowHeaderAnswer = project(rowHeader, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(rowHeaderAnswer.state, "unknown", JSON.stringify(rowHeaderAnswer));

  // The same, empty: an empty row is still a row.
  const rowHeaderEmpty = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="rowheader" id="gizmo-1-conversations"></div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const rowHeaderEmptyAnswer = project(rowHeaderEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(rowHeaderEmptyAnswer.state, "unknown", JSON.stringify(rowHeaderEmptyAnswer));

  // A COLUMNHEADER is a row as well.
  const columnHeader = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="columnheader" id="gizmo-1-conversations">
        <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
      </div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const columnHeaderAnswer = project(columnHeader, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(columnHeaderAnswer.state, "unknown", JSON.stringify(columnHeaderAnswer));

  // The same, empty.
  const columnHeaderEmpty = page(
    `<main><div data-gizmo-id="gizmo-1" aria-label="chatgpt-use">
      <div role="columnheader" id="gizmo-1-conversations"></div>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const columnHeaderEmptyAnswer = project(columnHeaderEmpty, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });;
  assert.equal(columnHeaderEmptyAnswer.state, "unknown", JSON.stringify(columnHeaderEmptyAnswer));

  // The list of the project, rendered and empty: a hidden template is not
  // a conversation the page shows, so the list really is empty and the
  // conversation is somewhere else (review, round fifteen).
  const hiddenTemplate = page(
    `<main><div aria-label="chatgpt-use conversations">
      <a hidden href="/g/gizmo-1/c/template">Template</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const hiddenTemplateAnswer = project(hiddenTemplate, {
    step: "member",
    name: "chatgpt-use",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(hiddenTemplateAnswer.state, "not_member", JSON.stringify(hiddenTemplateAnswer));
});

test("filing: a name that is not a collection is not a list", () => {
  // A block called 'conversation details' is one conversation and its
  // details -- not the list of the conversations of the project. The
  // page says nothing about what the project holds.
  const details = page(
    `<main><div aria-label="Conversation details">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const detailAnswer = project(details, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(detailAnswer.state, "unknown", JSON.stringify(detailAnswer));

  // The same name on a block that holds nothing says nothing either: it is
  // not the list of the conversations of the project.
  const emptyDetails = page(
    `<main><div aria-label="Conversation details"></div></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const emptyDetailAnswer = project(emptyDetails, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(emptyDetailAnswer.state, "unknown", JSON.stringify(emptyDetailAnswer));
});

test("filing: an empty list the page marks is not the list of the project", () => {
  // The page marks the container as a list, there is exactly one of them,
  // and it holds nothing -- but a list the page merely MARKS says nothing
  // about what it holds: it may be a list of something else, or a block of
  // the page that has not filled yet. The project may have shown no list
  // at all, so the page says unknown.
  const empty = page(
    `<main><ul></ul></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const emptyAnswer = project(empty, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(emptyAnswer.state, "unknown", JSON.stringify(emptyAnswer));

  // The same list, buried in a block of the page: it says just as little.
  const buried = page(
    `<main><section><ul></ul></section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const buriedAnswer = project(buried, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(buriedAnswer.state, "unknown", JSON.stringify(buriedAnswer));

  // The page is the project, its own list has not rendered, and the only
  // empty list on it belongs to somebody else: the sidebar lists the
  // conversations of every project, and an unrelated block of the page
  // holds a list of its own. Neither is the list of THIS project.
  const withSidebar = page(
    `<nav><div aria-label="Conversations">
      <a href="/c/99999999-8888-7777-6666-555555555555">another chat</a>
    </div></nav>
    <main><section><ul></ul></section></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const withSidebarAnswer = project(withSidebar, {
    step: "member",
    convo: CHAT_CONVO,
    gizmo: "gizmo-1",
  });
  assert.equal(withSidebarAnswer.state, "unknown", JSON.stringify(withSidebarAnswer));

  // Two empty lists do not say which one is the list of the project.
  const two = page(
    `<main><ul></ul><ol></ol></main>`,
    "https://chatgpt.com/g/gizmo-1/project",
  );
  const twoAnswer = project(two, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(twoAnswer.state, "unknown", JSON.stringify(twoAnswer));
});

test("filing: a stale sidebar link is not a membership", () => {
  // The Move never happened: the page stayed on the conversation, and the
  // sidebar still links it into the project it was in before. A link is
  // not a place: the page has to be about the project as well.
  const run = page(`<nav><div class="row">
      <a href="/g/gizmo-1/c/${CHAT_CONVO}">The chat</a>
    </div></nav>`);
  const member = project(run, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(member.state, "unknown", JSON.stringify(member));
});

test("filing: a stale link is not evidence of a move", () => {
  // The move failed: the page stayed where it was, and the sidebar still
  // lists the conversation on its own. A link the app left behind is not
  // proof that the conversation is in the project.
  const run = page(`<nav><div class="row"><a href="/c/${CHAT_CONVO}">The chat</a></div></nav>
    <footer><a href="/g/gizmo-1/c/${CHAT_CONVO}">an old link</a></footer>
    <div hidden><a href="/g/gizmo-1/c/${CHAT_CONVO}">another old link</a></div>`);
  const answer = project(run, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(answer.state, "unknown", JSON.stringify(answer));
});

test("project lookup: a list that has not rendered is not an empty list", () => {
  const run = page(`<nav><input placeholder="Search chats"/></nav>`);
  const answer = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(answer.ok, false);
  assert.equal(answer.ready, false, "the sidebar has not rendered yet");
});

test("project lookup: a rendered and empty list is evidence", () => {
  const run = page(`<nav><button aria-label="New project">+</button></nav>`);
  const answer = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(answer.ok, false);
  assert.equal(answer.ready, true, JSON.stringify(answer));
});

test("project lookup: a project link outside the list is not a project", () => {
  const run = page(`<nav><a href="/g/aaa/project">chatgpt-use</a></nav>
    <main><a href="/g/bbb/project">chatgpt-use DEV</a></main>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use DEV"});
  assert.equal(found.ok, false, JSON.stringify(found));
  assert.equal(found.count, 0, "the list holds only the project it links to");
});

test("project lookup: two containers that hold projects do not say which one is the list", () => {
  const run = page(`<nav><a href="/g/aaa/project">chatgpt-use</a></nav>
    <aside><a href="/g/bbb/project">chatgpt-use</a></aside>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(found.ok, false, JSON.stringify(found));
  assert.equal(found.count, 0, "no list was found, so the name is not evidence");
  assert.equal(found.ready, false);
});

test("project lookup: a navigation area that holds no project is not the list", () => {
  const run = page(`<nav><input placeholder="Search chats"/></nav>
    <main><a href="/g/aaa/project">chatgpt-use</a></main>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(found.ok, false, JSON.stringify(found));
  assert.equal(found.ready, false, "the navigation area holds no project list");
});

test("project lookup: the container that holds the projects is the list", () => {
  const run = page(`<nav><button aria-label="New project">+</button>
      <a href="/g/aaa/project">chatgpt-use</a></nav>`);
  const found = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(found.ok, true, JSON.stringify(found));
  assert.equal(found.id, "aaa");
  assert.equal(found.ready, true);
});

test("a membership that cannot be seen is not a membership", () => {
  const run = page(`<main>a plain chat</main>`);
  const member = project(run, {step: "member", name: "chatgpt-use", convo: "c-1", gizmo: "gizmo-9"});
  assert.equal(member.ok, true);
  assert.equal(member.state, "unknown", JSON.stringify(member));
});


// -- the visible chat title (issue #71) ------------------------------------
//
// The title is renamed through the page's own controls: the conversation's
// menu, its rename entry, the name field that entry opens — and the
// read-back that says whether the page really shows the new title.

const chatTitle = (run, cfg) => {
  run.window.__cguTitle = Object.assign({convo: CHAT_CONVO}, cfg);
  return run("chat_title");
};

// The sidebar row of the conversation, the menu that opens its own entries,
// and the rename that entry starts: the row's title becomes a field, and the
// Enter in that field puts the new title back.
const titledChat = () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem">Rename</button></div>`);
  const row = run.doc.querySelector(".row");
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    row.innerHTML = '<input value="Old title"/>';
    run.doc.querySelector("input").addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const value = run.doc.querySelector("input").value;
      row.innerHTML = `<a href="/c/${CHAT_CONVO}">${value}</a>`;
    });
  });
  return run;
};

// The browser pressing Enter on the focused field: the page's own key
// handler saves the title. The port never fakes this -- it asks the
// browser for it -- so the fixture does the same.
const pressEnter = (run) => {
  const field = run.doc.activeElement;
  field.dispatchEvent(new run.window.KeyboardEvent("keydown", {key: "Enter", bubbles: true}));
};

test("the rename goes through the page's own controls, and the title is read back", () => {
  const run = titledChat();
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, true, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "#3373");
  const commit = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(commit.ok, true, JSON.stringify(commit));
  assert.equal(commit.enter, true, "the row has no save control: the Enter saves it");
  pressEnter(run);
  const read = chatTitle(run, {step: "read", title: "#3373"});
  assert.equal(read.ok, true, JSON.stringify(read));
  assert.equal(read.title, "#3373");
});

test("a rename dialog with its own save control is saved by that control", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-dialog">Rename</button></div>
    <div role="dialog" id="rename-dialog" hidden><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    run.doc.querySelector('[role="dialog"]').removeAttribute("hidden");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373"}).ok, true);
  const commit = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(commit.ok, true, JSON.stringify(commit));
  assert.equal(commit.enter, false, "the dialog has a save control of its own");
});

test("a rename that cannot be done is reported, not worked around", () => {
  const run = page(`<nav><a href="/c/${CHAT_CONVO}">Old title</a></nav>`);
  const noMenu = chatTitle(run, {step: "menu"});
  assert.equal(noMenu.ok, false);
  assert.ok(noMenu.error);
  const noEntry = chatTitle(run, {step: "rename"});
  assert.equal(noEntry.ok, false);
  assert.ok(noEntry.error);
});

test("the sidebar's search box is never taken for the title field", () => {
  const run = page(`<nav><input placeholder="Search chats"/><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More">…</button>
    </div></nav>`);
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  // The search box is untouched: it was not taken for the title field.
  assert.equal(run.doc.querySelector("input").value, "");
});

test("the title that is read back is the one the page shows", () => {
  const run = page(`<nav><div class="row"><a href="/c/${CHAT_CONVO}">Old title</a></div></nav>`);
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, true, JSON.stringify(read));
  assert.equal(read.title, "Old title");
});


// -- the adversarial cases -------------------------------------------------
//
// Every case here is a page that LOOKS like the thing the operation needs,
// and is not: an id that only starts with the right one, a link in the
// wrong place, two of everything, a control the page has hidden. The
// operation must fail closed on each of them -- and it must fail without
// touching the wrong thing.

test("a conversation whose id only starts with this one is another conversation", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}9">The other chat</a>
      <button aria-label="More">…</button>
    </div></nav>`);
  const menu = chatTitle(run, {step: "menu"});
  assert.equal(menu.ok, false, JSON.stringify(menu));
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, false, "the other chat's title is not this one's");
});

test("a conversation link outside the sidebar is not the conversation's entry", () => {
  const run = page(`<main><a href="/c/${CHAT_CONVO}">Not the sidebar</a>
    <h1>The chat</h1></main>`);
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, true, JSON.stringify(read));
  assert.equal(read.title, "The chat", "the link outside the sidebar is not the title");
  const menu = chatTitle(run, {step: "menu"});
  assert.equal(menu.ok, false, "there is no sidebar entry to open a menu for");
});

test("a link to another site is not a conversation of this one", () => {
  const run = page(`<nav><a href="https://example.com/c/${CHAT_CONVO}">Old title</a></nav>`);
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, false, JSON.stringify(read));
});

test("two sidebar entries for one conversation are ambiguous, and neither is used", () => {
  const run = page(`<nav>
      <div class="row"><a href="/c/${CHAT_CONVO}">Old title</a>
        <button aria-label="More">…</button></div>
      <div class="row"><a href="/c/${CHAT_CONVO}">Old title</a>
        <button aria-label="More">…</button></div>
    </nav>`);
  const menu = chatTitle(run, {step: "menu"});
  assert.equal(menu.ok, false, JSON.stringify(menu));
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, false, JSON.stringify(read));
});

test("a heading of another chat is not the title of this conversation", () => {
  const run = page(`<h1>#3373</h1>`, "https://chatgpt.com/c/aaaaaaaa-1111-2222-3333-444444444444");
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, false, JSON.stringify(read));
});

test("the heading of the conversation's own page is its title", () => {
  const run = page(`<h1>#3373</h1>`);
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, true, JSON.stringify(read));
  assert.equal(read.title, "#3373");
});

test("two headings are ambiguous, and neither of them is the title", () => {
  const run = page(`<h1>#3373</h1><h1>Another</h1>`);
  const read = chatTitle(run, {step: "read"});
  assert.equal(read.ok, false, JSON.stringify(read));
});

test("a control the page hides is not a control", () => {
  for (const hide of ["visibility:hidden", "display:none"]) {
    const run = page(`<nav><div class="row">
        <a href="/c/${CHAT_CONVO}" style="${hide}">Old title</a>
        <button aria-label="More">…</button>
      </div></nav>`);
    const read = chatTitle(run, {step: "read"});
    assert.equal(read.ok, false, hide);
    const menu = chatTitle(run, {step: "menu"});
    assert.equal(menu.ok, false, hide + ": a hidden entry has no menu of its own");
  }
});

test("a conversation under aria-hidden or inert is not the conversation's entry", () => {
  for (const attr of ["aria-hidden=\"true\"", "inert"]) {
    const run = page(`<nav><div class="row" ${attr}>
        <a href="/c/${CHAT_CONVO}">Old title</a>
        <button aria-label="More">…</button>
      </div></nav>`);
    const read = chatTitle(run, {step: "read"});
    assert.equal(read.ok, false, attr);
    const menu = chatTitle(run, {step: "menu"});
    assert.equal(menu.ok, false, attr);
  }
});

test("a menu control inside an inert subtree is never pressed", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <span inert><button aria-label="More">…</button></span>
    </div></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => clicks++);
  const menu = chatTitle(run, {step: "menu"});
  assert.equal(menu.ok, false, JSON.stringify(menu));
  assert.equal(clicks, 0, "an inert control is not pressed");
});

test("two open dialogs with a name field are ambiguous, and nothing is typed", () => {
  const run = page(`<div role="dialog"><input placeholder="Name"/><button>Create</button></div>
    <div role="dialog"><input placeholder="Name"/><button>Create</button></div>`);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  for (const input of run.doc.querySelectorAll("input")) assert.equal(input.value, "");
});

test("two entries that offer to rename the chat are ambiguous, and neither is used", () => {
  const run = page(`<div role="menu"><button role="menuitem">Rename</button>
    <button role="menuitem">Rename</button></div>`);
  let clicks = 0;
  for (const button of run.doc.querySelectorAll('[role="menuitem"]')) {
    button.addEventListener("click", () => clicks++);
  }
  const answer = chatTitle(run, {step: "rename"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(clicks, 0, "neither entry was clicked");
});

test("a title field in another dialog makes the rename ambiguous, and nothing is typed", () => {
  const run = page(`<div role="dialog"><input placeholder="Title"/><button>Save</button></div>
    <div role="dialog"><input placeholder="Name"/><button>Save</button></div>`);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  for (const input of run.doc.querySelectorAll("input")) assert.equal(input.value, "");
});

test("the save control of another dialog is never clicked", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-dialog">Rename</button></div>
    <div role="dialog" id="rename-dialog" hidden><input placeholder="Title"/><button>Save</button></div>
    <div role="dialog"><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    run.doc.querySelectorAll('[role="dialog"]')[0].removeAttribute("hidden");
  });
  let other = 0;
  run.doc.querySelectorAll('[role="dialog"]')[1].querySelector("button")
    .addEventListener("click", () => other++);
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373"}).ok, true);
  const answer = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(answer.ok, true, JSON.stringify(answer));
  assert.equal(other, 0, "the other dialog's Save was not clicked");
});

test("a menu that was already open is not the conversation's menu", () => {
  // Somebody else's menu is on the page: it is not ours, and it must
  // not be touched.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu"><button role="menuitem">Rename</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {});
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  let clicks = 0;
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => clicks++);
  const rename = chatTitle(run, {step: "rename"});
  assert.equal(rename.ok, false, JSON.stringify(rename));
  assert.equal(clicks, 0, "a menu somebody else left open is not ours to click");
});

test("a title field in a dialog that is not ours is never typed into", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem">Rename</button></div>
    <div role="dialog"><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "", "the other dialog's field was untouched");
});

test("a name field in a dialog that is not ours is never typed into", () => {
  const run = page(`<nav><button aria-label="New project">+</button></nav>
    <div role="dialog"><input placeholder="Name"/><button>Create</button></div>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {});
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "", "the other dialog's field was untouched");
});

test("two dialogs that opened after the rename are ambiguous, and nothing is typed", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-a rename-b">Rename</button></div>
    <div role="dialog" id="rename-a" hidden><input placeholder="Title"/><button>Save</button></div>
    <div role="dialog" id="rename-b" hidden><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    for (const dialog of run.doc.querySelectorAll('[role="dialog"]')) {
      dialog.removeAttribute("hidden");
    }
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  for (const input of run.doc.querySelectorAll("input")) assert.equal(input.value, "");
});

test("the dialog the rename opened is the one that is used", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-dialog">Rename</button></div>
    <div role="dialog" id="rename-dialog" hidden><input placeholder="Title"/><button>Save</button></div>
    <div role="dialog"><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    run.doc.querySelector("#rename-dialog").removeAttribute("hidden");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, true, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("#rename-dialog input").value, "#3373");
  assert.equal(run.doc.querySelectorAll('[role="dialog"]')[1].querySelector("input").value, "");
});

test("a create the list does not show yet is not a created project", () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
  });
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  assert.equal(project(run, {step: "name_field", name: "chatgpt-use"}).ok, true);
  assert.equal(project(run, {step: "confirm", name: "chatgpt-use"}).ok, true);
  // The list has not caught up: the project is not on the page yet, so the
  // create is not a created project.
  const stale = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(stale.ok, false, JSON.stringify(stale));
  assert.equal(stale.ready, true, "the list is rendered, and it does not hold the name");
});

test("a step that has touched nothing says so, so it can be asked again", () => {
  const run = page(`<nav></nav>`);
  const menu = chatTitle(run, {step: "menu"});
  assert.equal(menu.ok, false);
  assert.equal(menu.wait, true, "nothing was clicked, so asking again is safe");
});


test("filing: the membership is proved by the breadcrumb, not by a link in the chat", () => {
  // A link to the project in a message is not a place: the message may
  // simply mention it, and the conversation is somewhere else.
  const mentioned = page(`<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>
    <main><div data-message-author-role="user">
      <a href="/g/gizmo-1/project">chatgpt-use</a>
    </div></main>`);
  const inMessage = project(mentioned, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(inMessage.state, "unknown", JSON.stringify(inMessage));

  // A link in an arbitrary block of the page is not a place either.
  const block = page(`<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>
    <main><div class="block"><a href="/g/gizmo-1/project">chatgpt-use</a></div></main>`);
  const inBlock = project(block, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(inBlock.state, "unknown", JSON.stringify(inBlock));

  // The breadcrumb of the conversation's own page is the place.
  const crumb = page(`<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>
    <nav aria-label="Breadcrumb"><a href="/g/gizmo-1/project">chatgpt-use</a></nav>`);
  const breadcrumb = project(crumb, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(breadcrumb.state, "member", JSON.stringify(breadcrumb));

  // A breadcrumb of another project is not this one.
  const other = page(`<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>
    <nav aria-label="Breadcrumb"><a href="/g/gizmo-2/project">other</a></nav>`);
  const elsewhere = project(other, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(elsewhere.state, "not_member", JSON.stringify(elsewhere));

  // No breadcrumb at all: nothing says where the conversation lives.
  const bare = page(`<nav><a href="/c/${CHAT_CONVO}">The chat</a></nav>`);
  const none = project(bare, {step: "member", convo: CHAT_CONVO, gizmo: "gizmo-1"});
  assert.equal(none.state, "unknown", JSON.stringify(none));
});

test("a popup that appeared after the click is not ours without a DOM link", () => {
  // Somebody else's dialog opens at the same moment: the control says
  // nothing about it, and it does not sit in the control's own row. It
  // is the only popup on the page, and it is still not ours.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More">…</button>
    </div></nav>
    <div role="dialog" hidden><button role="menuitem">Rename</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="dialog"]').removeAttribute("hidden");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  let clicks = 0;
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => clicks++);
  const rename = chatTitle(run, {step: "rename"});
  assert.equal(rename.ok, false, JSON.stringify(rename));
  assert.equal(clicks, 0, "a popup the DOM does not tie to the click is not ours");
});

test("the popup the DOM ties to the click is used, and the other one is not", () => {
  // Two popups open at once: the one the control names, and somebody
  // else's. Only the named one is ours.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem">Rename</button></div>
    <div role="dialog" hidden><button role="menuitem">Rename</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    for (const popup of run.doc.querySelectorAll('[role="menu"], [role="dialog"]')) {
      popup.removeAttribute("hidden");
    }
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  let ours = 0;
  let theirs = 0;
  run.doc.querySelector('[role="menu"] [role="menuitem"]').addEventListener("click", () => ours++);
  run.doc.querySelector('[role="dialog"] [role="menuitem"]')
    .addEventListener("click", () => theirs++);
  const rename = chatTitle(run, {step: "rename"});
  assert.equal(rename.ok, true, JSON.stringify(rename));
  assert.equal(ours, 1, "the menu the control names was used");
  assert.equal(theirs, 0, "the other popup was not touched");
});

test("two popups the DOM ties to the click are ambiguous, and neither is used", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" aria-controls="menu-a menu-b">…</button>
    </div></nav>
    <div role="menu" id="menu-a" hidden><button role="menuitem">Rename</button></div>
    <div role="menu" id="menu-b" hidden><button role="menuitem">Rename</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    for (const menu of run.doc.querySelectorAll('[role="menu"]')) menu.removeAttribute("hidden");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  let clicks = 0;
  for (const item of run.doc.querySelectorAll('[role="menuitem"]')) {
    item.addEventListener("click", () => clicks++);
  }
  const rename = chatTitle(run, {step: "rename"});
  assert.equal(rename.ok, false, JSON.stringify(rename));
  assert.equal(clicks, 0, "neither menu was used");
});

test("a dialog that appeared after the rename, but is not the rename's, is never typed into", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem">Rename</button></div>
    <div role="dialog" hidden><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector('[role="menu"]').setAttribute("hidden", "");
    run.doc.querySelector('[role="dialog"]').removeAttribute("hidden");
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "", "the other dialog's field was untouched");
});

test("a page that clears the name is not the name that was asked for", () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
    run.doc.querySelector("input").addEventListener("input", () => {
      run.doc.querySelector("input").value = "";
    });
  });
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "", "the page's own handler cleared the name");
});

test("a page that rewrites the name is not the name that was asked for", () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
    run.doc.querySelector("input").addEventListener("input", () => {
      run.doc.querySelector("input").value = "chatgpt-use DEV";
    });
  });
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "chatgpt-use DEV");
});

test("a name field that is gone after the value was set is not a name", () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
    run.doc.querySelector("input").addEventListener("input", () => {
      run.doc.querySelector("input").remove();
    });
  });
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use"}).ok, true);
  const filled = project(run, {step: "name_field", name: "chatgpt-use"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
});

test("a page that rewrites the title is not the title that was asked for", () => {
  const run = titledChat();
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  run.doc.querySelector("input").addEventListener("input", () => {
    run.doc.querySelector("input").value = "#9999";
  });
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
  assert.equal(run.doc.querySelector("input").value, "#9999");
});

test("a title field that is gone after the value was set is not a title", () => {
  const run = titledChat();
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  run.doc.querySelector("input").addEventListener("input", () => {
    run.doc.querySelector("input").remove();
  });
  const filled = chatTitle(run, {step: "set", title: "#3373"});
  assert.equal(filled.ok, false, JSON.stringify(filled));
});

test("a sidebar-level More button is not the conversation's menu", () => {
  // One conversation in the sidebar, and a "More" button of the
  // sidebar's own. The button is not in the conversation's row, so it
  // is not the conversation's menu -- and the conversation has no menu
  // of its own, which is what the step has to say.
  const run = page(`<nav>
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More">…</button>
    </nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => clicks++);
  const answer = chatTitle(run, {step: "menu"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(clicks, 0, "the sidebar's own button was not pressed");
});

test("a control that does not take pointer events is not pressed", () => {
  // The page has taken the control out of the user's reach: it cannot
  // be pressed, so it is not pressed.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" style="pointer-events: none">…</button>
    </div></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => clicks++);
  const answer = chatTitle(run, {step: "menu"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(clicks, 0, "a control that takes no pointer events is not pressed");
});

test("the Enter is pressed in the field the rename opened", () => {
  const run = titledChat();
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373"}).ok, true);
  const commit = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(commit.enter, true, "the row has no save control: the Enter saves it");
  assert.ok(commit.selector, "the commit names the control the Enter goes to");
  const field = run.doc.querySelector(commit.selector);
  assert.ok(field, "the control the Enter goes to is on the page");
  assert.equal(field.tagName, "INPUT", "the Enter goes to the field, not to the page");
});

test("a save control of another dialog is not the rename's save control", () => {
  // The rename's own dialog has no save control, and another dialog on
  // the page has one. That button belongs to the other dialog: it is
  // not in the scope that proves the ownership of a control, so it is
  // not pressed, and the Enter saves the rename.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-dialog">Rename</button></div>
    <div role="dialog" id="rename-dialog" hidden><input placeholder="Title"/></div>
    <div role="dialog" id="other-dialog"><input placeholder="Note"/><button>Save</button></div>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").setAttribute("hidden", "");
    run.doc.querySelector("#rename-dialog").removeAttribute("hidden");
  });
  run.doc.querySelector("#other-dialog button").addEventListener("click", () => {
    clicks += 1;
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373"}).ok, true);
  const commit = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(commit.enter, true, "the rename's own dialog has no save control");
  assert.equal(clicks, 0, "the other dialog's save control was not pressed");
});

test("a save control in a plain div is not proved to be the rename's", () => {
  // The field sits in a plain div, and a Save button sits beside it. A
  // div is no proof that the button belongs to this rename: the scope
  // has to be the dialog or the form the field is in. So the Enter saves
  // it, and the button is not pressed.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem">Rename</button></div>`);
  let clicks = 0;
  const row = run.doc.querySelector(".row");
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").setAttribute("hidden", "");
    row.innerHTML = '<input value="Old title"/><button>Save</button>';
    row.querySelector("button").addEventListener("click", () => {
      clicks += 1;
    });
  });
  assert.equal(chatTitle(run, {step: "menu"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373"}).ok, true);
  const commit = chatTitle(run, {step: "commit", title: "#3373"});
  assert.equal(commit.enter, true, "a plain div proves nothing about the button");
  assert.equal(clicks, 0, "the save control was not pressed");
});

// -- the kinds of an answer -------------------------------------------------
//
// A step that did not find its control says WHICH of the four problems it
// was: a control that is not there, a control that is not the only one, a
// control whose owner the page does not prove, and a control that cannot
// be pressed. A caller that cannot tell them apart reads a control that
// cannot be pressed as a control that is missing -- and waits for
// something that will never come.

test("a control that cannot be pressed is not a missing control", () => {
  // The control is there, and it cannot be pressed. That is a different
  // answer from "the page has no control", and the kind says which.
  const run = page(`<nav><button aria-label="New project" disabled>+</button></nav>`);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(answer.kind, "not_actionable", JSON.stringify(answer));
});

test("a control that is not there says so", () => {
  const run = page(`<nav><a href="/g/aaa/project">chatgpt-use</a></nav>`);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(answer.kind, "not_found", JSON.stringify(answer));
});

test("two projects with one name say that they are ambiguous", () => {
  const run = page(`<nav><a href="/g/a/project">chatgpt-use</a><a href="/g/b/project">chatgpt-use</a></nav>`);
  const answer = project(run, {step: "lookup", name: "chatgpt-use"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(answer.kind, "ambiguous", JSON.stringify(answer));
});

test("a menu that cannot be tied to its row says whose it is not", () => {
  const run = page(`<nav>
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More">…</button>
    </nav>`);
  const answer = chatTitle(run, {step: "menu"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(answer.kind, "ownership_unproven", JSON.stringify(answer));
});

test("the evidence says what was found, whose it is and why", () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More">…</button>
    </div></nav>`);
  // The first answer is the one that hands a control over. The harness
  // plays the browser after that, so it is read here, before the press.
  run.window.__cguTitle = {convo: CHAT_CONVO, step: "menu"};
  const answer = JSON.parse(run.window.eval(probe("chat_title")));
  assert.ok(answer.act, "the step hands the control over: " + JSON.stringify(answer));
  assert.equal(answer.evidence.found, true, JSON.stringify(answer.evidence));
  assert.equal(answer.evidence.unique, true, JSON.stringify(answer.evidence));
  assert.ok(answer.evidence.owner, "the evidence names the owner");
  assert.ok(answer.evidence.why, "the evidence says why it is trustworthy");
  assert.equal(answer.evidence.selector, answer.act.selector);
});

// A conversation whose row keeps its own controls, so that a second
// rename can happen in the same tab.
const renamableChat = () => {
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">Old title</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden><button role="menuitem" aria-controls="rename-dialog">Rename</button></div>
    <div role="dialog" id="rename-dialog" hidden><input placeholder="Title"/><button>Save</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").removeAttribute("hidden");
  });
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => {
    run.doc.querySelector("#chat-menu").setAttribute("hidden", "");
    run.doc.querySelector("#rename-dialog").removeAttribute("hidden");
  });
  run.doc.querySelector("#rename-dialog button").addEventListener("click", () => {
    const value = run.doc.querySelector("#rename-dialog input").value;
    run.doc.querySelector(".row a").textContent = value;
    run.doc.querySelector("#rename-dialog").setAttribute("hidden", "");
  });
  return run;
};

// The page's own new-project control, and the dialog it opens. The
// dialog goes away when the project is made, the way a real one does.
const projectPage = () => {
  const run = page(`<nav><button aria-label="New project" aria-controls="new-project">+</button></nav>`);
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => {
    run.doc.body.insertAdjacentHTML("beforeend",
      '<div role="dialog" id="new-project"><input placeholder="Name"/><button>Create</button></div>');
  });
  run.doc.addEventListener("click", (event) => {
    if (event.target.textContent !== "Create") return;
    run.doc.querySelector("#new-project").remove();
    run.doc.querySelector("nav").insertAdjacentHTML(
      "beforeend", '<a href="/g/new1/project">chatgpt-use</a>');
  });
  return run;
};

// -- the state of one operation -----------------------------------------
//
// Every step is a separate script, so what one step learns has to live on
// the page to be of use to the next one. That state belongs to ONE
// operation: a second rename in the same tab starts from nothing, and one
// operation's cleanup does not take another one's state with it.
//
// The operation's id is baked into the script, so the page can tell the
// operations apart -- and so can these fixtures, which drive them with
// the id in the configuration.

test("the state of one rename is not the state of the next", () => {
  const run = renamableChat();
  // The first rename, in its own operation.
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "set", title: "#3373", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "commit", title: "#3373", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "cleanup", op: "op1"}).ok, true);
  // The second rename asks for the menu of its own: the first rename's
  // press is not the second rename's.
  run.window.__cguTitle = {convo: CHAT_CONVO, step: "menu", op: "op2"};
  const answer = JSON.parse(run.window.eval(probe("chat_title")));
  assert.ok(answer.act, "the second rename asks for its own menu: " + JSON.stringify(answer));
  assert.equal(answer.evidence.found, true, JSON.stringify(answer.evidence));
});

test("the state of one project workflow is not the state of the next", () => {
  const run = projectPage();
  assert.equal(project(run, {step: "open_new", name: "chatgpt-use", op: "op1"}).ok, true);
  assert.equal(project(run, {step: "name_field", name: "chatgpt-use", op: "op1"}).ok, true);
  assert.equal(project(run, {step: "confirm", name: "chatgpt-use", op: "op1"}).ok, true);
  assert.equal(project(run, {step: "cleanup", op: "op1"}).ok, true);
  // The second workflow asks for the control of its own.
  run.window.__cguProject = {step: "open_new", name: "chatgpt-use", op: "op2"};
  const answer = JSON.parse(run.window.eval(probe("project_ui")));
  assert.ok(answer.act, "the second workflow asks for its own control: " + JSON.stringify(answer));
});

test("a workflow that failed after the menu was opened does not stop the next one", () => {
  // The page renders a NEW menu every time it opens one -- the way an app
  // that re-renders its menus does. The rename entry is in the menu from
  // the second opening on.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu" hidden></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {
    const old = run.doc.querySelector("#chat-menu");
    const fresh = old.cloneNode(true);
    fresh.removeAttribute("hidden");
    if (run.doc.body.dataset.opened) {
      fresh.insertAdjacentHTML("afterbegin", '<button role="menuitem">Rename</button>');
    }
    run.doc.body.dataset.opened = "yes";
    old.replaceWith(fresh);
  });
  // The first workflow opens the menu -- and finds no rename entry in it.
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  const failed = chatTitle(run, {step: "rename", op: "op1"});
  assert.equal(failed.ok, false, JSON.stringify(failed));
  assert.equal(chatTitle(run, {step: "cleanup", op: "op1"}).ok, true);
  // The second workflow goes through: the menu the page rendered is a
  // new one, and the rename entry is in it.
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);
  const rename = chatTitle(run, {step: "rename", op: "op2"});
  assert.equal(rename.ok, true, JSON.stringify(rename));
});

test("a popup another operation left open is not this operation's", () => {
  // The menu is on the page before anybody presses anything.
  const run = page(`<nav><div class="row">
      <a href="/c/${CHAT_CONVO}">The chat</a>
      <button aria-label="More" aria-controls="chat-menu">…</button>
    </div></nav>
    <div role="menu" id="chat-menu"><button role="menuitem">Rename</button></div>`);
  run.doc.querySelector('[aria-label="More"]').addEventListener("click", () => {});
  let clicks = 0;
  run.doc.querySelector('[role="menuitem"]').addEventListener("click", () => clicks++);
  // The first operation presses the menu control -- and the menu it finds
  // is the one that was already open, which is not its own.
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  const first = chatTitle(run, {step: "rename", op: "op1"});
  assert.equal(first.ok, false, JSON.stringify(first));
  assert.equal(chatTitle(run, {step: "cleanup", op: "op1"}).ok, true);
  // The second operation is no more allowed to use it.
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);
  const second = chatTitle(run, {step: "rename", op: "op2"});
  assert.equal(second.ok, false, JSON.stringify(second));
  assert.equal(clicks, 0, "the menu another operation left open was not used");
});

test("the cleanup of one operation leaves the state of another alone", () => {
  const run = renamableChat();
  // Two operations on the page: each of them marks the row it found.
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);
  const state = run.window.__cguState;
  assert.ok(state.ops.op1 && state.ops.op2, "the two operations keep their own state");
  assert.ok(state.ops.op2.rows[CHAT_CONVO], "the second operation marked the row");
  // The first operation gives its own state back -- and only its own.
  assert.equal(chatTitle(run, {step: "cleanup", op: "op1"}).ok, true);
  const left = run.window.__cguState;
  assert.equal(left.ops.op1, undefined, "the operation's own state is gone");
  assert.ok(left.ops.op2, "the other operation's state is still there");
  assert.ok(left.ops.op2.rows[CHAT_CONVO], "the other operation's row is still there");
});

test("the cleanup of one operation frees its own markers", () => {
  // An operation that expires leaves its state in the page's global
  // object and its markers on the elements. The cleanup takes them back:
  // its own entry, its own marked controls, its own named popups -- and
  // nobody else's, so a cleanup cannot take the markers of an operation
  // that is still running (review, round twenty).
  const run = renamableChat();
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);
  const marked = (name) =>
    [...run.doc.querySelectorAll(`[${name}]`)].map((n) => n.getAttribute(name));
  assert.ok(
    marked("data-cgu-target").some((t) => t.indexOf("aop1-") === 0),
    "the first operation marked a control",
  );
  assert.ok(
    marked("data-cgu-popup").some((p) => p.indexOf("pop1-") === 0),
    "the first operation named the popup it opened",
  );

  assert.equal(chatTitle(run, {step: "cleanup", op: "op1"}).ok, true);

  const targets = marked("data-cgu-target");
  const popups = marked("data-cgu-popup");
  assert.ok(
    targets.every((t) => t.indexOf("aop1-") !== 0),
    "the first operation's marker is still on the page",
  );
  assert.ok(
    popups.every((p) => p.indexOf("pop1-") !== 0),
    "the first operation's popup is still named on the page",
  );
  assert.ok(
    targets.some((t) => t.indexOf("aop2-") === 0),
    "the cleanup took the marker of an operation that is still running",
  );
});

test("the cleanup of a later operation takes an expired one back", () => {
  // A cleanup that did not reach the page leaves the state of the expired
  // operation and its markers in the page: the tab lives long, and every
  // expired operation would leave another entry and another set of
  // markers behind. The next operation NAMES the ones that are known to
  // be over -- and only those: an operation that may still be running
  // keeps its state and its markers.
  const run = renamableChat();
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "rename", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);
  const marked = (name) =>
    [...run.doc.querySelectorAll(`[${name}]`)].map((n) => n.getAttribute(name));
  assert.ok(
    marked("data-cgu-target").some((t) => t.indexOf("aop1-") === 0),
    "the expired operation marked a control",
  );

  // The cleanup of the second operation names the first one: it is over.
  assert.equal(chatTitle(run, {step: "cleanup", op: "op2", stale: "op1"}).ok, true);

  const left = run.window.__cguState;
  assert.equal(left.ops.op1, undefined, "the expired operation's state is still there");
  assert.equal(left.ops.op2, undefined, "the operation's own state is still there");
  const targets = marked("data-cgu-target");
  assert.ok(
    targets.every((t) => t.indexOf("aop1-") !== 0),
    "the expired operation's marker is still on the page",
  );
  assert.ok(
    targets.every((t) => t.indexOf("aop2-") !== 0),
    "the operation's own marker is still on the page",
  );
});

test("the cleanup of an operation leaves an expired one it does not name", () => {
  // Only the named ones are taken back. An operation that is not named
  // may still be running, and its state is not this cleanup's to take.
  const run = renamableChat();
  assert.equal(chatTitle(run, {step: "menu", op: "op1"}).ok, true);
  assert.equal(chatTitle(run, {step: "menu", op: "op2"}).ok, true);

  assert.equal(chatTitle(run, {step: "cleanup", op: "op2", stale: "op3"}).ok, true);

  const left = run.window.__cguState;
  assert.equal(left.ops.op2, undefined, "the operation's own state is still there");
  assert.ok(left.ops.op1, "the cleanup took the state of an operation it was not told about");
});


// -- the transparency of a control -----------------------------------------
//
// A control the page has made transparent is not a control a user can
// press: the effective transparency of an element is the product of its
// own opacity and its ancestors'. The browser does the hit testing; this
// is the page's own answer about whether the control is in the user's
// reach at all.

test("a control the page made transparent is not a control", () => {
  const run = page(`<nav><button aria-label="New project" style="opacity: 0">+</button></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => clicks++);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(clicks, 0, "a transparent control is not pressed");
});

test("a control under a transparent parent is not a control", () => {
  const run = page(`<nav style="opacity: 0"><button aria-label="New project">+</button></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => clicks++);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, false, JSON.stringify(answer));
  assert.equal(clicks, 0, "a control under a transparent parent is not pressed");
});

test("a visible control is pressed", () => {
  const run = page(`<nav><button aria-label="New project">+</button></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => clicks++);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, true, JSON.stringify(answer));
  assert.equal(clicks, 1, "the browser pressed the visible control");
});

test("a control that is still fading in is a control", () => {
  // Half visible is visible: the control is in the user's reach, and the
  // browser is the one that has the last word on it.
  const run = page(`<nav><button aria-label="New project" style="opacity: 0.5">+</button></nav>`);
  let clicks = 0;
  run.doc.querySelector('[aria-label="New project"]').addEventListener("click", () => clicks++);
  const answer = project(run, {step: "open_new", name: "chatgpt-use"});
  assert.equal(answer.ok, true, JSON.stringify(answer));
  assert.equal(clicks, 1, "a control that is still visible is pressed");
});

let failed = 0;
let skipped = 0;
for (const [name, fn] of cases) {
  try {
    await fn();
    console.log(`ok   ${name}`);
  } catch (e) {
    if (e instanceof MissingProbe) {
      skipped++;
      console.log(`skip ${name} (no ${e.message} probe in this set)`);
      continue;
    }
    failed++;
    console.log(`FAIL ${name}\n     ${e.message.split("\n").join("\n     ")}`);
  }
}
console.log(`${cases.length - failed - skipped}/${cases.length} DOM fixtures passed (${skipped} skipped)`);
process.exit(failed ? 1 : 0);
