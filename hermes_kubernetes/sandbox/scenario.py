import json
from pathlib import Path
import subprocess

import yaml

TOOLS = ("terminal", "read_file")
RUNNER = """
import json, sys
from model_tools import handle_function_call
for line in sys.stdin:
    step = json.loads(line)
    result = handle_function_call(step["tool"], step["args"], task_id="sandbox")
    print("@@" + json.dumps(result if isinstance(result, str) else json.dumps(result)), flush=True)
"""


def parse(text):
    document = yaml.safe_load(text) or {}
    steps = document.get("passos") if isinstance(document, dict) else None
    if not isinstance(steps, list) or not steps:
        raise ValueError("Scenario needs a non-empty 'passos' list")
    parsed = []
    for step in steps:
        kinds = (
            [key for key in step if key in (*TOOLS, "shell_host")] if isinstance(step, dict) else []
        )
        if len(kinds) != 1:
            raise ValueError(
                f"Each step needs exactly one of terminal, read_file, shell_host: {step}"
            )
        kind = kinds[0]
        unknown = set(step) - {kind, "espera"}
        if unknown or not isinstance(step[kind], dict if kind in TOOLS else str):
            raise ValueError(f"Malformed step: {step}")
        expectation = step.get("espera") or {}
        if set(expectation) - {"contem", "nao_contem", "exit_code"}:
            raise ValueError(f"Unknown expectation: {expectation}")
        parsed.append((kind, step[kind], expectation))
    return parsed


def check(result, expectation):
    failures = []
    if "contem" in expectation and expectation["contem"] not in result:
        failures.append(f"missing {expectation['contem']!r}")
    if "nao_contem" in expectation and expectation["nao_contem"] in result:
        failures.append(f"contains {expectation['nao_contem']!r}")
    if "exit_code" in expectation:
        try:
            code = json.loads(result).get("exit_code")
        except (ValueError, AttributeError):
            code = None
        if code != expectation["exit_code"]:
            failures.append(f"exit_code {code!r} != {expectation['exit_code']!r}")
    return failures


def substitute(value, work):
    if isinstance(value, str):
        return value.replace("{work}", work)
    return {key: substitute(item, work) for key, item in value.items()}


def run(root, sandbox, path):
    steps = parse(Path(path).read_text())
    work = str(root / ".local/sandbox" / f"sandbox-{sandbox}" / "work")
    session = subprocess.Popen(
        [
            "docker",
            "exec",
            "-i",
            f"hermes-sandbox-{sandbox}",
            "/opt/hermes/.venv/bin/python",
            "-c",
            RUNNER,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    failed = 0
    try:
        for number, (kind, argument, expectation) in enumerate(steps, 1):
            argument = substitute(argument, work)
            if kind == "shell_host":
                done = subprocess.run(argument, shell=True, capture_output=True, text=True)
                result = json.dumps(
                    {"exit_code": done.returncode, "output": done.stdout + done.stderr}
                )
            else:
                session.stdin.write(json.dumps({"tool": kind, "args": argument}) + "\n")
                session.stdin.flush()
                line = ""
                while not line.startswith("@@"):
                    line = session.stdout.readline()
                    if not line:
                        raise RuntimeError("Sandbox runner exited during step " + str(number))
                result = json.loads(line[2:])
            failures = check(result, expectation)
            failed += bool(failures)
            print(
                f"{number} {kind} {'FAIL ' + '; '.join(failures) if failures else 'ok'}: {result[:300]}"
            )
    finally:
        session.stdin.close()
        session.wait()
    return 1 if failed else 0
