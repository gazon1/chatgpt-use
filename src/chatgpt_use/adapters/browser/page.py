"""The page: the DOM probes, and what they are allowed to say.

This module knows how to *ask* the page and how to read the answer. It knows
nothing about when to ask, what a turn is, or what a failure means — that is
the conversation adapter's and the turn state machine's business.

The probes below are the JavaScript of the Rust reference, byte for byte.
They are behaviour, not cosmetics: a selector that changes is a selector that
silently stops finding the composer. They live in the `js/` directory next to
this module — one file per probe — and `js_assets` renders them.

The `Page` protocol is what the turn state machine talks to. It is small
enough to be faked — the failure corpus is decided by a fake page, with no
browser anywhere near it.

Every observation it hands over is typed, so a caller never has to guess what
a missing answer meant: `state()` says whether the page answered, answered
with nothing usable, or lost its tab; `composer()`, `login()`,
`blocking_dialog()` and `chat_loading()` each say what they saw. Issue #32
builds its recovery policy on this boundary, without reopening it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, Protocol

from ...domain.errors import AppError, ErrorKind
from ...domain.turn import (
    ChatLoading,
    ComposerState,
    Fingerprint,
    LoginProbe,
    PageReading,
    PageState,
    ReadingKind,
    RefreshOutcome,
    RejectionReading,
    ServerTurn,
    UserTurns,
)
from .chrome_use import ChromeUse
from .js_assets import json_value, render

__all__ = [
    "JS_ASSISTANT_COUNT",
    "JS_BLOCKING_DIALOG",
    "JS_CHAT_LOADING",
    "JS_CLEAR_COMPOSER",
    "JS_CLICK_RETRY",
    "JS_CLICK_STOP",
    "JS_COMPOSER",
    "JS_COMPOSER_FINGERPRINT",
    "JS_CONVO_ID",
    "JS_DISMISS_DIALOG",
    "JS_DISPATCH_ENTER",
    "JS_LAST_ASSISTANT",
    "JS_NEW_CHAT_IN_PLACE",
    "JS_REJECTION",
    "JS_STATE",
    "JS_USER_TURNS",
    "JS_WANTS_LOGIN",
    "PILL_SELECTOR",
    "RATE_LIMIT_RE",
    "SEND_BUTTON_SELECTOR",
    "ChromeUsePage",
    "Page",
    "js_chat_title",
    "js_connector_pill",
    "js_insert_text",
    "js_mention_menu",
    "js_open_and_refresh",
    "js_open_convo_in_place",
    "js_open_project_in_place",
    "js_project_ready",
    "js_project_ui",
    "js_server_final",
    "js_upload_state",
    "json_value_list",
    "upload_step",
]

#: The rate-limit phrase set, in every language ChatGPT says it in.
RATE_LIMIT_RE = (
    r"/too many requests|requests too quickly|太多请求|太多要求|过于频繁|過於頻繁|"
    r"リクエストが多すぎます|リクエストの頻度が高すぎます|요청이 너무 많습니다|"
    r"너무 많은 요청|요청을 너무 빠르게/i"
)

#: A connector pill in the composer is an @-mentioned app, not message text.
PILL_SELECTOR = (
    r"""'[data-id^="plugin:"][data-keyword], [app-mention-path^="app://"]"""
    r"""[app-mention-display-name][contenteditable="false"]'"""
)

#: The send button. The loose (`*=`) selectors are scoped to the composer
#: form; the exact test ids stay page-wide. There is deliberately no "stop"
#: in here: once the send lands, the button becomes the stop button, and
#: clicking it would stop the reply we are waiting for.
SEND_BUTTON_SELECTOR = (
    'button[data-testid="send-button"], '
    'button[data-testid="fruitjuice-send-button"], '
    "button#composer-submit-button, "
    'form:has([data-cgu-composer]) button[data-testid*="send"], '
    'form:has([data-cgu-composer]) button[aria-label*="Send" i], '
    'form:has([data-cgu-composer]) button[aria-label*="发送"], '
    'form[data-chatgpt-composer] button[type="submit"]'
)

#: The turn helpers: user turns, assistant turns, their text and identities.
JS_TURN_HELPERS = render("turn_helpers.js")

