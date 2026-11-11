"""PII detection and redaction.

Presidio does the heavy lifting for the common entity types. On top of it we
run a small set of regex recognizers for identifiers Presidio does not ship
with out of the box and which matter for Indian financial documents (PAN,
Aadhaar, IFSC, bank account numbers).

Two deliberate choices:

* Redaction is placeholder based, not hashing. ``[PERSON_1]`` keeps the
  document readable for the model while removing the identifier.
* The mapping from placeholder back to the original value never leaves the
  process in a log line or an API response. It lives in :class:`PiiVault`,
  keyed by review id, and every read is audited.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

from agentmesh.config import get_settings
from agentmesh.observability import get_logger

log = get_logger(__name__)

# Entity types we ask Presidio for. Keeping the list explicit avoids surprises
# when Presidio adds new recognizers.
PRESIDIO_ENTITIES = [
    "PERSON",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "IP_ADDRESS",
    "US_SSN",
    "DATE_TIME",
    "LOCATION",
]

# Entity types that actually get replaced. DATE_TIME and LOCATION are detected
# but kept: stripping dates out of a compliance document destroys the analysis.
REDACTED_ENTITIES = {
    "PERSON",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "US_SSN",
    "PAN",
    "AADHAAR",
    "IFSC",
    "BANK_ACCOUNT",
}


@dataclass(frozen=True)
class RegexRecognizer:
    entity_type: str
    pattern: re.Pattern[str]
    score: float = 0.85
    group: int = 0

    def find(self, text: str) -> list[tuple[int, int, float]]:
        hits = []
        for m in self.pattern.finditer(text):
            g = self.group if self.group and m.group(self.group) else 0
            hits.append((m.start(g), m.end(g), self.score))
        return hits


# Anchored on word boundaries so clause numbers and rupee amounts are not caught.
SUPPLEMENTARY_RECOGNIZERS: tuple[RegexRecognizer, ...] = (
    RegexRecognizer("PAN", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b"), 0.95),
    RegexRecognizer("AADHAAR", re.compile(r"\b[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}\b"), 0.8),
    RegexRecognizer("IFSC", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), 0.9),
    RegexRecognizer("EMAIL_ADDRESS", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b"), 0.95),
    RegexRecognizer(
        "PHONE_NUMBER",
        re.compile(r"(?<![\d-])(?:\+91[ -]?)?[6-9]\d{9}(?![\d-])"),
        0.8,
    ),
    RegexRecognizer(
        "BANK_ACCOUNT",
        re.compile(r"\b(?:a/c|account|acct)[\s.:#]*(?:no\.?[\s:]*)?([0-9]{9,18})\b", re.IGNORECASE),
        0.75,
        group=1,
    ),
)


@dataclass(frozen=True)
class PiiEntity:
    entity_type: str
    start: int
    end: int
    score: float
    detector: str

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class RedactionResult:
    text: str
    entities: list[PiiEntity] = field(default_factory=list)
    placeholders: dict[str, str] = field(default_factory=dict)
    engine: str = "regex"

    @property
    def redacted_count(self) -> int:
        return len(self.placeholders)

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entities:
            out[e.entity_type] = out.get(e.entity_type, 0) + 1
        return out


class PiiVault:
    """Holds placeholder -> original mappings for the life of a review.

    Deliberately in-memory and process-local. A production deployment would
    back this with an encrypted store; the access pattern (explicit reason,
    audited read) is what the rest of the code is written against.
    """

    def __init__(self) -> None:
        self._store: dict[str, dict[str, str]] = {}
        self._lock = threading.Lock()

    def put(self, scope: str, mapping: dict[str, str]) -> None:
        if not mapping:
            return
        with self._lock:
            self._store.setdefault(scope, {}).update(mapping)

    def reveal(self, scope: str, placeholder: str, *, reason: str, actor: str) -> str | None:
        """Look up an original value. Always audited, never logged verbatim."""
        with self._lock:
            value = self._store.get(scope, {}).get(placeholder)
        log.warning(
            "pii.vault.reveal",
            scope=scope,
            placeholder=placeholder,
            actor=actor,
            reason=reason,
            found=value is not None,
        )
        return value

    def placeholders(self, scope: str) -> list[str]:
        with self._lock:
            return sorted(self._store.get(scope, {}))

    def drop(self, scope: str) -> None:
        with self._lock:
            self._store.pop(scope, None)


_vault = PiiVault()


def get_vault() -> PiiVault:
    return _vault


class PiiRedactor:
    """Detects and redacts PII.

    Presidio is optional at runtime: it needs a spaCy model, and a deployment
    that has not downloaded one should degrade to regex-only detection rather
    than fail every review. ``engine`` on the result records which path ran,
    and that value is surfaced through the API so the degradation is visible
    instead of silent.
    """

    def __init__(self, *, use_presidio: bool | None = None, score_threshold: float | None = None):
        settings = get_settings()
        self.score_threshold = (
            score_threshold if score_threshold is not None else settings.pii_score_threshold
        )
        self.language = settings.pii_language
        self.spacy_model = settings.pii_spacy_model
        self._analyzer = None
        self._presidio_error: str | None = None
        want_presidio = settings.pii_enabled if use_presidio is None else use_presidio
        if want_presidio:
            self._analyzer = self._build_analyzer()

    def _build_analyzer(self):
        try:
            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider
        except ImportError as exc:  # pragma: no cover - import guard
            self._presidio_error = f"presidio not installed: {exc}"
            log.warning("pii.presidio.unavailable", reason=self._presidio_error)
            return None

        # Order matters: Presidio will download a missing model on first use, and
        # en_core_web_lg is ~400 MB. Prefer the small model we install explicitly,
        # fall back to lg only if an operator has deliberately installed it.
        candidates = [self.spacy_model, "en_core_web_sm", "en_core_web_lg"]
        for model in dict.fromkeys(candidates):
            try:
                provider = NlpEngineProvider(
                    nlp_configuration={
                        "nlp_engine_name": "spacy",
                        "models": [{"lang_code": self.language, "model_name": model}],
                    }
                )
                engine = AnalyzerEngine(nlp_engine=provider.create_engine())
                log.info("pii.presidio.ready", spacy_model=model)
                return engine
            except Exception as exc:  # noqa: BLE001 - any spaCy failure means fallback
                self._presidio_error = f"{model}: {type(exc).__name__}"
                continue
        log.warning("pii.presidio.unavailable", reason=self._presidio_error)
        return None

    @property
    def engine_name(self) -> str:
        return "presidio+regex" if self._analyzer is not None else "regex"

    def detect(self, text: str) -> list[PiiEntity]:
        found: list[PiiEntity] = []
        if self._analyzer is not None:
            try:
                for r in self._analyzer.analyze(
                    text=text,
                    language=self.language,
                    entities=PRESIDIO_ENTITIES,
                    score_threshold=self.score_threshold,
                ):
                    found.append(
                        PiiEntity(r.entity_type, r.start, r.end, float(r.score), "presidio")
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("pii.presidio.analyze_failed", error=type(exc).__name__)

        for rec in SUPPLEMENTARY_RECOGNIZERS:
            for start, end, score in rec.find(text):
                if score >= self.score_threshold:
                    found.append(PiiEntity(rec.entity_type, start, end, score, "regex"))

        return _dedupe(found)

    def redact(self, text: str, *, scope: str | None = None) -> RedactionResult:
        """Replace PII spans with stable placeholders.

        Identical values share a placeholder within one call, so the model can
        still reason about the same person appearing in two paragraphs.
        """
        entities = [e for e in self.detect(text) if e.entity_type in REDACTED_ENTITIES]
        if not entities:
            return RedactionResult(text=text, entities=[], engine=self.engine_name)

        counters: dict[str, int] = {}
        value_to_token: dict[tuple[str, str], str] = {}
        placeholders: dict[str, str] = {}
        pieces: list[str] = []
        cursor = 0

        for ent in sorted(entities, key=lambda e: e.start):
            if ent.start < cursor:  # overlaps a span we already replaced
                continue
            original = text[ent.start : ent.end]
            key = (ent.entity_type, original.casefold())
            token = value_to_token.get(key)
            if token is None:
                counters[ent.entity_type] = counters.get(ent.entity_type, 0) + 1
                token = f"[{ent.entity_type}_{counters[ent.entity_type]}]"
                value_to_token[key] = token
                placeholders[token] = original
            pieces.append(text[cursor : ent.start])
            pieces.append(token)
            cursor = ent.end

        pieces.append(text[cursor:])
        redacted = "".join(pieces)

        if scope:
            _vault.put(scope, placeholders)

        log.info(
            "pii.redacted",
            scope=scope,
            engine=self.engine_name,
            entity_counts=dict(sorted(counters.items())),
            chars_in=len(text),
            chars_out=len(redacted),
        )
        return RedactionResult(
            text=redacted,
            entities=entities,
            placeholders=placeholders,
            engine=self.engine_name,
        )


def _dedupe(entities: list[PiiEntity]) -> list[PiiEntity]:
    """Drop spans fully contained inside a longer span we already kept."""
    ordered = sorted(entities, key=lambda e: (e.start, -e.length, -e.score))
    kept: list[PiiEntity] = []
    for ent in ordered:
        if any(k.start <= ent.start and ent.end <= k.end for k in kept):
            continue
        kept.append(ent)
    return kept


_default_redactor: PiiRedactor | None = None


def get_redactor() -> PiiRedactor:
    """Process-wide redactor. Building the Presidio engine is slow, so reuse it."""
    global _default_redactor
    if _default_redactor is None:
        _default_redactor = PiiRedactor()
    return _default_redactor


def reset_redactor() -> None:
    global _default_redactor
    _default_redactor = None
