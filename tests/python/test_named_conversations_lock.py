"""Concurrency guard for named conversations (issue #41)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths


def test_same_name_races_do_not_corrupt_mapping(tmp_path: Path) -> None:
    """Two processes racing to claim the same name persist exactly one mapping."""
    paths = Paths(home=tmp_path)
    code = r"""
import json, sys
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths
home, name, cid = sys.argv[1], sys.argv[2], sys.argv[3]
store = ConversationStore(Paths(home=__import__('pathlib').Path(home)))
rec = store.ensure(name, cid)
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
    assert all(p.returncode == 0 for p in procs), outs
    ids = {out.strip() for out, _ in outs}
    assert len(ids) == 1
    data = json.loads((tmp_path / ".chatgpt-use" / "conversations" / "same.json").read_text())
    assert data["conversation_id"] in ids
