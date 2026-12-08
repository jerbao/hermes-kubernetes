"""Refuse ``sleep N; <check>`` in the foreground: every such call is a full model turn spent waiting.

Pure regex, no model and no terminal host. The agent is told to hand the wait to the shell instead
(``background`` + ``notify_on_complete``), which costs one turn when the command ends.
"""
from __future__ import annotations

import re
from typing import Any, Optional

MIN_SECONDS = 30   # guess: shorter sleeps are settling delays, not waits for a job to end
_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
# `sleep` as a command word: at the start or after ; & | ( or a newline
_SLEEP = re.compile(r"(?:^|[;&|(\n])\s*sleep\s+(\d+(?:\.\d+)?)([smhd]?)(?=\s|;|&|\||\)|$)")
# a loop waits inside one call, which is the correct shape; only the bare sleep-then-look is refused
_LOOP = re.compile(r"\b(?:while|until|for)\b")

MESSAGE = (
    "Aegis polling: a foreground `sleep {n}` spends a whole model turn just waiting. "
    "Start the command you are waiting for with terminal(background=true, notify_on_complete=true) and end "
    "the turn: the notice arrives by itself when it finishes. To wait for a condition, use "
    "terminal(background=true, notify_on_complete=true, command='until <condition>; do sleep 5; done')."
)


def check(args: Any) -> Optional[str]:
    """The refusal text for a terminal call, or None. Never raises."""
    try:
        if not isinstance(args, dict) or args.get("background"):
            return None
        command = args.get("command")
        if not isinstance(command, str) or _LOOP.search(command):
            return None
        for number, unit in _SLEEP.findall(command):
            if float(number) * _UNIT[unit] >= MIN_SECONDS:
                return MESSAGE.format(n=number + unit)
    except Exception:
        return None
    return None

