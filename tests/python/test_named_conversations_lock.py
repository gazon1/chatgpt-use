"""Concurrency guard for named conversations (issue #41)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def test_same_name_races_do_not_corrupt_mapping(tmp_path: Path) -> None:
    """Two processes racing to claim the same name persist exactly one mapping."""
    code = r"""
import sys
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths
home, name, cid = sys.argv[1], sys.argv[2], sys.argv[3]
store = ConversationStore(Paths(home=__import__('pathlib').Path(home)))
with store.locked(name) as convo:
    rec = convo.ensure(cid)
print(rec.conversation_id)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[2] / "src"), env.get("PYTHONPATH", "")]
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path), "same", f"c-{i}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for i in range(2)
    ]
    outs = [p.communicate(timeout=30) for p in procs]
    # One process claims the name; the other is told that the name is
    # already bound elsewhere, instead of being given the wrong chat.
    assert sorted(p.returncode == 0 for p in procs) == [False, True], outs
    winners = [out.strip() for (out, _), p in zip(outs, procs, strict=True) if p.returncode == 0]
    losers = [err for (_, err), p in zip(outs, procs, strict=True) if p.returncode != 0]
    assert len(winners) == 1, outs
    assert "already bound to" in losers[0], losers[0]
    data = json.loads((tmp_path / ".chatgpt-use" / "conversations" / "same.json").read_text())
    assert data["conversation_id"] == winners[0]


def test_same_name_processes_share_one_named_conversation(tmp_path: Path) -> None:
    """Two independent processes doing full named asks must share one chat."""
    code = r"""
import asyncio, json, sys
from pathlib import Path
from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import AskRequest
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import Submitted
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths

class Prompt:
    def __init__(self, cid):
        self._cid = cid
        self.sent = []
        self.submitted = Submitted.no
    @property
    def timeout(self): return 30.0
    @property
    def conversation_id(self): return self._cid
    async def run(self, message, *, budget, images=()):
        self.sent.append(message)
        self.submitted = Submitted.yes
        return 'ok:' + self.sent[-1]
    async def send_attempts(self, messages, *, deadline=None, images=()):
        return await self.run(await messages.__anext__(), budget=30.0, images=images)

class Surface:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return None

class Opener:
    def __init__(self, prompt): self.prompt = prompt
    async def open(self):
        class S:
            turn = self.prompt
            async def await_reply(self, *a, **k): raise AssertionError
            async def stop(self, *a, **k): raise AssertionError
            async def refresh(self, *a, **k): raise AssertionError
        return S()

home, label = Path(sys.argv[1]), sys.argv[2]
paths = Paths(home=home)
store = ConversationStore(paths)
events = []

def factory(options, *, conversation_id=None, on_latch=None):
    cid = conversation_id or f'c-{label}'
    events.append(('open', conversation_id))
    prompt = Prompt(cid)
    channel = Channel(surface=Surface(), opener=Opener(prompt), timeout=30.0)
    channel.last_turn = prompt
    if on_latch is not None and conversation_id is None:
        on_latch(cid)
    return channel

outcome = asyncio.run(execute_request(
    AskRequest(prompt=label, conversation='shared'),
    channel=factory,
    ports=type(
        'P',
        (),
        {
            'lifecycle': type('L', (), {'receipts': None})(),
            'say': lambda _s: None,
            'upgrade': None,
        },
    )(),
    conversations=store,
))
print(json.dumps({'status': str(outcome.status), 'events': events}))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[2] / "src"), env.get("PYTHONPATH", "")]
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path), label],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for label in ("first", "second")
    ]
    outs = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    results = [json.loads(out.strip().splitlines()[-1]) for out, _ in outs]
    assert all(r["status"] in {"completed", "RequestStatus.completed"} for r in results)
    opens = [r["events"][0][1] for r in results]
    # One process creates the name, the other must reuse it.
    assert len([o for o in opens if o is None]) == 1
    reused = [o for o in opens if o is not None]
    assert len(reused) == 1
    assert reused[0] in {"c-first", "c-second"}
    data = json.loads((tmp_path / ".chatgpt-use" / "conversations" / "shared.json").read_text())
    assert data["conversation_id"] == reused[0]
