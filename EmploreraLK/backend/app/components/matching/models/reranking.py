"""Cross-Encoder contextual reranking for Component 4.

The final ranking fuses two signals over the FAISS candidate pool:

* the BGE-M3 dense cosine similarity (semantic, multilingual, 8192 tokens), and
* the Cross-Encoder relevance logit (joint query/passage attention, 512 tokens).

``cross-encoder/ms-marco-MiniLM-L-6-v2`` was trained on web-search passages,
so for profile-to-job pairs most of its logits sit in a narrow negative band
and small differences are noise.  Ranking by the Cross-Encoder alone would
throw away the stronger BGE-M3 semantic signal, so both scores are scaled
within the pool (with a minimum spread, see ``_scaled``) and combined with
``dense_weight``.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Optional

from app.components.matching.models.embeddings import prepare_job_text
from app.components.matching.models.suitability import requirements_text

logger = logging.getLogger("emploreralk.components.matching")

CROSS_ENCODER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
# Weight of the BGE-M3 dense score in the fused ranking; the Cross-Encoder gets
# the remainder.  Override with EMPLORERALK_DENSE_WEIGHT (0.0 - 1.0).
DEFAULT_DENSE_WEIGHT = 0.5
# Smallest score spreads treated as a full-strength difference.  Measured on
# ms-marco-MiniLM for profile/job pairs: clearly relevant jobs sit 5-7 logits
# above the irrelevant band while noise between unrelated jobs stays under
# 0.6 logits; BGE-M3 cosine noise between unrelated jobs is about 0.05.
CROSS_ENCODER_MIN_RANGE = 2.0
DENSE_MIN_RANGE = 0.05
# With suitability factors, final = (floor + (1 - floor) * relevance) * requirement.
# Every pooled job already passed the relevance threshold, so relevance only
# moves the score within [0.75, 1] (up to 1.33x): it orders jobs of equal fit,
# but cannot outweigh a real requirement gap.  With a 0.5 floor (2x) a suited
# junior job with soft gaps (0.72) at the bottom of the pool scored 0.36,
# below a Senior role for an entry-level candidate (up to 0.45).
SUITABILITY_RELEVANCE_FLOOR = 0.75
# Match labels on the integrated final score.  A Senior role for an
# entry-level candidate has seniority 0.45, so its final score is at most
# 0.45 and it is always a "stretch"; a fully suited job is at least "partial".
STRONG_MATCH_SCORE = 0.65
RECOMMEND_MATCH_SCORE = 0.5
# Lines of the candidate text that are kept out of the Cross-Encoder query.
# The raw CV dump would consume the 512-token budget and truncate the job
# passage; the structured CV sections that carry the same facts are kept.
_RERANK_EXCLUDED_PREFIXES = ("CV parsed text:",)

_cross_encoder_models: dict[tuple[str, Optional[str]], Any] = {}
_cross_encoder_lock = threading.Lock()


def load_cross_encoder(
    *,
    model_name: str = CROSS_ENCODER_MODEL,
    cache_folder: Optional[str] = None,
) -> Any:
    """Load and reuse the true Cross-Encoder from the project model cache.

    Only loads models that were actually trained as cross-encoders (i.e. have
    a trained classification head).  Wrapping a bi-encoder like
    all-MiniLM-L6-v2 as a CrossEncoder produces randomly-initialised
    classification weights and meaningless scores, so that path is intentionally
    NOT attempted here.

    Raises RuntimeError if the model is not in the local project cache; the
    caller (rerank_jobs) then keeps the BGE-M3 dense order.

    local_files_only=True prevents outbound HuggingFace Hub requests.
    """
    import os as _os
    _os.environ["HF_HUB_OFFLINE"] = "1"
    _os.environ["TRANSFORMERS_OFFLINE"] = "1"
    _os.environ["HF_DATASETS_OFFLINE"] = "1"
    _os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    configured_cache = cache_folder or os.getenv("EMPLORERALK_MODEL_CACHE")
    if not configured_cache:
        raise RuntimeError(
            "Set EMPLORERALK_MODEL_CACHE to a model-cache directory "
            "before loading the Cross-Encoder."
        )
    cache_key: tuple[str, str] = (model_name, configured_cache)
    if cache_key in _cross_encoder_models:
        return _cross_encoder_models[cache_key]
    with _cross_encoder_lock:
        if cache_key not in _cross_encoder_models:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as error:
                raise RuntimeError(
                    "Cross-Encoder reranking requires the 'sentence-transformers' package."
                ) from error
            try:
                _cross_encoder_models[cache_key] = CrossEncoder(
                    model_name,
                    cache_folder=configured_cache,
                    device="cpu",
                    local_files_only=True,
                )
            except Exception as error:
                raise RuntimeError(
                    f"Could not load Cross-Encoder model {model_name!r}. "
                    "Check model access, cache location, and runtime compatibility."
                ) from error
            logger.info(
                "Loaded Cross-Encoder %s (float32, cpu, project cache).", model_name
            )
    return _cross_encoder_models[cache_key]


def _retrieved_value(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _dense_score(item: Any) -> float:
    value = _retrieved_value(item, "similarity_score")
    if value is None:
        value = _retrieved_value(item, "retrieval_similarity_score")
    return float(value or 0.0)


def _scaled(values: Sequence[float], min_range: float) -> list[float]:
    """Scale values to [0, 1] within the pool, dividing by at least ``min_range``.

    Plain min-max would stretch a 0.1-logit Cross-Encoder wobble to the full
    0-1 range and treat it like a decisive 7-logit gap; the floor keeps small
    differences small so neither signal's noise dominates the other.
    """
    low = min(values)
    spread = max(max(values) - low, min_range)
    return [(value - low) / spread for value in values]


def _dense_weight(dense_weight: Optional[float]) -> float:
    if dense_weight is None:
        try:
            dense_weight = float(os.getenv("EMPLORERALK_DENSE_WEIGHT", DEFAULT_DENSE_WEIGHT))
        except ValueError:
            dense_weight = DEFAULT_DENSE_WEIGHT
    if not 0.0 <= dense_weight <= 1.0:
        raise ValueError("dense_weight must be between 0 and 1")
    return dense_weight


def rerank_query(candidate_text: str) -> str:
    """Return the candidate text used as the Cross-Encoder query."""
    lines = [
        line for line in str(candidate_text).splitlines()
        if not line.startswith(_RERANK_EXCLUDED_PREFIXES)
    ]
    return "\n".join(lines) or str(candidate_text)


def rerank_jobs(
    candidate_text: str,
    retrieved_jobs: Iterable[Any],
    *,
    model: Any = None,
    top_k: Optional[int] = None,
    dense_weight: Optional[float] = None,
    suitability: Optional[Mapping[Any, Mapping[str, Any]]] = None,
    candidate_context: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Rerank dense retrieval results by fusing BGE-M3 and Cross-Encoder scores.

    Encoder resolution order
    ------------------------
    1. ``model`` argument — explicit encoder passed by the caller (tests / overrides).
    2. ``cross-encoder/ms-marco-MiniLM-L-6-v2`` via ``load_cross_encoder()``.
    3. BGE-M3 dense order — when no Cross-Encoder can be loaded.  A weaker
       bi-encoder is deliberately not used here: it would reorder BGE-M3
       results with a less capable semantic model.

    Each result carries ``retrieval_similarity_score`` (BGE-M3 cosine),
    ``cross_encoder_score`` (raw logit, or None without a Cross-Encoder),
    ``relevance_score`` (the fused semantic score), ``final_score`` (what the
    ranking uses) and ``reranker``.

    ``suitability`` maps job IDs to models.suitability.assess() results and
    ``candidate_context`` holds the candidate's career facts.  When given, the
    Cross-Encoder reads both, and ``final_score = integrated_score(...)``
    combines relevance with the skills, seniority, experience and
    qualification factors; each result's ``suitability["fit"]`` is then
    match_label(final_score).  A semantically similar job whose requirements
    the candidate does not meet therefore ranks, and is labelled, below jobs
    they are actually suited to.
    """
    if not candidate_text or not str(candidate_text).strip():
        raise ValueError("candidate_text must not be empty")
    if top_k is not None and top_k < 1:
        raise ValueError("top_k must be greater than zero")
    weight = _dense_weight(dense_weight)

    unique: list[Any] = []
    seen_ids: set[Any] = set()
    for item in retrieved_jobs:
        job_id = _retrieved_value(item, "job_id")
        if job_id is None or job_id in seen_ids:
            continue
        seen_ids.add(job_id)
        unique.append(item)
    if not unique:
        return []

    fits = [
        (suitability or {}).get(_retrieved_value(item, "job_id")) for item in unique
    ]
    # Cross-Encoder input: the candidate's career facts are appended to the
    # query and each job's requirements follow its title line (so they survive
    # the 512-token truncation), letting the model attend to level and experience.
    query = rerank_query(candidate_text)
    if candidate_context:
        query = f"{query}\n{candidate_context}"
    pairs: list[list[str]] = []
    for item, fit in zip(unique, fits):
        job = _retrieved_value(item, "job")
        if job is None:
            raise ValueError(
                f"retrieved job {_retrieved_value(item, 'job_id')!r} has no job record"
            )
        requirements = requirements_text(fit) if fit else ""
        passage = prepare_job_text(job)
        if requirements:
            title_line, _, rest = passage.partition("\n")
            passage = f"{title_line}\n{requirements}\n{rest}" if rest else f"{title_line}\n{requirements}"
        pairs.append([query, passage])

    encoder = model
    if encoder is None:
        try:
            encoder = load_cross_encoder()
        except RuntimeError as error:
            logger.warning(
                "Cross-Encoder unavailable (%s); keeping BGE-M3 dense order.", error
            )

    dense_scores = [_dense_score(item) for item in unique]
    ce_scores: list[Optional[float]] = [None] * len(unique)
    if encoder is None:
        reranker = "none"
        final_scores = dense_scores
    else:
        try:
            # Identical postings (same title and description, ~5% of the live
            # data) give identical pairs: score each distinct pair once.
            distinct: dict[tuple[str, str], int] = {}
            for query_text, passage in pairs:
                distinct.setdefault((query_text, passage), len(distinct))
            distinct_pairs = [list(pair) for pair in distinct]
            raw_scores = encoder.predict(distinct_pairs)
            scores = raw_scores.tolist() if hasattr(raw_scores, "tolist") else list(raw_scores)
            if len(scores) != len(distinct_pairs):
                raise ValueError(
                    "Encoder returned a score count different from the number of jobs"
                )
            ce_scores = [float(scores[distinct[(q, p)]]) for q, p in pairs]
        except Exception as error:
            raise RuntimeError("Reranker failed to score the retrieved jobs") from error
        reranker = "cross-encoder"
        final_scores = [
            weight * dense + (1.0 - weight) * ce
            for dense, ce in zip(
                _scaled(dense_scores, DENSE_MIN_RANGE),
                _scaled(ce_scores, CROSS_ENCODER_MIN_RANGE),
            )
        ]

    # A job that lists no skills gets the pool's average skills factor: a
    # neutral 1.0 would rank it above jobs whose listed skills the candidate
    # partly covers (seen live: an unrelated job with no skill list as "strong").
    known_skills = [
        fit["factors"]["skills"] for fit in fits
        if fit and fit.get("factors") and fit["factors"].get("skills") is not None
    ]
    skills_default = sum(known_skills) / len(known_skills) if known_skills else None
    adjusted = [
        integrated_score(relevance, fit["factors"], skills_default=skills_default)
        if fit and "factors" in fit
        else integrated_score(relevance, None, legacy_fit=fit["suitability"]) if fit
        else relevance
        for relevance, fit in zip(final_scores, fits)
    ]
    ranked = sorted(
        zip(unique, dense_scores, ce_scores, final_scores, adjusted, fits),
        key=lambda row: (row[4], row[1]),
        reverse=True,
    )
    if top_k is not None:
        ranked = ranked[:top_k]
    return [
        {
            "job_id": _retrieved_value(item, "job_id"),
            "rank": rank,
            "retrieval_similarity_score": dense,
            "cross_encoder_score": ce,
            "relevance_score": float(relevance),
            "final_score": float(final),
            # The fit label is decided by the integrated final score.
            "suitability": {**fit, "fit": evidence_label(match_label(final), fit)} if fit else None,
            "reranker": reranker,
            "job": _retrieved_value(item, "job"),
        }
        for rank, (item, dense, ce, relevance, final, fit) in enumerate(ranked, start=1)
    ]


