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
    r"BEGIN [A-Z ]*PRIVATE KEY|\bcvv\b|\bssn\b|credit[_ -]?card|card[_ -]?number"
)
# an env var name carries the secret's word in the middle: AWS_SECRET_ACCESS_KEY, DB_PASSWORD
_ASSIGNED = re.compile(
    r"\b[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)*[_-]"
    r"(?:SECRET\w*|API[_-]?KEY|KEY|TOKEN|PASSWORD|PASSWD|CREDENTIALS?|AUTH)\s*[:=]\s*\S*",
    re.IGNORECASE,
)
_TOKENS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,})\b"
)
_EMAIL = re.compile(r"\b[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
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
    return bool(_WORDS.search(probe) or _ASSIGNED.search(probe) or _TOKENS.search(probe))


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
    out = _ASSIGNED.sub(
        lambda m: re.split(r"[:=]", m.group(0), maxsplit=1)[0].rstrip() + "=[secret]", out
    )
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
