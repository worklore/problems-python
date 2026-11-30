"""Secret and email masking for everything that leaves for problems.dev.

Two pattern sets run in order:

1. The client-side patterns of @problemsdev/sdk 0.0.5 (redact.ts), ported
   as they are, so nothing leaves less masked than the Node SDK sends it.
2. A few broader patterns first written for worklore.dev's MCP log masking:
   ASIA keys, aws_secret_access_key, longer sk- keys with "_", Stripe pk_,
   Telegram bot tokens, any-case "bearer", auth_token and client_secret.

Then email addresses are masked, as the SDK does for feedback text.

The text is attacker-sized, so every pattern stays linear: an unbounded
repeat starts after a literal prefix. Mask BEFORE truncating: a key cut in
half no longer matches.

Neither pass is a complete filter for personal data. Pass your own
`before_send` / `before_feedback` hook to the Reporter for anything specific
to your product.
"""
import re

REDACTED = "[REDACTED]"

# @problemsdev/sdk 0.0.5 redact.ts, in the same order. A `keep` group is left
# in place and only what follows it is masked.
_SDK = [re.compile(p, f) for p, f in (
    (r"\b[Bb]earer\s+[A-Za-z0-9._-]+", 0),
    (r"\bpvk_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])", 0),
    (r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", 0),
    (r"\bsk-[A-Za-z0-9]{16,}", 0),
    (r"\bsk-ant-[A-Za-z0-9-]{16,}", 0),
    (r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}", 0),
    (r"\bwhsec_[A-Za-z0-9+/=]{16,}", 0),
    (r"\bgithub_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])", 0),
    (r"\bgh[pousr]_[A-Za-z0-9]{20,}", 0),
    (r"\bAKIA[0-9A-Z]{16}\b", 0),
    (r"\bAIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])", 0),
    (r"\bxox[baprs]-[A-Za-z0-9-]{10,}", 0),
    (r"-----BEGIN (?P<kind>[A-Z0-9 ]{0,40})PRIVATE KEY-----[A-Za-z0-9+/=\s]*"
     r"(?:-----END (?P=kind)PRIVATE KEY-----)?", 0),
    (r"\b(?P<keep>[a-z][a-z0-9+.-]{0,20}://[^\s:@/]{1,256}:)[^\s@/]{1,256}(?=@)", re.I),
    (r"(?<![A-Za-z0-9])(?P<keep>(?:api[_-]?key|secret|password|passwd|token|access[_-]?token|private[_-]?key)"
     r"(?:[_-][A-Za-z0-9]+){0,3}[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&]{8,}", re.I),
)]

# Broader patterns (from worklore.dev's log masking) for what the SDK's set
# lets through.
_EXTRA = [re.compile(p, f) for p, f in (
    (r"\bASIA[0-9A-Z]{16}\b", 0),
    (r"(?P<keep>aws_secret_access_key\s*[=:]\s*[\"']?)[A-Za-z0-9/+=]{40}", re.I),
    (r"\bsk-[A-Za-z0-9_-]{32,}", 0),
    (r"\b[rsp]k_(?:live|test)_[A-Za-z0-9]{20,}", 0),
    (r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b", 0),
    (r"\bbearer\s+[A-Za-z0-9._~+/=-]{20,}", re.I),
    (r"(?P<keep>\b(?:auth[_-]?token|client[_-]?secret)\b\s*[=:]\s*[\"']?)[A-Za-z0-9_\-./+=]{8,}", re.I),
)]

# Bounded on both sides of the @, so it stays linear on long text.
_EMAIL = re.compile(r"[\w.%+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){0,8}\.[A-Za-z]{2,24}")


def _replace(m):
    return (m.groupdict().get("keep") or "") + REDACTED


def redact(text):
    """`text` with secret-shaped runs replaced by [REDACTED]. Email addresses
    are left alone (as in the SDK's redact)."""
    for rx in _SDK:
        text = rx.sub(_replace, text)
    for rx in _EXTRA:
        text = rx.sub(_replace, text)
    return text


def scrub(text):
    """Secrets and email addresses masked. The one rule for everything that
    leaves: error text, operation names and feedback alike. Never raises."""
    try:
        return _EMAIL.sub(REDACTED, redact(str(text or "")))
    except Exception:
        return REDACTED
