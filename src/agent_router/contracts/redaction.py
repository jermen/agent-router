"""Credentials taken out of text before any model is shown it, and the size of text in tokens.

What is read for a run (a ticket, a comment, a document) is written by people,
and people paste credentials. Whatever looks like one is replaced before the
text becomes a context item, and the item says how many were. The patterns
err on the side of taking out too much: a value lost from a ticket costs a
question, a key that reached a model cannot be called back.

Nothing here is a guarantee. A credential in no known shape, without a name
before it, stays; that is why every item is labelled with the project's
ceiling of sensitivity and reaches only models eligible for it.
"""

from __future__ import annotations

import re

MARK = "[redacted]"

#: Whole blocks first, then values of a known shape, then a value named as a secret.
_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_SHAPES = re.compile(
    "|".join(
        (
            r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
            r"\bgh[pousr]_[A-Za-z0-9]{30,255}\b",
            r"\bgithub_pat_[A-Za-z0-9_]{22,255}\b",
            r"\bglpat-[A-Za-z0-9_-]{20,}",
            r"\bxox[abposr]-[A-Za-z0-9-]{10,}",
            r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}",
            r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
        )
    )
)
#: ``Authorization: Bearer …`` and its kin: the scheme stays, everything after it goes,
#: to the end of the line or of a quotation. A value of several parameters
#: (``Digest username="…", response="…"``, ``AWS4-HMAC-SHA256 Credential=…,
#: Signature=…``) is one credential.
_SCHEME = r"(?:bearer|basic|token|digest|negotiate|ntlm|hoba|mutual|aws4-hmac-sha256)[ \t]+"
_HEADER = re.compile(
    rf"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=][ \t]*(?:(\")|(')|)(?:{_SCHEME})?)"
    # A value taken out already stays as it is.
    rf"(?![ \t]*(?:{_SCHEME})?\[redacted\])"
    # Quoted: to the quote it was opened with. Not quoted: to the end of the line.
    r"(?(2)(?:\\.|[^\r\n\"\\])+|(?(3)(?:\\.|[^\r\n'\\])+|[^\r\n]+))"
)
#: ``password: …``, ``db_password=…``, ``"x-api-key": "…"``: the name stays, the value goes.
#: A name ends in one of these words; whatever it begins with (``aws_secret_access_key``).
_NAMED = re.compile(
    r"(?i)\b([\w.-]*?(?:password|passwd|passphrase|secret|client[_-]?secret|token"
    r"|access[_-]?token|refresh[_-]?token|api[_-]?key|access[_-]?key|secret[_-]?key"
    r"|private[_-]?key)"
    r"[\"']?\s*[:=]\s*)(\[redacted\]|\"[^\"\n]*\"|'[^'\n]*'|[^\s,;}\]]+)"
)
#: ``https://user:password@host``: the user stays, the password goes.
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)@")


def redact(text: str) -> tuple[str, int]:
    """The text with whatever looks like a credential replaced, and how many were."""
    count = 0

    def whole(_: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return MARK

    def after_name(match: re.Match[str]) -> str:
        # What follows the name: the value, quoted or not. One already taken out stays.
        nonlocal count
        value = match.group(2) if match.re.groups >= 2 else ""
        if value.strip("\"'") in ("", MARK):
            return match.group(0)
        count += 1
        quote = value[0] if value[:1] in ("'", '"') else ""
        return f"{match.group(1)}{quote}{MARK}{quote}"

    def header(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{match.group(1)}{MARK}"

    def userinfo(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{match.group(1)}{MARK}@"

    text = _BLOCK.sub(whole, text)
    text = _SHAPES.sub(whole, text)
    text = _HEADER.sub(header, text)
    text = _NAMED.sub(after_name, text)
    text = _USERINFO.sub(userinfo, text)
    return text, count


def tokens(text: str) -> int:
    """How many tokens a text is at most, as a budget counts them: its bytes in UTF-8.

    No model's tokenizer is at hand, and a budget must not be exceeded by a
    count that was too low. A byte-level tokenizer gives every token at least
    one byte, so no text is more tokens than it has bytes, whatever it holds
    (an average such as three bytes a token is not a bound: a run of letters
    and digits that alternate is a token a character). Prose is counted at
    about four times what it is; that is the price of a bound.
    """
    return len(text.encode("utf-8", "replace"))