def integrated_score(
    relevance: float,
    factors: Optional[Mapping[str, Optional[float]]],
    *,
    legacy_fit: Optional[float] = None,
    skills_default: Optional[float] = None,
) -> float:
    """Final ranking score from semantic relevance and the suitability factors.

        semantic    = 0.75 + 0.25 * relevance          (relevance in [0, 1])
        requirement = min(seniority, experience) * qualification * skills * role
        final       = semantic * requirement

    Seniority and experience are hard requirements (the weaker one counts);
    qualification and skills scale the score.  An unknown seniority,
    experience or qualification factor is 1.0, so missing data is never held
    against the candidate; an unknown skills factor is ``skills_default``
    (the pool average), so a job without a skill list is neither penalised
    nor favoured.
    """
    semantic = SUITABILITY_RELEVANCE_FLOOR + (1.0 - SUITABILITY_RELEVANCE_FLOOR) * relevance
    if factors is None:
        return semantic * float(legacy_fit if legacy_fit is not None else 1.0)
    value = lambda name: 1.0 if factors.get(name) is None else float(factors[name])  # noqa: E731
    skills = factors.get("skills")
    skills = float(skills) if skills is not None else (skills_default if skills_default is not None else 1.0)
    # "role" is the target-role alignment (models.role_alignment); unknown = 1.0.
    requirement = min(value("seniority"), value("experience")) * value("qualification") * skills * value("role")
    return semantic * requirement


def match_label(final_score: float) -> str:
    """strong / partial / stretch from the integrated final score."""
    if final_score >= STRONG_MATCH_SCORE:
        return "strong"
    return "partial" if final_score >= RECOMMEND_MATCH_SCORE else "stretch"


def evidence_label(label: str, fit: Mapping[str, Any]) -> str:
    """The label after the evidence checks; the score and the order are unchanged.

    'stretch' when the posting asks for a qualification the candidate has not
    completed (and does not welcome students): such jobs are not listed as
    matches.  'unverified' instead of strong / partial when the job gives too
    little to check.  A stretch label stays, since it never claims a fit.
    """
    if fit.get("qualification_met") is False:
        # A qualification the candidate has not completed, in a posting that
        # does not welcome students: not a match, whatever the score.
        return "stretch"
    if fit.get("evidence") == "limited" and label in ("strong", "partial"):
        return "unverified"
    return label
