"""
Remove secrets from text before it is stored in memory.

Tool output and pasted text often hold keys and passwords (a printed .env, a
connection string), and memory is kept for a long time on a server. The
values of configured keys, well-known token formats, private keys and
`password = ...` style assignments are replaced with "[redacted]". This is a
best effort: a secret that looks like ordinary text can't be recognised.
"""

import os
import re

MARK = "[redacted]"

# Tool arguments are saved as JSON strings, where a secret can directly follow an escaped \\n
_TOKENS = re.compile(r"""(?x)
    (?:\b|(?<=\\[nrt]))(?: sk-[A-Za-z0-9_-]{16,}                          # OpenAI, Anthropic, OpenRouter
        | (?:gsk|sk_live|sk_test|rk_live)_[A-Za-z0-9]{16,}  # Groq, Stripe
        | gh[pousr]_[A-Za-z0-9]{30,} | github_pat_[A-Za-z0-9_]{30,} | glpat-[A-Za-z0-9_-]{16,}
        | sb_secret_[A-Za-z0-9_-]{16,} | hf_[A-Za-z0-9]{20,} | npm_[A-Za-z0-9]{30,}
        | (?:AKIA|ASIA)[A-Z0-9]{16}\b | AIza[A-Za-z0-9_-]{30,}
        | tvly-[A-Za-z0-9_-]{16,} | xox[abposr]-[A-Za-z0-9-]{10,}
        | eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+  # JWT
    )""")
# Stops before a quote (or its escape), so JSON held in a string stays valid
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[^\"']*?"
                          r"(?:-----END [A-Z ]*PRIVATE KEY-----|(?=\\?[\"'])|\Z)")
_URL_PASSWORD = re.compile(r"([a-z][a-z0-9+.-]{0,20}://[^\s/:@\"'\\]*:)[^\s/@\"'\\]+(?=@)")

_NAME = r"(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?key|private[_-]?key|token|password|passwd|pwd)"
_VALUE = r"(?![\w.]*\()[^\s\"'\\(){}<>\[\],;]"
# name = value, "name": "value", name is value: any case when the value has a digit...
_ASSIGNED = re.compile(rf"(?i)([\w-]{{0,40}}{_NAME}\\?[\"']?(?:\s*[:=]\s*|\s+is\s+)\\?[\"']?)"
                       rf"(?=[^\s\"'\\]*\d){_VALUE}{{8,}}")
# ... and .env style NAME=value whatever the value is
_ENV_LINE = re.compile(r"((?<![A-Z0-9_])[A-Z0-9_]{0,60}(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PWD)=\\?[\"']?)" + _VALUE + "{8,}")


def _configured() -> list[str]:
    values = {v for k, v in os.environ.items()
              if re.search(r"(KEY|SECRET|TOKEN|PASSWORD)$", k.upper()) and len(v) >= 12}
    return sorted(values, key=len, reverse=True)


def redact(text: str) -> str:
    for value in _configured():
        text = text.replace(value, MARK)
    text = _PRIVATE_KEY.sub(MARK, text)
    text = _TOKENS.sub(MARK, text)
    text = _URL_PASSWORD.sub(rf"\1{MARK}", text)
    text = _ENV_LINE.sub(rf"\1{MARK}", text)
    return _ASSIGNED.sub(rf"\1{MARK}", text)


def redact_content(content):
    """`redact` for message content: strings, and dicts or lists of them."""
    if isinstance(content, str):
        return redact(content)
    if isinstance(content, list):
        # Claude signs its thinking and rejects a changed block, so drop those instead
        return [redact_content(item) for item in content if not _tainted_thinking(item)]
    if isinstance(content, dict):
        return {k: v if k in ("signature", "data") else
                MARK if isinstance(v, str) and redact(f"{k}: {v}") != f"{k}: {v}" and redact(v) == v
                else redact_content(v) for k, v in content.items()}
    return content


def _tainted_thinking(item) -> bool:
    return (isinstance(item, dict) and item.get("type") == "thinking"
            and redact(str(item.get("thinking") or "")) != str(item.get("thinking") or ""))


def clean_fact(fact: dict) -> dict | None:
    """An extracted fact ready to store, or None if it's empty or a secret."""
    key, value, confidence = fact.get("key"), fact.get("value"), fact.get("confidence")
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    key, value = str(key or "").strip(), "" if value is None else str(value).strip()
    if not key or not value or redact(f"{key}: {value}") != f"{key}: {value}":
        return None
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = 0.75
    return {**fact, "key": key, "value": value, "confidence": max(0.0, min(1.0, float(confidence)))}
