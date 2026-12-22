"""Stand-in for ``hermes -p <bot> chat --query-file F ... -c TITLE``: no model, scripted by ``@`` lines.

It runs the real bot side of the plugin (tools and hooks) so the runner, the mailbox and the hooks are
exercised end to end. Directives, one per line in the query:
  @work N            N "tool calls" 0.1 s apart; messages appended to tool results are recorded
  @send TO MESSAGE   agent_send
  @park WHO          agent_inbox(wait_for=WHO, park=true)
  @request BOT Q     agent_request
  @write PATH TEXT   write a file; $WT expands to the agent's worktree
  @sh COMMAND        run a shell command; $WT expands to the agent's worktree
  @fail              exit 3
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_mesh import core  # noqa: E402
from agent_mesh.core import Mesh  # noqa: E402


class _BotHost:
    """Hermes as the bot sees it: the session title is the only identity the gateway leaves behind."""

    def __init__(self, title: str, session_id: str):
        self.title = title
        self.session_id = session_id

    def session_title(self, session_id: str | None) -> str | None:
        return self.title if session_id == self.session_id else None

    def interrupted(self) -> bool:
        return False

    def is_delegated_child(self) -> bool:
        return False


def _arg(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def main(argv: list[str]) -> int:
    query = Path(_arg(argv, "--query-file")).read_text(encoding="utf-8")
    title = _arg(argv, "-c")
    sessions = Path(_arg(argv, "--in")) / "fake-sessions"
    sessions.mkdir(exist_ok=True)
    history_file = sessions / (re.sub(r"[^A-Za-z0-9_.-]", "_", title) + ".json")
    session_id = "fake-" + history_file.stem
    history = json.loads(history_file.read_text()) if history_file.exists() else []
    history.append(query)
    history_file.write_text(json.dumps(history))

    host = _BotHost(title, session_id)
    mesh = Mesh(host=host, settings=dict)
    # The bot identifies itself by the title of its session; the env-based lookup is only a
    # fallback for a build that does not implement it yet.
    identity = (
        mesh.bot_identity(session_id) if hasattr(mesh, "bot_identity") else core.bot_identity()
    )
    if identity is None:
        print(f"agent-mesh: no identity for the session title {title!r}", file=sys.stderr)
        return 4
    agent_id, team = identity
    got: list[str] = []

    def note(text: str | None) -> None:
        for line in (text or "").splitlines():
            if line.startswith("- from "):
                got.append(line[2:])

    pre = mesh.bot_pre_llm_call(is_first_turn=len(history) == 1, session_id=session_id)
    if pre:
        if "Protocol:" in pre["context"]:
            got.append("protocol")
        note(pre["context"])
    for line in query.splitlines():
        if line.startswith("- from "):
            got.append(line[2:])
        if not line.startswith("@"):
            continue
        cmd, _, rest = line[1:].partition(" ")
        if cmd == "work":
            for _ in range(int(rest)):
                time.sleep(0.1)
                note(
                    mesh.bot_transform_tool_result(
                        tool_name="terminal", result="ok", session_id=session_id
                    )
                )
        elif cmd == "send":
            to, _, message = rest.partition(" ")
            got.append(
                "send:" + mesh.bot_send({"to": to, "message": message}, session_id=session_id)
            )
        elif cmd == "park":
            got.append(
                "park:" + mesh.bot_inbox({"wait_for": rest, "park": True}, session_id=session_id)
            )
        elif cmd == "request":
            bot, _, question = rest.partition(" ")
            got.append(
                "request:"
                + mesh.bot_request(
                    {"bot": bot, "reason": "test", "question": question}, session_id=session_id
                )
            )
        elif cmd == "write":
            path, _, text = rest.partition(" ")
            worktree = team.read()["agents"][agent_id].get("worktree") or {}
            Path(path.replace("$WT", worktree.get("path", ""))).write_text(text + "\n")
        elif cmd == "sh":
            worktree = team.read()["agents"][agent_id].get("worktree") or {}
            subprocess.run(rest.replace("$WT", worktree.get("path", "")), shell=True, check=True)
        elif cmd == "fail":
            print("scripted failure", file=sys.stderr)
            return 3
    got.append("tmpdir " + os.environ.get("TMPDIR", ""))
    print(f"{agent_id} run {len(history)} done")
    for item in got:
        print("got " + item)
    print(f"session_id: fake-{history_file.stem}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
