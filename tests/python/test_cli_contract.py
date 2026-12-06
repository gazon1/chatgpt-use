"""P1/P2: the CLI surface is the frozen contract.

`docs/contract/contract.json` is the arbiter: the command tree, the flag names,
the defaults, the values a flag accepts and the exit codes. The help *layout*
is Typer's and is not normative, so the checks below look at the parsed
command, not at the rendered page.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from typer.core import TyperArgument, TyperCommand, TyperGroup, TyperOption
from typer.main import get_command
from typer.testing import CliRunner

from chatgpt_use import __version__
from chatgpt_use.cli import app

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.contract

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
CONTRACT_COMMANDS = {command["name"]: command for command in CONTRACT["cli"]["commands"]}


def _root() -> TyperGroup:
    return cast(TyperGroup, get_command(app))


def _cli_commands() -> dict[str, TyperCommand]:
    return {name: cast(TyperCommand, command) for name, command in _root().commands.items()}


def _param_for(command: TyperCommand, spec: dict[str, Any]) -> TyperArgument | TyperOption | None:
    """Find the Typer parameter the contract argument describes."""
    long = spec.get("long")
    if long is not None:
        wanted = f"--{long}"
        for param in command.params:
            if wanted in param.opts:
                return cast(TyperOption, param)
        return None
    for param in command.params:
        if isinstance(param, TyperArgument) and param.name == spec["id"]:
            return param
    return None


def _shorts(param: TyperArgument | TyperOption) -> set[str]:
    """The short aliases a parameter declares (`-v`), without the dash-less
    names Typer keeps for arguments."""
    return {
        opt
        for opt in (*param.opts, *param.secondary_opts)
        if opt.startswith("-") and not opt.startswith("--")
    }


def _cli_params(command: TyperCommand) -> list[TyperArgument | TyperOption]:
    """The command's parameters, as Typer's own types."""
    return [cast(TyperArgument | TyperOption, param) for param in command.params]


def _default_of(param: TyperArgument | TyperOption) -> str | None:
    if param.multiple:
        return None
    default = param.default
    if default is None:
        return None
    if isinstance(default, bool):
        return "true" if default else "false"
    return str(default)


@pytest.mark.parametrize("name", sorted(CONTRACT_COMMANDS))
def test_every_contract_command_exists(name: str) -> None:
    assert name in _cli_commands()


@pytest.mark.parametrize("name", sorted(CONTRACT_COMMANDS))
def test_command_help_is_the_contract_about(name: str) -> None:
    command = _cli_commands()[name]
    about = CONTRACT_COMMANDS[name]["about"]
    assert command.help is not None
    assert " ".join(command.help.split()) == " ".join(about.split())


@pytest.mark.parametrize("name", sorted(CONTRACT_COMMANDS))
def test_command_arguments_match_the_contract(name: str) -> None:
    command = _cli_commands()[name]
    for spec in CONTRACT_COMMANDS[name]["args"]:
        param = _param_for(command, spec)
        assert param is not None, f"{name}: {spec['id']} is missing from the CLI"
        assert param.required is spec["required"], f"{name}: {spec['id']} required"
        assert _default_of(param) == spec["default"], f"{name}: {spec['id']} default"
        if spec.get("possible_values") and not getattr(param, "is_bool_flag", False):
            choices = getattr(param.type_descriptor, "choices", None)
            assert choices is not None, f"{name}: {spec['id']} takes no choice"
            assert [str(choice) for choice in choices] == spec["possible_values"], (
                f"{name}: {spec['id']} choices"
            )
        assert (param.metavar or param.name.upper()) == spec["value_name"], (
            f"{name}: {spec['id']} value name"
        )
        assert bool(param.multiple) is (spec.get("action") == "Append"), (
            f"{name}: {spec['id']} repeatability"
        )
        # The contract records the short alias (Rust's `get_short()`); the CLI
        # must declare exactly that one, and none when the contract has none.
        expected_shorts = {f"-{spec['short']}"} if spec.get("short") else set()
        assert _shorts(param) == expected_shorts, f"{name}: {spec['id']} short alias"


@pytest.mark.parametrize("name", sorted(CONTRACT_COMMANDS))
def test_the_command_has_no_argument_the_contract_lacks(name: str) -> None:
    command = _cli_commands()[name]
    specs = CONTRACT_COMMANDS[name]["args"]
    contract_flags = {f"--{spec['long']}" for spec in specs if spec.get("long")}
    contract_shorts = {f"-{spec['short']}" for spec in specs if spec.get("short")}
    contract_ids = {spec["id"] for spec in specs}
    for param in _cli_params(command):
        flags = {opt for opt in (*param.opts, *param.secondary_opts) if opt.startswith("--")}
        if flags:
            assert flags <= contract_flags, f"{name}: {sorted(flags)} is not in the contract"
            assert _shorts(param) <= contract_shorts, (
                f"{name}: {sorted(_shorts(param))} is not in the contract"
            )
        else:
            assert param.name in contract_ids, f"{name}: {param.name} is not in the contract"


def test_the_cli_has_no_command_the_contract_lacks() -> None:
    assert set(_cli_commands()) == set(CONTRACT_COMMANDS)


@pytest.mark.parametrize(
    "args",
    [
        ["ask"],  # the required prompt is missing
        ["ask", "hello", "--mode", "nope"],  # a value the contract does not accept
        ["ask", "hello", "--nope"],  # a flag the contract does not have
        ["nope"],  # a command the contract does not have
    ],
)
def test_a_usage_error_exits_with_the_reserved_code(args: list[str]) -> None:
    """`contract.json` → `exit_codes.reserved`: 2 is the usage error."""
    assert CONTRACT["exit_codes"]["reserved"]["2"] == "usage error (clap)"
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output


def test_version_matches_the_contract() -> None:
    assert CONTRACT["cli"]["version"] == __version__
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"chatgpt-use {__version__}"


def test_root_about_is_the_contract_about() -> None:
    about = CONTRACT["cli"]["about"]
    help_text = _root().help
    assert help_text is not None
    assert " ".join(help_text.split()) == " ".join(about.split())
