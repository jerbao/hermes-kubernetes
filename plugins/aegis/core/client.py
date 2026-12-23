"""Typed questions in, validated answers out. One request per call, fail-open for callers.

Three question shapes: ``choice`` (one of a closed set), ``score`` (a level on an ordered
rubric) and ``noul`` (probability of yes). The model never writes text. Every reply is
checked against the question that was asked; anything surprising becomes a ``DecisionError``
so the caller takes its fallback instead of acting on junk.
"""

from __future__ import annotations

import http.client
import json
import math
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

from . import keystore
from ..fundamentum.config import setting

ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
PRIMARY_MODEL = "microsoft/microsoft-decision-1"
BACKUP_MODEL = "typesafe/jev-1.14"
DEFAULT_MODEL = PRIMARY_MODEL
PROVIDER = "openrouter"
USER_AGENT = "aegis/0.1"

MAX_STATE_CHARS = 60_000
MAX_REPLY_BYTES = 1_000_000
MAX_CHOICE_OPTIONS = 255
MAX_SCORE_LEVELS = 10
MIN_CRITERIA = 2
QUESTION_TYPES = ("choice", "score", "noul")

SUM_TOLERANCE = 0.02  # a distribution must add up to 1 within this
ARGMAX_TOLERANCE = 0.02  # the chosen option may trail the top by this much
RETRYABLE = {
    "rate_limited",
    "overloaded",
    "network",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
}

State = Union[str, Mapping[str, Any], Sequence[Any]]
Transport = Callable[[bytes, Dict[str, str], float], bytes]


class DecisionError(RuntimeError):
    """Anything that means: do not trust or use this result."""

    def __init__(self, code: str, detail: str = "", retry_after: Optional[float] = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.retry_after = retry_after
        self.invariant: Optional[str] = None  # set when a reply contradicts itself


# -- question builders and shape checks --------------------------------------------------


def choice(instructions: Any, criteria: Mapping[str, Any]) -> Dict[str, Any]:
    if len(criteria) < MIN_CRITERIA:
        raise ValueError("a choice needs at least two options")
    return {"type": "choice", "instructions": instructions, "criteria": dict(criteria)}


def score(instructions: Any, levels: Sequence[Any]) -> Dict[str, Any]:
    if len(levels) < MIN_CRITERIA:
        raise ValueError("a score needs at least two levels")
    return {"type": "score", "instructions": instructions, "criteria": list(levels)}


def noul(instructions: Any, criteria: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    question: Dict[str, Any] = {"type": "noul", "instructions": instructions}
    if criteria is not None:
        question["criteria"] = dict(criteria)
    return question


def _filled(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, (Mapping, list, tuple)) and bool(value)


def _words(text: Any) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in str(text).lower()).split())


def _clip(value: Any, width: int = 60) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= width else text[: width - 3] + "..."


def check_question(name: str, question: Any) -> Dict[str, Any]:
    """The question in the shape the API reads, or ValueError saying what is wrong."""
    label = f'question "{_clip(name)}"'
    if not isinstance(question, Mapping):
        raise ValueError(f"{label} must be an object with a type and instructions")
    kind = question.get("type")
    if kind not in QUESTION_TYPES:
        raise ValueError(
            f"{label} has type {_clip(kind)!r}; use one of {', '.join(QUESTION_TYPES)}"
        )
    text = question.get("instructions")
    if not _filled(text):
        raise ValueError(f"{label} has no instructions")
    if isinstance(text, str) and _words(text) == _words(name):
        raise ValueError(f"{label} asks nothing: its instructions only repeat its own name")
    criteria = question.get("criteria")

    if kind == "noul":
        if criteria is None:
            return {"type": kind, "instructions": text}
        if (
            not isinstance(criteria, Mapping)
            or not criteria
            or not {str(k) for k in criteria} <= {"true", "false"}
        ):
            raise ValueError(f'{label}: noul criteria are {{"true": ..., "false": ...}} or nothing')
        for side, meaning in criteria.items():
            if not _filled(meaning):
                raise ValueError(f"{label}: noul criterion {side!r} is empty")
        return {
            "type": kind,
            "instructions": text,
            "criteria": {str(k): v for k, v in criteria.items()},
        }

    wanted = Mapping if kind == "choice" else list
    if not isinstance(criteria, wanted) or len(criteria) < MIN_CRITERIA:
        raise ValueError(f"{label}: a {kind} needs at least {MIN_CRITERIA} criteria")
    if kind == "choice":
        if len(criteria) > MAX_CHOICE_OPTIONS:
            raise ValueError(f"{label}: {len(criteria)} options; at most {MAX_CHOICE_OPTIONS}")
        return {"type": kind, "instructions": text, "criteria": dict(criteria)}
    if len(criteria) > MAX_SCORE_LEVELS:
        raise ValueError(f"{label}: {len(criteria)} levels; at most {MAX_SCORE_LEVELS}")
    if not all(_filled(level) for level in criteria):
        raise ValueError(f"{label}: a score level is empty")
    return {"type": kind, "instructions": text, "criteria": list(criteria)}


