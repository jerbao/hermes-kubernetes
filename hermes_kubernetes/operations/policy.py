"""What the operations server's exec, put and get accept. Pure functions, no I/O."""

import functools
import re
from pathlib import PurePosixPath

import yaml

# Copy of hermes_cli/web_routers/files.py _is_sensitive_path (core v1.1.0), used when the core
# cannot be imported (tests, a server started outside the image).
_SENSITIVE_NAMES = frozenset(
    {
        "auth.json",
        "auth.lock",
        "credentials",
        "config.yaml",
        ".anthropic_oauth.json",
        "google_token.json",
        "google_client_secret.json",
        "google_oauth_pending.json",
        "google_oauth.json",
        "webhook_subscriptions.json",
        ".env",
        ".op.env",
        "vault.key",
        "vault.json.enc",
        "bws_cache.json",
        "bws_cache.enc.json",
        "op_cache.json",
        "photon-sidecar.json",
        "proxy_token",
        ".netrc",
        "_netrc",
        ".pgpass",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
    }
)
_SENSITIVE_DIRS = tuple(
    tuple(d.split("/"))
    for d in (
        "mcp-tokens",
        "pairing",
        "platforms/pairing",
        "whatsapp/session",
        "platforms/whatsapp/session",
        "matrix/store",
        "platforms/matrix/store",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".azure",
        ".codex",
        ".config/gh",
        ".config/gcloud",
    )
)


def _copied_is_sensitive(path):
    name = path.name.lower()
    if name == ".env" or name.startswith(".env.") or name == ".envrc" or name in _SENSITIVE_NAMES:
        return True
    parts = tuple(p.lower() for p in path.parts)
    return any(parts[i : i + len(seq)] == seq for seq in _SENSITIVE_DIRS for i in range(len(parts)))


@functools.cache
def _is_sensitive():
    try:
        from hermes_cli.web_routers.files import _is_sensitive_path
    except Exception:
        return _copied_is_sensitive
    return _is_sensitive_path


def _home_relative(parts):
    return parts[2:] if len(parts) > 2 and parts[0] == "profiles" else parts


def _credential(parts):
    relative = _home_relative(parts)
    if relative[:2] == ("webapp", "session-token") or relative[:1] in {
        ("backend_migration",),
        ("backend_migration.json",),
    }:
        return True
    # config.yaml stays readable (plan decision 8), so only the folders above it are checked.
    if parts and parts[-1].lower() == "config.yaml":
        parts = parts[:-1]
    return bool(parts) and _is_sensitive()(PurePosixPath(*parts))


def _desktop_half(parts):
    relative = _home_relative(parts)
    if relative[:1] == ("desktop-plugins",):
        return True
    # A package's desktop half is its desktop/ folder or a plugin.js at its root (core desktop_source).
    return (
        len(relative) >= 3
        and relative[0] == "plugins"
        and (relative[2] == "desktop" or relative[2:] == ("plugin.js",))
    )


# Files the gateway imports or runs by itself: an enabled plugin's code, gateway hook handlers, cron scripts.
# skills/**/scripts stay writable: only the agent runs them, through the gated terminal.
_CODE_SUFFIXES = (".py", ".pyc", ".pth", ".so", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".sh")


def _gateway_code(parts):
    relative = _home_relative(parts)
    if relative[:1] in {("hooks",), ("scripts",)}:
        return True
    return (
        len(relative) >= 3
        and relative[0] == "plugins"
        and PurePosixPath(*relative).suffix.lower() in _CODE_SUFFIXES
    )


def _is_config(parts):
    return parts == ("config.yaml",) or (
        len(parts) == 3 and parts[0] == "profiles" and parts[2] == "config.yaml"
    )


def _load(data):
    value = yaml.safe_load(data) if data else None
    if value is not None and not isinstance(value, dict):
        raise ValueError
    return value or {}


