"""What the operations server's put and get accept. Pure functions over relative path parts."""

import functools
from pathlib import PurePosixPath

import yaml

# Copy of hermes_cli/web_routers/files.py _is_sensitive_path (core v1.0.0), used when the core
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
    for section in ("dashboard", "webapp"):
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
    if new is not None and _is_config(parts):
        return _config_change(old, new)
    return None