def check_questions(questions: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    if not isinstance(questions, Mapping):
        raise ValueError("questions must be an object of name -> question")
    return {str(name): check_question(str(name), q) for name, q in questions.items()}


# -- connection pool: one keep-alive socket per origin -----------------------------------

_POOL: Dict[Any, http.client.HTTPConnection] = {}
_POOL_LOCK = threading.Lock()


def _origin(url: str) -> Any:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.netloc, parts.path or "/"


def _http(body: bytes, headers: Dict[str, str], timeout: float, url: str = ENDPOINT) -> bytes:
    scheme, host, path = _origin(url)
    for attempt in (0, 1):  # a pooled socket may have been closed by the server: retry once fresh
        with _POOL_LOCK:
            conn = _POOL.pop((scheme, host), None) if attempt == 0 else None
        reused = conn is not None
        if conn is None:
            cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            conn = cls(host, timeout=timeout)
        try:
            if reused:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read(MAX_REPLY_BYTES + 1)
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            # a timeout already spent the caller's budget, and the server may have billed the request
            if reused and not isinstance(exc, TimeoutError):
                continue
            raise DecisionError("timeout" if isinstance(exc, TimeoutError) else "network") from None
        if len(data) > MAX_REPLY_BYTES:
            conn.close()
            raise DecisionError("malformed", "reply too large")
        if response.status == 200:
            with _POOL_LOCK:
                _POOL[(scheme, host)] = conn
            return data
        conn.close()
        raise _status_error(response.status, response.getheader("retry-after"))
    raise DecisionError("network")


def _status_error(status: int, retry_after: Optional[str]) -> DecisionError:
    wait: Optional[float] = None
    try:
        wait = float(retry_after) if retry_after is not None else None
    except ValueError:
        pass
    code = {429: "rate_limited", 529: "overloaded"}.get(status, f"http_{status}")
    return DecisionError(code, retry_after=wait)


# -- reply validation ---------------------------------------------------------------------


def _contradiction(name: str, invariant: str, detail: str) -> DecisionError:
    error = DecisionError("invalid_response", f"{name}: {detail}")
    error.invariant = invariant
    return error


def _unit(value: Any, what: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0.0 <= value <= 1.0
    ):
        raise DecisionError("malformed", f"{what} is not a number in [0, 1]")
    return float(value)


def _spread(name: str, raw: Any, keys: Sequence[str], invariant: str) -> Dict[str, float]:
    if not isinstance(raw, Mapping) or {str(k) for k in raw} != set(keys):
        raise _contradiction(
            name, invariant, "the probabilities do not cover exactly the options asked"
        )
    out = {str(k): _unit(v, f"{name}.probabilities[{k}]") for k, v in raw.items()}
    if abs(sum(out.values()) - 1.0) > SUM_TOLERANCE:
        raise _contradiction(
            name, invariant, f"probabilities add up to {sum(out.values()):.3f}, not 1"
        )
    return out


def _check_answer(name: str, question: Mapping[str, Any], answer: Any) -> Dict[str, Any]:
    if not isinstance(answer, Mapping) or answer.get("type") != question["type"]:
        raise DecisionError("malformed", f"answer {name} has the wrong type")
    kind = question["type"]
    if kind == "noul":
        return {"type": kind, "noul": _unit(answer.get("noul"), f"{name}.noul")}

    if kind == "choice":
        options = list(question["criteria"])
        picked = answer.get("choice")
        if not isinstance(picked, str) or picked not in options:
            raise DecisionError("malformed", f"answer {name} chose an option that was not offered")
        spread = _spread(name, answer.get("probabilities"), options, "choice_probability_key_set")
        if spread[picked] < max(spread.values()) - ARGMAX_TOLERANCE:
            raise _contradiction(name, "choice_is_argmax", f"chose {picked} below the top option")
        return {
            "type": kind,
            "choice": picked,
            "probabilities": spread,
            "confidence": _unit(answer.get("confidence"), f"{name}.confidence"),
        }

    levels = len(question["criteria"])
    value = answer.get("score")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DecisionError("malformed", f"answer {name} has no numeric score")
    if not -0.5 <= value <= levels - 0.5:
        raise DecisionError("malformed", f"answer {name} scored off the rubric")
    raw = answer.get("probabilities")
    spread: Dict[int, float] = {}
    if isinstance(raw, Mapping) and raw:
        keys = [str(k) for k in raw]
        if not all(k.isdigit() and int(k) < levels for k in keys):
            raise _contradiction(
                name, "score_distribution_on_rubric", "a level is outside the rubric"
            )
        checked = _spread(name, raw, sorted(keys, key=int), "score_distribution_mass")
        spread = {int(k): v for k, v in checked.items()}
        mean = sum(level * p for level, p in spread.items())
        if abs(mean - value) > 0.05 * max(1, levels - 1):
            raise _contradiction(
                name,
                "score_matches_its_distribution",
                f"score {value} against a distribution averaging {mean:.2f}",
            )
    return {
        "type": kind,
        "score": float(value),
        "probabilities": spread,
        "spread_reported": bool(spread),
        "confidence": _unit(answer.get("confidence", 1.0), f"{name}.confidence"),
    }


# -- the call ------------------------------------------------------------------------------


def ask(
    state: State,
    questions: Mapping[str, Mapping[str, Any]],
    *,
    timeout: float = 6.0,
    retries: int = 1,
    model: Optional[str] = None,
    backup_model: Optional[str] = None,
    api_key: Optional[str] = None,
    transport: Optional[Transport] = None,
    patient: bool = False,
) -> Dict[str, Any]:
    """Every question against one state, in a single request.

    ``timeout`` is a wall-clock budget across retries. ``patient`` (batch jobs) waits out a
    server ``retry-after`` inside that budget; a live caller never does.
    """
    if not questions:
        raise ValueError("no questions")
    checked = check_questions(questions)
    key = api_key or keystore.resolve()
    if not key and transport is None:
        raise DecisionError("no_key", f"set {keystore.ENV_VAR}")
    encoded = (
        state if isinstance(state, str) else json.dumps(state, separators=(",", ":"), default=str)
    )
    if len(encoded) > MAX_STATE_CHARS:
        raise DecisionError("state_too_large")

    primary = model or setting("AEGIS_MODEL") or PRIMARY_MODEL
    fallback = (
        backup_model or setting("AEGIS_BACKUP_MODEL") or (BACKUP_MODEL if model is None else None)
    )
    models_to_try = [primary]
    if fallback and fallback != primary:
        models_to_try.append(fallback)

    send = transport or _http
    started = time.monotonic()
    raw = None
    last_error = None

    MODEL_FALLBACK_ERRORS = {
        "timeout",
        "http_400",
        "http_404",
        "http_500",
        "http_502",
        "http_503",
        "overloaded",
        "rate_limited",
    }

    for candidate_idx, candidate_model in enumerate(models_to_try):
        if candidate_idx > 0 and (
            last_error is None or last_error.code not in MODEL_FALLBACK_ERRORS
        ):
            break
        body = json.dumps(
            {"state": state, "model": candidate_model, "questions": checked},
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if key:
            headers["Authorization"] = f"Bearer {key}"

        # If we have a backup model queued, partition timeout so primary cannot starve backup
        has_backup = candidate_idx == 0 and len(models_to_try) > 1
        reserve_for_backup = (
            3.0 if has_backup and timeout >= 6.0 else (timeout * 0.5 if has_backup else 0.0)
        )

        attempt = 0
        model_succeeded = False
        while True:
            remaining_total = timeout - (time.monotonic() - started)
            if remaining_total <= 0.05:
                raise last_error or DecisionError("timeout")
            # Cap primary attempt to leave room for the backup model
            call_timeout = (
                max(0.5, remaining_total - reserve_for_backup) if has_backup else remaining_total
            )
            try:
                raw = send(body, headers, call_timeout)
                model_succeeded = True
                break
            except DecisionError as error:
                last_error = error
                # Non-retryable request/auth errors must fail immediately across all models
                if error.code not in RETRYABLE and error.code not in MODEL_FALLBACK_ERRORS:
                    raise
                attempt += 1
                if error.code not in RETRYABLE or attempt > retries:
                    break
                left = max(0.0, timeout - (time.monotonic() - started) - 0.1)
                pause = min(0.25 * attempt, left)
                if patient and error.retry_after is not None:
                    if error.retry_after > left:
                        raise
                    pause = error.retry_after
                time.sleep(pause)

        if model_succeeded and raw is not None:
            break

    if raw is None:
        raise last_error or DecisionError("network")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise DecisionError("malformed", "reply is not JSON") from None
    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, dict):
        raise DecisionError("malformed", "reply has no answers")
    result = {name: _check_answer(name, q, answers.get(name)) for name, q in checked.items()}
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    tokens = usage.get("input_tokens")
    model_seen = payload.get("model")
    return {
        "answers": result,
        "usage": usage,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "answered_by": model_seen if isinstance(model_seen, str) and model_seen else None,
        "input_tokens": int(tokens)
        if isinstance(tokens, (int, float))
        and not isinstance(tokens, bool)
        and math.isfinite(tokens)
        and tokens >= 0
        else None,
        "provider": PROVIDER,
    }