#: The composer helper: the one visible composer, if there is exactly one.
JS_COMPOSER_HELPER = render("composer_helper.js")

#: How long one step of a UI flow waits before it looks again.
_UI_STEP_WAIT = 0.5

#: Synthetic Enter, for a page that swallowed the real one.
JS_DISPATCH_ENTER = render("dispatch_enter.js")

#: The stop button, for cancelling a generation.
JS_CLICK_STOP = render("click_stop.js")

#: Is this the signed-out page? Its login/sign-up buttons, or an auth URL.
JS_WANTS_LOGIN = render("wants_login.js")

#: The text of a visible dialog, if any. Read only once a turn has stalled, to
#: report WHAT is blocking it rather than guess (a usage-limit notice, say).
JS_BLOCKING_DIALOG = render("blocking_dialog.js")

#: What the page says back about the message just typed: the inline refusal
#: next to the composer, or an alert. Read right after a submit, so the
#: evidence belongs to THIS attempt (issue #33).
JS_REJECTION = render("rejection.js")

#: Clear the composer's attachment tiles left by an earlier attempt and stamp
#: the composer form's own multi-file input as `[data-cgu-upload]`, which is
#: what chrome-use's `upload` targets.
JS_TAG_UPLOAD = render("tag_upload.js")

#: Is this chat refusing to load? The chat-specific temporary limit — not the
#: account-wide throttle. Also says whether its Retry control is usable.
JS_CHAT_LOADING = render("chat_loading.js")

#: Press the Retry control of the chat-loading limit, and only that one.
JS_CLICK_RETRY = render("click_retry.js")

#: Composer presence + rate-limit dialog.
JS_COMPOSER = render("composer.js", __CGU_RATE_LIMIT__=RATE_LIMIT_RE)

#: Generation state: stop button present? newest assistant text? rate-limited?
JS_STATE = render("state.js", __CGU_RATE_LIMIT__=RATE_LIMIT_RE)

#: The full innerText of the last assistant message.
JS_LAST_ASSISTANT = render("last_assistant.js")

#: The conversation UUID this tab is showing, or "" on a not-yet-persisted new
#: chat (the id only materializes after the first turn).
JS_CONVO_ID = render("convo_id.js")

#: How many assistant turns are rendered — the baseline the poll loop compares
#: against.
JS_ASSISTANT_COUNT = render("assistant_count.js")

#: The user turns as a snapshot — count plus identities.
JS_USER_TURNS = render("user_turns.js")

#: Empty the composer.
JS_CLEAR_COMPOSER = render("clear_composer.js")

#: Dismiss the rate-limit dialog, if it is the one on screen.
JS_DISMISS_DIALOG = render("dismiss_dialog.js", __CGU_RATE_LIMIT__=RATE_LIMIT_RE)

#: What the composer holds: a count and an order-sensitive hash. The Rust twin
#: is `domain.turn.composer_fingerprint`; the two must agree.
JS_COMPOSER_FINGERPRINT = render("composer_fingerprint.js", __CGU_PILLS__=PILL_SELECTOR)

#: Open a fresh chat through the app's own "New chat" control — one backend
#: request instead of the forty-five a navigation costs.
JS_NEW_CHAT_IN_PLACE = render("new_chat_in_place.js")


def js_project_ready(gizmo_id: str) -> str:
    """Is the composer the PROJECT's composer?

    `chrome-use open` can return while the previous top-level page is still
    showing its composer; a bare composer check passes against THAT, and the
    next turn would then be composed outside the project. So the gate is the
    URL as well: the project page is `/g/<gizmo_id>/project` and stays on that
    path until the prompt is sent.
    """
    return render("project_ready.js", __CGU_GIZMO_ID__=json_value(gizmo_id))


def js_open_and_refresh(name: str) -> str:
    """Open the connector's detail pane and click its Refresh button.

    One self-contained page script, because both buttons respond to a JS
    `.click()`: the connector's own button opens the detail, and the detail's
    `Refresh` button re-runs `tools/list` against our server.
    """
    return render("open_and_refresh.js", __CGU_NAME__=json_value(name))