def _names(config, section, key):
    value = config.get(section)
    value = value.get(key) if isinstance(value, dict) else None
    return {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()


def _config_change(old, new):
    try:
        before = _load(old)
    except (yaml.YAMLError, ValueError):
        before = {}
    try:
        after = _load(new)
    except (yaml.YAMLError, ValueError):
        return "config-unparseable"
    for section in ("plugins", "desktop_plugins"):
        if _names(after, section, "enabled") - _names(before, section, "enabled"):
            return section + ".enabled-gains-a-name"
    if _names(before, "plugins", "disabled") - _names(after, "plugins", "disabled"):
        return "plugins.disabled-loses-a-name"
    for section in ("dashboard", "webapp") + RUNS_CODE_SECTIONS:
        if before.get(section) != after.get(section):
            return section + "-changed"
    return None


def check_get(relative, scope):
    """None when ``get`` may read *relative* (to the scope root), else the reason."""
    if scope == "state" and _credential(PurePosixPath(relative).parts):
        return "credential-file"
    return None


def check_put(relative, scope, old=None, new=None):
    """None when ``put`` may write *relative*; with *new*, a config file's old and new bytes are compared."""
    parts = PurePosixPath(relative).parts
    if scope != "state":
        return "read-only-scope"
    if _credential(parts):
        return "credential-file"
    if _desktop_half(parts):
        return "desktop-plugin-path"
    if _gateway_code(parts):
        return "gateway-code-path"
    if new is not None and _is_config(parts):
        return _config_change(old, new)
    return None


HERMES = frozenset({"hermes", "/opt/hermes/.venv/bin/hermes"})
_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # core hermes_constants.PROFILE_ID_RE
HERMES_COMMANDS = frozenset(
    {
        "plugins",
        "profile",
        "config",
        "kanban",
        "send",
        "mcp",
        "skills",
        "auth",
        "quota",
        "cron",
        "webhook",
        "delegation",
        "status",
        "doctor",
        "version",
    }
)
# Actions that start an agent or a dispatcher in the pod (core main.py _AGENT_SUBCOMMANDS, kanban_parser.py).
AGENT_ACTIONS = {"cron": {"run", "tick"}, "kanban": {"dispatch", "daemon"}}
# Config that makes Hermes start a command: MCP stdio servers, shell hooks and their consent, quick commands.
# terminal.* stays settable (skills switch backends): every terminal call still passes the pre_tool_call gates.
RUNS_CODE_SECTIONS = ("mcp_servers", "mcp", "hooks", "hooks_auto_accept", "quick_commands")
ENABLING_CONFIG_PREFIXES = ("plugins.", "dashboard.", "webapp.", "desktop_plugins.") + tuple(
    s + "." for s in RUNS_CODE_SECTIONS
)
# The same settings as environment overrides, which `config set UPPER_KEY` writes to .env.
_ENABLING_ENV_PREFIXES = ("hermes_dashboard", "hermes_webapp", "hermes_accept_hooks")
_UPDATES = [
    "/opt/hermes/.venv/bin/python",
    "/opt/hermes-personal/hermes_kubernetes/mcp/updates.py",
]


def _positionals(tokens):
    """Tokens that are not options, without the ``-p/--profile`` pairs the core strips anywhere
    nor the slug of ``kanban --board``."""
    skip = False
    for token in tokens:
        if skip:
            skip = False
        # argparse also takes an abbreviation of --board (--b, --bo...).
        elif token in {"-p", "--profile"} or (len(token) > 2 and "--board".startswith(token)):
            skip = True
        elif not token.startswith("-"):
            yield token


def check_exec(argv, scope):
    """None when ``exec`` may run *argv*, else the reason."""
    if argv[:2] == _UPDATES and argv[2:3] in (["plan"], ["apply"]):
        return None if scope == "integration" else "updates-needs-integration-scope"
    if argv[0] not in HERMES:
        return "not-a-hermes-command"
    rest = argv[1:]
    while rest and rest[0].startswith("-"):
        if rest[0] in {"-p", "--profile"} and len(rest) > 1:
            profile, rest = rest[1], rest[2:]
        elif rest[0].startswith("--profile="):
            profile, rest = rest[0].partition("=")[2], rest[1:]
        elif rest[0] in {"--ignore-user-config", "--safe-mode"}:
            profile, rest = "default", rest[1:]
        else:
            return "hermes-option-not-allowed"
        # An invalid name is not consumed by the core, so the next token would become an option.
        if not _PROFILE.fullmatch(profile.strip().casefold()):
            return "invalid-profile"
    if not rest:
        return "hermes-command-required"
    command, rest = rest[0], rest[1:]
    # argparse prints help and exits before any action; tokens after `--` are positionals.
    asks_help = bool({"-h", "--help"} & set(rest[: rest.index("--")] if "--" in rest else rest))
    if command == "webapp" and asks_help:
        return None
    if command not in HERMES_COMMANDS:
        return "hermes-command-not-allowed"
    if asks_help:
        return None
    words = list(_positionals(rest))
    action = words[0] if words else None
    if action in AGENT_ACTIONS.get(command, ()):
        return "runs-an-agent"
    if command == "plugins":
        if action == "enable" or words[:2] == ["pack", "install"]:
            return "plugin-enable"
        # Neither flag is an interactive prompt a non-tty may answer; any --e… abbreviates --enable.
        if action == "install" and (
            "--no-enable" not in rest or any(t.startswith("--e") for t in rest)
        ):
            return "plugin-install-needs-no-enable"
    if command == "mcp" and action in {"add", "install"}:
        return "mcp-server-registration"
    if command == "config":
        if action == "edit":
            return "config-edit"
        if action in {"set", "unset"}:
            key = words[1].strip().lower() if len(words) > 1 else ""
            if not key:
                return "config-key-required"
            if key.startswith(_ENABLING_ENV_PREFIXES) or any(
                key == prefix[:-1] or key.startswith(prefix) for prefix in ENABLING_CONFIG_PREFIXES
            ):
                return "config-key-not-allowed"
    return None
