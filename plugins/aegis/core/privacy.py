"""The outbound boundary: nothing goes to the model without passing through here.

``redact`` masks what looks like a secret or a contact detail. ``is_sensitive`` says do
not send this at all; the caller then takes its fallback.
"""

from __future__ import annotations

import re
import unicodedata

_WORDS = re.compile(
    r"(?i)api[_ -]?key|access[_ -]?token|authorization\s*:|bearer\s+[a-z0-9._-]{8,}|password|passwd|"
    r"client[_ -]?secret|secret[_ -]?(?:access[_ -]?)?key|session[_ -]?cookie|private[_ -]?key|"
    r"BEGIN [A-Z ]{0,40}PRIVATE KEY|\bcvv\b|\bssn\b|credit[_ -]?card|card[_ -]?number"
)
# a quoted value may hold spaces; an unclosed quote runs to the end, so a scan stays linear.
# A quote before a space closes the argument instead: grep "DB_PASSWORD=" .env
_QUOTED = r"(?:\"(?!\s)(?:\\[\s\S]|[^\"\\])*\\?(?:\"|\Z)|'(?!\s)[^']*(?:'|\Z))"
# an env var name carries the secret's word in the middle: AWS_SECRET_ACCESS_KEY, DB_PASSWORD
_ASSIGNED = re.compile(
    r"(?<=[A-Za-z0-9])[_-]"
    r"(?:SECRET\w{0,40}|API[_-]?KEY|KEY|TOKEN|PASSWORD|PASSWD|CREDENTIALS?|AUTH)\s*[:=]\s*"
    rf"{_QUOTED}?\S*",
    re.IGNORECASE,
)
# here only `=` counts: `token: 5` and `first-pass: ok` are common prose, and $PWD is a folder
_BARE = re.compile(
    r"(?<![A-Za-z0-9])((?:PG)?(?:SECRET|TOKEN|PASSWORD|PASSWD|PASS)|(?<=_)PWD"
    rf"|(?-i:[A-Z0-9]{{0,40}}(?:KEY|TOKEN|SECRET)))=(?=[^\s&]){_QUOTED}?[^\s&]*",
    re.IGNORECASE,
)
_JSON = re.compile(
    r"([\"'][\w-]{0,40}(?:token|secret|password|passwd|pass|pwd)(?P<k>\\{0,3}[\"'])\s*:\s*"
    # a quote unlike the key's, before a space, closes a shell argument: grep '"password":' f
    r"(?:(?=(?P=k))|(?!\\{0,3}[\"']\s))(?P<e>\\{1,3})?(?P<q>[\"']))"
    # JSON inside a string closes with the same escaped quote that opened the value
    r"(?(e)(?:(?!(?<!\\)(?P=e)(?P=q))[^\n])+|(?:\\.|(?!(?P=q))[^\\\n])+)",
    re.IGNORECASE,
)
# --token VALUE, --registry-pass=VALUE and -H 'X-Token: VALUE'
_NAMED = re.compile(
    r"((?<!\S)(?:--(?:[\w-]{0,40}-)?(?:token|secret|password|passwd|pass)"
    r"(?:[ \t]{0,8}[=:][ \t]{0,8}|[ \t]{1,8}(?![=:-]))"
    r"|(?:-H|--header)[ \t=]{0,8}(?P<h>[\"'])?(?:[\w-]{0,40}-)?(?:token|secret|key)[ \t]{0,8}:[ \t]{0,8})"
    r"(?:[\"'](?!\s))?)(?:(?(h)(?:(?!(?P=h))[^\n])+|(?!))"
    r"|(?<=\")(?:\\[\s\S]|[^\"\\])+|(?<=')[^']+|[^\s\"']+)",
    re.IGNORECASE,
)
# curl -u user:password (not docker's -u 1000:1000) and scheme://user:password@host
_LOGIN = re.compile(
    r"((?<!\S)(?:-[a-zA-Z]{0,8}u|--user)(?:[ \t]{1,8}|=)?(?P<q>['\"])?)"
    r"(?!\d+:\d+(?!\S))[^\s:'\"]+:(?(q)(?:(?!(?P=q)).)+|[^\s'\"]+)"
)
# mysql takes -p glued to the password; sshpass, docker login and redis-cli take it either way
_OPTION = re.compile(
    r"(\b(?:mysql|mariadb)[\w-]{0,20}\b[^\n|;&]{0,200}?\s-p|\bsshpass\s{1,8}-p\s{0,8}"
    r"|\blogin\b[^\n|;&]{0,200}?\s-p[ \t=]{0,8}|\bredis-cli\b[^\n|;&]{0,200}?\s-a[ \t]{0,8})"
    rf"(?=\S){_QUOTED}?\S*"
)
_USERINFO = re.compile(r"(://)[^\s/:@]*:[^\s/@]+(?=@)")
# shortcut: a list of known forms, so a credential in another form still passes; upgrade with a
# secret scanner if one leaks
_VALUES = (_BARE, _JSON, _NAMED, _LOGIN, _OPTION, _USERINFO)
_TOKENS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|eyJ(?:(?!-eyJ)[\w-]){10,}\.[\w-]{10,}\.[\w-]{5,})\b"
)
_EMAIL = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
)
_INTL_PHONE = re.compile(r"(?<![\d+])\+\d{1,3}[\s.-]?(?:\d[\s.-]?){7,13}\d(?!\d)")
_CARD = re.compile(r"(?<![\d.-])(?:\d[ -]?){12,18}\d(?![\d.-])")
_HEX = re.compile(r"\b[a-fA-F0-9]{32,}\b")
_LONG = re.compile(r"(?<![\w+/=-])[A-Za-z0-9+/_-]{32,}={0,2}(?![\w+/=-])")
# a UPS tracking number's digits look like a phone number; hold it aside while masking
_TRACKING = re.compile(r"\b1Z[0-9A-Z]{16}\b", re.IGNORECASE)