def js_insert_text(text: str) -> str:
    """The script that puts `text` into the composer.

    The text is inserted with `execCommand('insertText')` and never typed: a
    typed newline in the ProseMirror editor is a submit.
    """
    return render("insert_text.js", __CGU_TEXT__=json_value(text))


def js_mention_menu(name: str) -> str:
    """The @-mention menu's rows, and whether exactly one of them is `name`.

    Returns `{titles, count, highlighted}`. `count` is how many rows carry the
    app's title — one is the app we want, and anything else is a page that
    offers a different set, which must not be chosen blind.
    """
    return render("mention_menu.js", __CGU_NAME__=json_value(name))


def js_connector_pill(name: str) -> str:
    """Is the app `name` attached to the composer as a pill?

    A pill is not message text: the composer fingerprint ignores it, so this
    is the check that the mention really landed.
    """
    return render(
        "connector_pill.js",
        __CGU_NAME__=json_value(name),
        __CGU_PILL_SELECTOR__=PILL_SELECTOR,
    )


def js_open_convo_in_place(convo_id: str) -> str:
    """Switch to an already-open conversation through the SPA's own sidebar
    link, rather than navigating: nine backend requests instead of forty-five.
    """
    return render("open_convo_in_place.js", __CGU_CONVO_ID__=json_value(convo_id))


def js_open_project_in_place(gizmo_id: str) -> str:
    """Open a Project through its sidebar link instead of navigating to it."""
    return render("open_project_in_place.js", __CGU_GIZMO_ID__=json_value(gizmo_id))


def js_server_final(convo_id: str) -> str:
    """What the conversation record says about the last turn.

    The record is a TREE — editing a prompt or regenerating forks it — so the
    live thread is `current_node`'s parent chain, not `Object.values(mapping)`.
    The walk breaks at the first user message, which is what keeps the
    previous turn's reply from being reported as this turn's answer.
    """
    return render("server_final.js", __CGU_CONVO_ID__=json_value(convo_id))


def js_project_ui(
    step: str,
    name: str = "",
    convo_id: str = "",
    gizmo_id: str = "",
) -> str:
    """One page script for the Project operations, with the step baked in.

    The steps are the flow of one operation — look the project up, create
    it, file a conversation into it — and each of them reads the page's own
    controls. They share one file because they share one DOM: the page's
    list of projects, its new-project dialog, and the chat menu that files
    a conversation into a project.
    """
    return render(
        "project_ui.js",
        __CGU_STEP__=json_value(step),
        __CGU_NAME__=json_value(name),
        __CGU_CONVO_ID__=json_value(convo_id),
        __CGU_GIZMO_ID__=json_value(gizmo_id),
    )


def js_chat_title(step: str, title: str = "", convo_id: str = "") -> str:
    """One page script for the visible chat title, with the step baked in.

    The steps are the flow of one rename — open the conversation's menu,
    take its rename entry, fill the name field, save it — and then the
    read-back that says whether the page really shows the new title.
    """
    return render(
        "chat_title.js",
        __CGU_STEP__=json_value(step),
        __CGU_TITLE__=json_value(title),
        __CGU_CONVO_ID__=json_value(convo_id),
    )


