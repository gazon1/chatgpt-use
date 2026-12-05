"""The external payloads of the contract: delegation packets and tool results.

These are parsed from untrusted text (a model's reply) or from another
process (an MCP tool call), so they are Pydantic models. The internal domain
state stays plain dataclasses.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

__all__ = [
    "DelegationPacket",
    "DelegationVerdict",
    "PlanStep",
    "ToolOutcome",
    "ToolResult",
    "ToolSpec",
]


class DelegationVerdict(StrEnum):
    """`contract.json` → `delegation.packet_fields.verdict`."""

    proceed = "proceed"
    revise = "revise"
    blocked = "blocked"


class PlanStep(BaseModel):
    """One step of a delegation packet's plan."""

    step: int
    action: str
    target: str
    success_criteria: str


class DelegationPacket(BaseModel):
    """`contract.json` → `delegation.packet_fields`: the packet ChatGPT replies with."""

    goal: str
    summary: list[str] = Field(default_factory=list)
    plan: list[PlanStep] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)
    acceptance: list[str] = Field(default_factory=list)
    do_not_do: list[str] = Field(default_factory=list)
    verdict: DelegationVerdict


class ToolSpec(BaseModel):
    """`contract.json` → `tools.catalog`: one tool and its input schema."""

    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool = False


class ToolResult(BaseModel):
    """`contract.json` → `tools.result`: the shape a tool result carries."""

    id: str
    ok: bool
    content: str


class ToolOutcome(ToolResult):
    """One tool call and what it actually DID.

    The contract's result says whether a call SUCCEEDED, and nothing about
    whether it did the WHOLE of what it was asked: a diff cut at the cap and
    the complete diff are both `ok`, and both are text. The evidence of a
    review needs that difference, so the facts travel beside the result — as
    facts, and never as something a reader has to guess out of the text.
    """

    #: What the call did: "diff", "read", "grep", "write", "list", "exec".
    operation: str = ""
    #: Did the call do the whole of what it was asked?
    complete: bool = True
    #: Why not, when it did not.
    partial_reason: str = ""
    #: The paths it read or touched, relative to the workspace root.
    paths: tuple[str, ...] = ()
