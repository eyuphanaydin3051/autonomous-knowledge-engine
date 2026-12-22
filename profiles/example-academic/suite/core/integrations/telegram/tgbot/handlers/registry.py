"""Registration tables for slash commands and inline-button callback kinds.

A new command is one decorated function in `commands.py`; the bot's CommandHandler list
(`TIER1_COMMANDS`) is derived from this table, so lists can no longer drift apart.
"""

from __future__ import annotations

from typing import Any, Callable, Dict

CommandFn = Callable[["CommandContext"], Any]
CallbackFn = Callable[["CallbackContext"], Any]

COMMANDS: Dict[str, CommandFn] = {}
CALLBACK_KINDS: Dict[str, CallbackFn] = {}

# Returned by a command function that did not produce an answer (falls through to "unknown").
FALLTHROUGH = object()


class _Context:
    """Read-only bag of the dispatcher's local values (user, chat, paths, args ...)."""

    def __init__(self, **values: Any) -> None:
        self.__dict__.update(values)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(sorted(self.__dict__))})"


class CommandContext(_Context):
    pass


class CallbackContext(_Context):
    pass


class PanelPost:
    """A callback branch that ends with a POST to the panel (`endpoint`, `payload`)."""

    def __init__(self, endpoint: str, payload: Dict[str, Any], **changed: Any) -> None:
        self.endpoint = endpoint
        self.payload = payload
        self.changed = changed


def command(*names: str) -> Callable[[CommandFn], CommandFn]:
    def deco(fn: CommandFn) -> CommandFn:
        for n in names:
            if n in COMMANDS:
                raise ValueError(f"command /{n} registered twice")
            COMMANDS[n] = fn
        return fn

    return deco


def callback_kind(*kinds: str) -> Callable[[CallbackFn], CallbackFn]:
    def deco(fn: CallbackFn) -> CallbackFn:
        for k in kinds:
            if k in CALLBACK_KINDS:
                raise ValueError(f"callback kind {k} registered twice")
            CALLBACK_KINDS[k] = fn
        return fn

    return deco