class Page(Protocol):
    """What the turn state machine may ask of a page.

    Every call carries the caller's remaining budget: a probe that outlives
    the turn is a probe that has to be killed, and the budget is what says
    how long that may take.
    """

    async def composer(self, timeout: float) -> ComposerState:
        """Is there a composer to type into?"""
        ...

    async def state(self, timeout: float) -> PageReading:
        """What is the page showing right now?

        A typed reading: the page answered (`ok`), the page answered with
        nothing usable (`unreadable`), or the tab is gone (`detached`).
        """
        ...

    async def chat_loading(self, timeout: float) -> ChatLoading:
        """Is this chat refusing to load with the temporary limit?"""
        ...

    async def click_retry(self, timeout: float) -> ChatLoading:
        """Press the limit panel's Retry, if it has a usable one."""
        ...

    async def user_turns(self, timeout: float) -> UserTurns:
        """The user turns the page is showing."""
        ...

    async def fingerprint(self, timeout: float) -> Fingerprint | None:
        """What the composer holds."""
        ...

    async def login(self, timeout: float) -> LoginProbe:
        """Is this the signed-out page?"""
        ...

    async def blocking_dialog(self, timeout: float) -> str:
        """The text of a visible dialog, if any."""
        ...

    async def rejection(self, timeout: float) -> RejectionReading:
        """What the page says back about the message just typed.

        The inline refusal next to the composer, or an alert. Empty when the
        page says nothing. Issue #33's evidence: read right after a submit, so
        a phrase that was already on the page is not mistaken for this
        attempt's answer.

        `counts` is how many times each distinct notice is on the page, which
        is what separates a *second identical* refusal from the old one that
        never went away. `rewrites` is which notices were written again, which
        is what separates a refusal that reused its notice from that notice.
        """
        ...

    async def tag_upload(self, timeout: float) -> bool:
        """Prepare the composer for an upload: clear stale tiles, stamp the input.

        False when the composer's own file input could not be found — the
        upload must then not be attempted, because attaching files to the
        wrong input attaches them nowhere.
        """
        ...

    async def upload_state(self, names: Sequence[str], timeout: float) -> Mapping[str, Any]:
        """The attachment tiles of the composer, for files named `names`."""
        ...

    async def upload(self, paths: Sequence[str], timeout: float) -> None:
        """Hand `paths` to the stamped composer input."""
        ...

    async def last_assistant(self, timeout: float) -> str:
        """The text of the last assistant message."""
        ...

    async def convo_id(self, timeout: float) -> str:
        """The conversation id this tab is showing, or ""."""
        ...

    async def insert_text(self, text: str, timeout: float) -> bool:
        """Put `text` into the composer."""
        ...

    async def clear_composer(self, timeout: float) -> bool:
        """Empty the composer."""
        ...

    async def dispatch_enter(self, timeout: float) -> bool:
        """Press Enter in the composer, synthetically."""
        ...

    async def click(self, selector: str, timeout: float) -> None:
        """Click the first element matching `selector`."""
        ...

    async def click_stop(self, timeout: float) -> bool:
        """Press the stop button — the only way to end a generation."""
        ...

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        """Is the composer the project's own composer?"""
        ...

    async def press(self, key: str, timeout: float) -> None:
        """Press a key."""
        ...

    async def type_text(self, text: str, timeout: float) -> None:
        """Type `text` as keystrokes, so a mention menu opens."""
        ...

    async def mention_menu(self, name: str, timeout: float) -> Mapping[str, Any]:
        """The @-mention menu's rows, and whether exactly one is `name`."""
        ...

    async def connector_pill(self, name: str, timeout: float) -> Mapping[str, Any]:
        """Is the app `name` attached to the composer as a pill?"""
        ...

    async def new_chat_in_place(self, timeout: float) -> bool:
        """Start a fresh chat through the app's own control."""
        ...

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        """Switch to an open conversation through the sidebar."""
        ...

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        """Open a project through the sidebar."""
        ...

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        """The id of the project called `name`, creating it through the UI."""
        ...

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, timeout: float
    ) -> bool:
        """Move a conversation into a project, through the page's own UI."""
        ...

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        """What the conversation record says about the last turn."""
        ...

    async def dismiss_dialog(self, timeout: float) -> bool:
        """Dismiss the rate-limit dialog."""
        ...

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        """Open a URL in this tab."""
        ...

    async def close(self, timeout: float) -> None:
        """Close this tab."""
        ...


