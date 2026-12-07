"""Secret-shaped test values, built at runtime from fragments.

Nothing here is a literal token: the repo is public and scanned (pre-commit gitleaks, CI
secrets job, GitHub push protection), so every value is assembled from pieces and random
characters with a fixed seed. Never paste a real or generated token into a test file.
"""

from __future__ import annotations

import base64
import json
import random
import string
from collections.abc import Callable

ALNUM = string.ascii_letters + string.digits


def _rand(rng: random.Random, alphabet: str, n: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(n))


def _mixed(rng: random.Random, n: int) -> str:
    """Random alphanumerics with at least one upper, lower and digit."""
    while True:
        s = _rand(rng, ALNUM, n)
        if (
            any(c.isupper() for c in s)
            and any(c.islower() for c in s)
            and any(c.isdigit() for c in s)
        ):
            return s


def github_pat(rng: random.Random) -> str:
    return "gh" + "p_" + _mixed(rng, 36)


def aws_access_key(rng: random.Random) -> str:
    return "AK" + "IA" + _rand(rng, string.ascii_uppercase + "234567", 16)


def stripe_key(rng: random.Random) -> str:
    return "sk" + "_li" + "ve_" + _mixed(rng, 24)


def slack_bot_token(rng: random.Random) -> str:
    d = string.digits
    return "xo" + "xb-" + _rand(rng, d, 12) + "-" + _rand(rng, d, 13) + "-" + _mixed(rng, 24)


def gitlab_pat(rng: random.Random) -> str:
    return "gl" + "pat-" + _mixed(rng, 20)


def anthropic_key(rng: random.Random) -> str:
    return "sk-" + "ant-" + "api03-" + _rand(rng, ALNUM + "_-", 93) + "AA"


def jwt(rng: random.Random) -> str:
    def b64(doc: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode().rstrip("=")

    head = b64({"alg": "HS256", "typ": "JWT"})
    body = b64(
        {"sub": _rand(rng, string.digits, 10), "name": _rand(rng, string.ascii_lowercase, 8)}
    )
    return f"{head}.{body}.{_rand(rng, ALNUM + '_-', 43)}"


def private_key_block(rng: random.Random, lines: int = 6, algo: str = "RSA ") -> str:
    """A PEM-shaped block built from fragments; ``lines`` 64-char body lines, ``algo`` e.g.
    ``"RSA "``, ``"OPENSSH "``, ``"EC "`` or ``""``."""
    dash = "-" * 5
    body = "\n".join(_rand(rng, ALNUM + "+/", 64) for _ in range(lines))
    kind = algo + "PRIVATE KEY"
    return f"{dash}BEGIN {kind}{dash}\n{body}\n{dash}END {kind}{dash}"


def bearer_header(rng: random.Random) -> str:
    return "Authorization: Bearer " + _mixed(rng, 40)


def password_assignment(rng: random.Random) -> str:
    return "pass" + "word=" + _mixed(rng, 14)


def high_entropy(rng: random.Random) -> str:
    return _mixed(rng, 32)


def teams_webhook(rng: random.Random) -> str:
    """Capture groups here repeat UUID parts, so gitleaks' "secret" is a 5-char fragment."""
    low = string.ascii_lowercase + string.digits

    def uuid() -> str:
        return "-".join(_rand(rng, low, n) for n in (8, 4, 4, 4, 12))

    host = _rand(rng, low, 8) + ".web" + "hook.office.com"
    return (
        f"https://{host}/web"
        + f"hookb2/{uuid()}@{uuid()}/Incoming"
        + (f"Webhook/{_rand(rng, low, 32)}/{uuid()}")
    )


def cli_password_flag(rng: random.Random) -> str:
    """A space-separated CLI secret flag (``--password VALUE``), as a shell history shows it."""
    return "--pass" + "word " + _mixed(rng, 14)


def cookie_header(rng: random.Random) -> str:
    """A request ``Cookie:`` header with a hex session value (hex is below the entropy rule)."""
    return "Coo" + "kie: theme=dark; sessid=" + _rand(rng, string.hexdigits[:16], 32)


def _in_covered_shape(value: str) -> bool:
    """Whether ``seesaw-base64-secret`` covers ``value`` even glued to a path. About 1% of random
    keys fall outside (a segment that reads as a word, say); that miss rate is measured and
    recorded in DESIGN 5.1, so the planters draw from the covered shape only."""
    from seesaw.privacy.scrubber import _base64_shaped

    return _base64_shaped(value, glued=True)


def aws_secret_shaped(rng: random.Random) -> str:
    """40 base64 characters with a ``/`` (the AWS secret access key shape), no key name."""
    while True:
        s = _mixed(rng, 38)
        value = s[:13] + "/" + s[13:26] + "+" + s[26:]
        if _in_covered_shape(value):
            return value


def padded_base64(rng: random.Random) -> str:
    """``=``-padded standard base64 with ``/`` in it, no key name."""
    while True:
        s = _mixed(rng, 40)
        value = s[:9] + "/" + s[9:30] + "/" + s[30:] + "=="
        if _in_covered_shape(value):
            return value


Planter = Callable[[random.Random], str]

PLANTERS: dict[str, Planter] = {
    "github-pat": github_pat,
    "aws-access-key": aws_access_key,
    "stripe": stripe_key,
    "slack-bot": slack_bot_token,
    "gitlab-pat": gitlab_pat,
    "anthropic": anthropic_key,
    "jwt": jwt,
    "private-key": private_key_block,
    "bearer": bearer_header,
    "password": password_assignment,
    "high-entropy": high_entropy,
    "teams-webhook": teams_webhook,
    "cli-password-flag": cli_password_flag,
    "cookie-header": cookie_header,
    "aws-secret-shaped": aws_secret_shaped,
    "padded-base64": padded_base64,
}


def secret_part(name: str, planted: str) -> str:
    """The part of a planted value that must never survive (not the header or key name)."""
    if name == "bearer":
        return planted.rsplit(" ", 1)[1]
    if name == "password" or name == "cookie-header":
        return planted.rsplit("=", 1)[1]
    if name == "cli-password-flag":
        return planted.rsplit(" ", 1)[1]
    return planted


def seeded(seed: int) -> random.Random:
    """Deterministic test randomness (fixture data, not cryptography)."""
    return random.Random(seed)  # noqa: S311