def normalize(text: str) -> str:
    """NFKC fold, then drop invisible and control characters (keeping newline and tab)."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if c in "\n\t" or unicodedata.category(c) not in ("Cf", "Cc"))


def is_sensitive(text: str) -> bool:
    probe = normalize(text)
    return any(rx.search(probe) for rx in (_WORDS, _ASSIGNED, _TOKENS, *_VALUES))


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _card(match: "re.Match[str]") -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[card]" if 13 <= len(digits) <= 19 and _luhn(digits) else match.group(0)


def _long(match: "re.Match[str]") -> str:
    run = match.group(0)
    mixed = (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    )
    return "[secret]" if mixed else run


def redact(text: str, limit: int = 4000) -> str:
    """Mask secrets and contacts, then cap the length by cutting out the middle."""
    held = []

    def hold(match: "re.Match[str]") -> str:
        held.append(match.group(0))
        return f"\x00T{len(held) - 1}\x00"

    out = _TRACKING.sub(hold, normalize(text))
    out = _TOKENS.sub("[secret]", out)
    # before _ASSIGNED, which would take only the first word of a quoted 'X-Token: VALUE' header
    out = _NAMED.sub(r"\1[secret]", out)
    out = _ASSIGNED.sub(
        lambda m: re.split(r"[:=]", m.group(0), maxsplit=1)[0].rstrip() + "=[secret]", out
    )
    out = _BARE.sub(r"\1=[secret]", out)
    for rx in _VALUES[1:]:
        out = rx.sub(r"\1[secret]", out)
    out = _HEX.sub("[hex]", out)  # before _LONG, so a digest stays a digest
    out = _LONG.sub(_long, out)
    out = _CARD.sub(_card, out)  # before the phone rules, or a spaced card is shredded
    out = _EMAIL.sub("[email]", out)
    out = _PHONE.sub("[phone]", out)
    out = _INTL_PHONE.sub("[phone]", out)
    for i, value in enumerate(held):
        out = out.replace(f"\x00T{i}\x00", value)
    if len(out) > limit:
        half = max(limit, 0) // 2
        out = out[:half] + "\n[…]\n" + (out[-half:] if half else "")
    return out
