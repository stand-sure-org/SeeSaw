"""Load and compile the vendored gitleaks rules (DESIGN 5.1) with gitleaks v8.30.1 semantics.

Semantics are taken from gitleaks' own source at that tag (``detect/detect.go``,
``config/allowlist.go``), adapted to scanning a string that has no file path or commit:

- **Prefilter:** a rule runs only if one of its keywords occurs in the lowercased text
  (rules without keywords always run).
- **Secret:** ``secretGroup`` if set, else the first non-empty capture group, else the match.
  It drives the entropy and allowlist checks, as in gitleaks; what is *redacted* is the whole
  match for gitleaks rules (see ``Rule.redact_group``).
- **Entropy:** if the rule sets ``entropy``, a secret whose Shannon entropy is ``<=`` it is
  skipped. Entropy is computed per character over the UTF-8 byte length, as gitleaks does.
- **Allowlists:** the global allowlist, then the rule's. Each is ``OR`` by default (its regexes
  match the target, or the lowercased secret contains a stopword); ``AND`` requires every
  check it defines. The regex target is the secret, or ``match`` / ``line`` when set.
- **Paths and commits** cannot match (there is no file): an ``OR`` allowlist ignores them and an
  ``AND`` allowlist that lists them never allows. A rule with both ``path`` and ``regex`` still
  applies its regex here (gitleaks would skip it for a non-matching path; redacting is the safe
  side). Path-only rules (no regex) are skipped.
- Not carried over: decoding passes (base64/hex/percent), and the ``gitleaks:allow`` marker,
  which captured text could carry to switch redaction off.
"""

from __future__ import annotations

import math
import tomllib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

# False positive: needs Python 3.7+, and SeeSaw requires 3.13.
# nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2
from importlib import resources
from typing import Any, Literal

import re2

GITLEAKS_VERSION = "8.30.1"
SEESAW_RULES_VERSION = 2
SCRUBBER_VERSION = f"gitleaks-{GITLEAKS_VERSION}+seesaw-{SEESAW_RULES_VERSION}"


class RulesError(RuntimeError):
    """The rule set did not load or compile. Callers must not publish anything (fail closed)."""


@dataclass(frozen=True, slots=True)
class Allowlist:
    condition: Literal["OR", "AND"]
    target: Literal["secret", "match", "line"]
    regex: Any | None  # re2 pattern (the regexes joined with |)
    stopwords: tuple[str, ...]
    has_paths_or_commits: bool

    def allows(self, secret: str, match: str, line: str) -> bool:
        target = {"secret": secret, "match": match, "line": line}[self.target]
        regex_ok = bool(self.regex is not None and target and self.regex.search(target))
        lowered = secret.lower()
        stop_ok = bool(secret) and any(w in lowered for w in self.stopwords)
        if self.condition == "OR":
            return regex_ok or stop_ok
        checks = []
        if self.has_paths_or_commits:
            checks.append(False)  # no file path or commit to match
        if self.regex is not None:
            checks.append(regex_ok)
        if self.stopwords:
            checks.append(stop_ok)
        return bool(checks) and all(checks)


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    regex: Any  # re2 pattern
    keywords: tuple[str, ...]
    entropy: float
    secret_group: int
    allowlists: tuple[Allowlist, ...]
    redact_group: bool = False
    """Redact only the secret group (SeeSaw's own rules) instead of the whole match. gitleaks
    rules often capture for repetition (``([a-z0-9]{4}-){3}``), so their "secret" can be a
    fragment; redacting the whole match is the safe side."""


@dataclass(frozen=True, slots=True)
class RuleSet:
    rules: tuple[Rule, ...]
    allowlist: Allowlist | None
    version: str = SCRUBBER_VERSION

    def ids(self) -> list[str]:
        return [r.id for r in self.rules]


def shannon_entropy(data: str) -> float:
    """gitleaks' ``shannonEntropy``: rune frequencies over the UTF-8 byte length."""
    if not data:
        return 0.0
    inv = 1.0 / len(data.encode("utf-8"))
    return -sum(c * inv * math.log2(c * inv) for c in Counter(data).values())


def vendored_toml() -> str:
    return (
        resources.files("seesaw.privacy")
        .joinpath("vendor/gitleaks/gitleaks.toml")
        .read_text(encoding="utf-8")
    )


def load_rules(text: str | None = None, extra: Sequence[Rule] = ()) -> RuleSet:
    """Parse and compile a gitleaks config (the vendored one by default) plus ``extra`` rules.

    Raises ``RulesError`` on any parse or compile failure, or if no rule has a regex.
    """
    try:
        cfg = tomllib.loads(vendored_toml() if text is None else text)
        rules = [r for r in (_rule(raw) for raw in cfg.get("rules", [])) if r is not None]
        glob = cfg.get("allowlist")
        allowlist = _allowlist(glob) if glob else None
    except RulesError:
        raise
    except Exception as exc:  # tomllib, re2 and shape errors alike
        raise RulesError(f"gitleaks rules did not load: {type(exc).__name__}") from exc
    if not rules:
        raise RulesError("gitleaks rules: no rule with a regex")
    return RuleSet(tuple(rules) + tuple(extra), allowlist)


def compile_re(pattern: str) -> Any:
    try:
        return re2.compile(pattern)
    except Exception as exc:
        raise RulesError(f"regex did not compile: {type(exc).__name__}") from exc


def _rule(raw: dict[str, Any]) -> Rule | None:
    if "regex" not in raw:
        return None  # path-only rule (e.g. pkcs12-file): nothing to match in text
    rid = str(raw["id"])
    try:
        regex = compile_re(raw["regex"])
    except RulesError as exc:
        raise RulesError(f"rule {rid}: {exc}") from exc
    return Rule(
        id=rid,
        regex=regex,
        keywords=tuple(str(k).lower() for k in raw.get("keywords", [])),
        entropy=float(raw.get("entropy", 0.0)),
        secret_group=int(raw.get("secretGroup", 0)),
        allowlists=tuple(_allowlist(a) for a in raw.get("allowlists", [])),
    )


def _allowlist(raw: dict[str, Any]) -> Allowlist:
    regexes = [str(r) for r in raw.get("regexes", [])]
    stopwords = tuple(sorted({str(w).lower() for w in raw.get("stopwords", [])}))
    paths_or_commits = bool(raw.get("paths") or raw.get("commits"))
    if not (regexes or stopwords or paths_or_commits):
        raise RulesError("allowlist with no checks")
    condition = str(raw.get("condition", "OR")).upper()
    target = str(raw.get("regexTarget", "secret")) or "secret"
    if condition not in ("OR", "AND") or target not in ("secret", "match", "line"):
        raise RulesError("allowlist condition or regexTarget not understood")
    joined = compile_re("|".join(f"(?:{r})" for r in regexes)) if regexes else None
    return Allowlist(condition, target, joined, stopwords, paths_or_commits)  # type: ignore[arg-type]