class ChromeUsePage:
    """A page driven through `chrome-use`."""

    def __init__(self, chrome: ChromeUse) -> None:
        self.chrome = chrome

    async def composer(self, timeout: float) -> ComposerState:
        value = await self.chrome.eval(JS_COMPOSER, timeout=timeout)
        data = _mapping(value) or {}
        return ComposerState(
            composer=_bool(data.get("composer")),
            limited=_bool(data.get("limited")),
        )

    async def state(self, timeout: float) -> PageReading:
        """What the page is showing, as a typed reading.

        A tab that chrome-use has lost is not an unreadable page: it is a
        lost tab, and the two want different answers. The Rust reference has
        one answer for both — "no state" — which is what made a dead tab
        look like a quiet page.
        """
        try:
            value = await self.chrome.eval(JS_STATE, timeout=timeout)
        except AppError as exc:
            if "driving is gone" in exc.message:
                return PageReading(kind=ReadingKind.detached, detail=exc.message)
            raise
        data = _mapping(value)
        if data is None:
            return PageReading(kind=ReadingKind.unreadable)
        return PageReading(
            kind=ReadingKind.ok,
            state=PageState(
                stop=_bool(data.get("stop")),
                tool_active=_bool(data.get("tool_active")),
                convo=_text(data.get("convo")),
                user_count=_int(data.get("user_count")),
                assistant_count=_int(data.get("assistant_count")),
                limited=_bool(data.get("limited")),
                atext=_text(data.get("atext")),
            ),
        )

    async def chat_loading(self, timeout: float) -> ChatLoading:
        """Is this chat refusing to load with the temporary limit?"""
        value = await self.chrome.eval(JS_CHAT_LOADING, timeout=timeout)
        data = _mapping(value) or {}
        return ChatLoading(
            loading=_bool(data.get("loading")),
            message=_text(data.get("message")),
            retry=_bool(data.get("retry")),
        )

    async def click_retry(self, timeout: float) -> ChatLoading:
        """Press the limit panel's Retry, and say whether it was pressed.

        `loading` is what the panel showed, `retry` whether the click
        happened: a caller that sees `retry: False` knows the panel had no
        usable control, and does not spend its attempt on it.
        """
        value = await self.chrome.eval(JS_CLICK_RETRY, timeout=timeout)
        data = _mapping(value) or {}
        return ChatLoading(
            loading=bool(_text(data.get("message"))),
            message=_text(data.get("message")),
            retry=_bool(data.get("clicked")),
        )

    async def user_turns(self, timeout: float) -> UserTurns:
        """The user turns the page is showing.

        A page that answers with nothing usable is an error, not an empty
        snapshot: the submit evidence is a *new* user turn, and an empty one
        would say the prompt never landed.
        """
        value = await self.chrome.eval(JS_USER_TURNS, timeout=timeout)
        data = _mapping(value)
        if data is None:
            raise AppError(ErrorKind.error, "the page did not answer with its user turns")
        return UserTurns(
            count=_int(data.get("count")),
            ids=tuple(_text(item) for item in _list(data.get("ids"))),
            known=tuple(_text(item) for item in _list(data.get("known"))),
        )

    async def fingerprint(self, timeout: float) -> Fingerprint | None:
        value = await self.chrome.eval(JS_COMPOSER_FINGERPRINT, timeout=timeout)
        data = _mapping(value)
        if data is None:
            return None
        return Fingerprint(n=_int(data.get("n")), h=_int(data.get("h")))

    async def login(self, timeout: float) -> LoginProbe:
        try:
            value = await self.chrome.eval(JS_WANTS_LOGIN, timeout=timeout)
        except AppError as exc:
            if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
                # A timeout or a cancellation says the browser did not answer,
                # not that the page is readable — it is not evidence about the
                # page at all, so it is not swallowed. The Rust reference
                # treats the same two as fatal (`fatal_eval_error`).
                raise
            # A login claim needs positive evidence: an unreadable page is not
            # a login page.
            return LoginProbe(readable=False)
        except Exception:
            return LoginProbe(readable=False)
        data = _mapping(value)
        if data is None:
            return LoginProbe(readable=False)
        return LoginProbe(
            login=_bool(data.get("login")),
            path=_text(data.get("path")),
            title=_text(data.get("title")),
        )

    async def blocking_dialog(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_BLOCKING_DIALOG, timeout=timeout)
        data = _mapping(value) or {}
        return _text(data.get("text"))

    async def rejection(self, timeout: float) -> RejectionReading:
        value = await self.chrome.eval(JS_REJECTION, timeout=timeout)
        data = _mapping(value) or {}
        return RejectionReading(
            text=_text(data.get("text")),
            counts=_int_map(data.get("counts")),
            rewrites=_int_map(data.get("rewrites")),
        )

    async def tag_upload(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_TAG_UPLOAD, timeout=timeout)
        data = _mapping(value) or {}
        return _bool(data.get("ok"))

    async def upload_state(self, names: Sequence[str], timeout: float) -> Mapping[str, Any]:
        value = await self.chrome.eval(js_upload_state(names), timeout=timeout)
        return _mapping(value) or {}

    async def upload(self, paths: Sequence[str], timeout: float) -> None:
        await self.chrome.upload(paths, timeout=timeout)

    async def last_assistant(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_LAST_ASSISTANT, timeout=timeout)
        return _text(value)

    async def convo_id(self, timeout: float) -> str:
        value = await self.chrome.eval(JS_CONVO_ID, timeout=timeout)
        return _text(value)

    async def insert_text(self, text: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_insert_text(text), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def clear_composer(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_CLEAR_COMPOSER, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def dispatch_enter(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_DISPATCH_ENTER, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def click(self, selector: str, timeout: float) -> None:
        await self.chrome.click(selector, timeout=timeout)

    async def click_stop(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_CLICK_STOP, timeout=timeout)
        return _bool((_mapping(value) or {}).get("clicked"))

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_project_ready(gizmo_id), timeout=timeout)
        data = _mapping(value) or {}
        return _bool(data.get("composer")) and _bool(data.get("in_project"))

    async def press(self, key: str, timeout: float) -> None:
        await self.chrome.press(key, timeout=timeout)

    async def type_text(self, text: str, timeout: float) -> None:
        # `insert_text` is `execCommand('insertText')`, not keystrokes: the
        # composer's @-mention menu only opens on key events.
        await self.chrome.run(
            ["type", "[data-cgu-composer]", text, "--key-events"], timeout=timeout
        )

    async def mention_menu(self, name: str, timeout: float) -> Mapping[str, Any]:
        value = await self.chrome.eval(js_mention_menu(name), timeout=timeout)
        return _mapping(value) or {}

    async def connector_pill(self, name: str, timeout: float) -> Mapping[str, Any]:
        value = await self.chrome.eval(js_connector_pill(name), timeout=timeout)
        return _mapping(value) or {}

    async def new_chat_in_place(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_NEW_CHAT_IN_PLACE, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_open_convo_in_place(convo_id), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        value = await self.chrome.eval(js_open_project_in_place(gizmo_id), timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        """The id of the project called `name`, created through the UI if needed.

        The lookup is by exact display name in the page's own list of
        projects. A project that is only nearly named is not the one asked
        for, and two projects with that name are ambiguous — neither of them
        is picked. `None` means the project could not be found or created,
        and the caller must not go on as if it had.

        A project is created only when the page's own list of projects has
        rendered and does not hold the name. A list that has not rendered
        yet says nothing, and creating then would leave two projects with
        one name (issue #70).
        """
        deadline = time.monotonic() + timeout
        found, ambiguous, rendered = await self._project_lookup(name, deadline)
        if ambiguous:
            # Two projects with that name: neither is the one asked for, and
            # creating a third would only hide the problem.
            return None
        if found is not None:
            return found, False
        if not rendered:
            # The list never rendered: the absence of the name is not
            # evidence, so nothing is created.
            return None
        if not await self._project_create(name, deadline):
            return None
        found, _ambiguous, _rendered = await self._project_lookup(name, deadline)
        return None if found is None else (found, True)

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, timeout: float
    ) -> bool:
        """Move the conversation into the project, through the page's own UI.

        The chat's menu, its move-to-project entry, the project in the
        picker — and then the membership is read back. A move that cannot be
        seen is not a move, so the answer is false.
        """
        deadline = time.monotonic() + timeout
        if not await self._project_step("menu", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._project_step("move", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._project_step(
            "pick", deadline, name=name, convo_id=convo_id, gizmo_id=gizmo_id
        ):
            return False
        return await self._project_member(deadline, convo_id=convo_id, gizmo_id=gizmo_id)

    async def _project_lookup(self, name: str, deadline: float) -> tuple[str | None, bool, bool]:
        """The id of the project called `name`, whether the name is ambiguous,
        and whether the page's own list of projects has rendered.

        The list may still be rendering, so the lookup repeats until the
        deadline — but it always asks at least once. It stops as soon as the
        name is found, the name is ambiguous, or the list has rendered:
        after that the absence of the name is evidence. An ambiguous name
        ends it at once: repeating it would not make two projects with one
        name less ambiguous.
        """

        async def attempt() -> dict[str, Any]:
            return await self._project_ui("lookup", _left(deadline), name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or _int(data.get("count")) > 1 or bool(data.get("ready"))

        data = await _until(deadline, attempt, done, once=True)
        if data.get("ok"):
            return _text(data.get("id")), False, True
        return None, _int(data.get("count")) > 1, bool(data.get("ready"))

    async def _project_create(self, name: str, deadline: float) -> bool:
        """Create the project through the page's own controls.

        Three reads of the page: the new-project control, the name field of
        the dialog it opens, and the dialog's own create control. A control
        that does not appear is a failure — a project made any other way
        would not be one this run can vouch for.
        """
        opened = await self._project_ui("open_new", _left(deadline), name=name)
        if not opened.get("ok"):
            return False
        if not await self._project_step("name_field", deadline, name=name):
            return False
        return await self._project_step("confirm", deadline, name=name)

    async def _project_step(self, step: str, deadline: float, **cfg: str) -> bool:
        """Wait for one step of the project flow to work."""

        async def attempt() -> dict[str, Any]:
            return await self._project_ui(step, _left(deadline), **cfg)

        data = await _until(deadline, attempt, lambda d: bool(d.get("ok")))
        return bool(data.get("ok"))

    async def _project_member(self, deadline: float, **cfg: str) -> bool:
        """Is the conversation in the project? Read back from the page."""

        async def attempt() -> dict[str, Any]:
            return await self._project_ui("member", _left(deadline), **cfg)

        data = await _until(deadline, attempt, lambda d: d.get("member") is True)
        return data.get("member") is True

    async def _project_ui(self, step: str, timeout: float, **cfg: str) -> dict[str, Any]:
        """One step of the project flow, and what the page said about it."""
        value = await self.chrome.eval(js_project_ui(step, **cfg), timeout=timeout)
        return _mapping(value) or {}

    async def set_title(self, title: str, timeout: float, convo_id: str) -> bool:
        """Set the visible title of the chat this tab is showing, and verify it.

        The rename goes through the page's own controls — the conversation's
        menu, its rename entry, the name field — and the title is read back
        afterwards. A rename that cannot be seen is not a rename, so the
        answer is False and the caller has to report it.
        """
        deadline = time.monotonic() + timeout
        for step in ("menu", "rename", "set", "commit"):
            if not await self._title_step(step, deadline, title=title, convo_id=convo_id):
                return False

        async def read() -> dict[str, Any]:
            return await self._title_ui("read", _left(deadline), title=title, convo_id=convo_id)

        data = await _until(deadline, read, lambda d: d.get("title") == title)
        return data.get("title") == title

    async def _title_step(self, step: str, deadline: float, **cfg: str) -> bool:
        """Wait for one step of the rename flow to work."""

        async def attempt() -> dict[str, Any]:
            return await self._title_ui(step, _left(deadline), **cfg)

        data = await _until(deadline, attempt, lambda d: bool(d.get("ok")))
        return bool(data.get("ok"))

    async def _title_ui(self, step: str, timeout: float, **cfg: str) -> dict[str, Any]:
        """One step of the rename flow, and what the page said about it."""
        value = await self.chrome.eval(js_chat_title(step, **cfg), timeout=timeout)
        return _mapping(value) or {}

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        value = await self.chrome.eval(js_server_final(convo_id), timeout=timeout)
        data = _mapping(value)
        if data is None or not _bool(data.get("ok")):
            return None
        return ServerTurn(
            done=_bool(data.get("done")),
            text=_text(data.get("text")),
            finish=_text(data.get("finish")) or None,
            reason=_text(data.get("reason")) or None,
        )

    async def dismiss_dialog(self, timeout: float) -> bool:
        value = await self.chrome.eval(JS_DISMISS_DIALOG, timeout=timeout)
        return _bool((_mapping(value) or {}).get("ok"))

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        await self.chrome.open(url, timeout=timeout, profile=profile)

    async def close(self, timeout: float) -> None:
        await self.chrome.close(timeout)

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        """Open the connector's settings page and click its Refresh button.

        The bounds are the Rust reference's: a navigation and a page script
        each get at most thirty seconds and at least five.
        """
        seconds = max(5.0, min(30.0, timeout))
        await self.open(url, seconds)
        value = await self.chrome.eval(js_open_and_refresh(connector), timeout=seconds)
        data = _mapping(value) or {}
        if _bool(data.get("ok")):
            return RefreshOutcome(
                ok=True,
                connector=_text(data.get("connector")),
                refresh=_text(data.get("refresh")) or "Refresh",
            )
        return RefreshOutcome(
            ok=False,
            step=_text(data.get("step")) or "unknown",
            controls=tuple(_text(item) for item in _list(data.get("controls"))),
        )


def js_upload_state(names: Sequence[str]) -> str:
    """The attachment tiles on the visible composer, for files named `names`.

    Three numbers: how many tiles the form holds, how many are still
    uploading, and how many failed. Send stays enabled while a file uploads,
    so it is no signal; a tile's `[role="progressbar"]` is. The failure
    wording is English: how a failed upload looks in other languages is not
    known.
    """
    lowered = [name.lower() for name in names if name]
    return render("upload_state.js", __CGU_UPLOAD_NAMES__=json_value_list(lowered))


#: What one read of the upload state means, and the reason when it failed.
UploadStep = tuple[Literal["settled", "wait", "failed"], str]


def upload_step(state: Mapping[str, Any], want: int) -> UploadStep:
    """What one upload-state read means for an upload of `want` files.

    A form that is not there, or numbers that are not, is `wait` — never
    grounds to send. The settled answer needs every tile present and nothing
    uploading, so a tile that renders a moment before its progressbar is
    waited for rather than counted. The second element is why a `failed` step
    failed, and is empty otherwise.
    """
    if state.get("form") is not True:
        return "wait", ""
    counts = [state.get("tiles"), state.get("uploading"), state.get("failed")]
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in counts):
        return "wait", ""
    tiles, uploading, failed = (int(value) for value in counts if isinstance(value, int))
    if failed > 0:
        return "failed", "ChatGPT rejected an image upload"
    if tiles > want:
        return "failed", f"the composer holds {tiles} attachments, not {want}"
    if tiles == want and uploading == 0:
        return "settled", ""
    return "wait", ""

    @staticmethod
    def rejects(why: str) -> UploadStep:
        """A failed step, with the reason it is one."""
        UploadStep.reason = why  # type: ignore[misc]
        return UploadStep.failed


def json_value_list(values: Sequence[str]) -> str:
    """A list of strings as a JavaScript literal."""
    return json.dumps(list(values), ensure_ascii=False)


async def _until(
    deadline: float,
    attempt: Callable[[], Awaitable[dict[str, Any]]],
    done: Callable[[dict[str, Any]], bool],
    *,
    once: bool = False,
) -> dict[str, Any]:
    """Repeat `attempt` until it is `done`, or the deadline passes.

    The last answer is returned either way, so the caller can tell a step
    that worked from one that never did. With `once`, the first attempt
    happens even if the deadline has already passed: a lookup that was
    never asked is not a lookup that found nothing.
    """
    data: dict[str, Any] = {}
    while True:
        if not once and deadline - time.monotonic() <= 0:
            return data
        once = False
        data = await attempt()
        if done(data):
            return data
        if deadline - time.monotonic() <= 0:
            return data
        await asyncio.sleep(_UI_STEP_WAIT)


def _left(deadline: float, cap: float = 15.0) -> float:
    """The seconds left until `deadline`, capped, and never less than a moment."""
    return max(0.5, min(cap, deadline - time.monotonic()))


def _mapping(value: Any) -> dict[str, Any] | None:
    """The value as an object, or `None` when it is not one."""
    if isinstance(value, dict):
        return value
    return None


def _bool(value: Any) -> bool:
    return bool(value) if isinstance(value, bool) else False


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int_map(value: Any) -> dict[str, int]:
    """A mapping of texts to counts, as the rejection probe reports them."""
    if not isinstance(value, dict):
        return {}
    return {str(key): count for key, count in value.items() if isinstance(count, int)}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
