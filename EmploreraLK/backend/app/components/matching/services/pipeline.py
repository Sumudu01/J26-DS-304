"""Candidate-to-job retrieval and contextual reranking orchestration."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Sequence
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

from app.components.matching.models.embeddings import (
    INFERENCE_LOCK,
    MATCHABLE_JOB_STATUSES,
    _get_value,
    _job_skills,
    _stated_job_skills,
    _skill_embeddings,
    save_phrase_cache,
    match_skills_semantically,
    embed_processed_job_postings,
    embedding_config,
    generate_embedding,
    prepare_candidate_text,
)

logger = logging.getLogger("emploreralk.components.matching")
from app.components.matching.models.reranking import load_cross_encoder, rerank_jobs
from app.components.matching.models.suitability import LEVELS as SUITABILITY_LEVELS
from app.components.matching.models.suitability import assess as assess_suitability
from app.components.matching.models.suitability import candidate_profile as analyse_candidate
from app.components.matching.models.suitability import candidate_context_text
from app.components.matching.models.role_alignment import DOMAIN_MATCH as ROLE_DOMAIN_MATCH
from app.components.matching.models.role_alignment import parse_role, role_scores
from app.components.matching.services.reasoning import llm_call_expected, reason_about_matches
from app.components.matching.models.retrieval import DenseJobIndex

_processed_index_cache: dict[Optional[int], DenseJobIndex] = {}
_processed_index_lock = threading.Lock()
_index_build_lock = threading.Lock()
_index_build_waiters: dict[Optional[int], threading.Event] = {}

# ── Recommendation cache ─────────────────────────────────────────────────────
# Page changes, refreshes and frontend retries used to re-run BGE-M3 and the
# Cross-Encoder from scratch, and parallel requests competed for the CPU.
# Model inference is serialised by INFERENCE_LOCK (torch already uses every
# core per call), and results are cached per candidate text + index, so an
# unchanged profile is served instantly and any profile/CV edit misses.
_RESULT_CACHE_TTL_SECONDS = 15 * 60
_RESULT_CACHE_MAX_ENTRIES = 128
_result_cache: "OrderedDict[tuple[Any, ...], tuple[float, Any]]" = OrderedDict()
_result_cache_lock = threading.Lock()


# ── Recommended-job threshold ────────────────────────────────────────────────
# BGE-M3 cosines depend on how rich a profile is: on 87 jobs a 17-skill CV
# profile had a median of 0.60 against every job, a 1-skill profile 0.46.
# A fixed cut-off therefore recommends dozens of jobs to one user and none to
# another.  A job is relevant when it stands out from *this* candidate's own
# score distribution (mean + RECOMMEND_Z_SCORE std); it is recommended when it
# is relevant AND suitable (models.suitability: level, experience, degree).
# z = 1.0 alone was too narrow once suitability applies: long senior postings
# fill the top similarity band, while the junior roles that suit an entry-level
# candidate sat at z = 0.6-0.9 (measured on the live index).  The absolute
# floor stops a profile that matches nothing well from being sent its
# "least bad" jobs.
RECOMMEND_Z_SCORE = 0.5
RECOMMEND_MIN_SIMILARITY = 0.50



# A CV naming the hosting service shows the tool itself.
_SKILL_ALIASES = {"git": ("github", "gitlab", "bitbucket")}
_GENERIC_SKILL_WORDS = {
    "management", "development", "design", "testing", "analysis", "research", "operations", "support",
    "security", "engineering", "architecture", "administration", "planning", "documentation", "reporting",
    "automation", "integration", "monitoring", "maintenance", "deployment", "strategy", "sales", "marketing",
}


def _cv_evidence_text(profile: Any) -> str:
    """All of the seeker's own text: profile skills and every CV section."""
    parts: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                add(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add(item)

    add((profile or {}).get("skills"))
    add((profile or {}).get("cv"))
    return "\n".join(parts)


def _named_in(skill: str, text: str) -> bool:
    import re

    name = skill.strip().casefold()
    # "R", "C", "Go" are too ambiguous to find in free text, and generic words
    # occur in project names ("Elder Home Management System").
    if len(name) < 3 or name in _GENERIC_SKILL_WORDS:
        return False
    forms = {name, *_SKILL_ALIASES.get(name, ())}
    for suffix in (".js", "js"):
        base = name[: -len(suffix)].strip()
        if name.endswith(suffix) and len(base) >= 5:   # "Express.js" ~ "Express"; not "Next"
            forms.add(base)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(form)}(?![a-z0-9])", text) for form in forms)


def _cv_evidenced_skills(profile: Any, candidate_skills: Sequence[str], jobs: Iterable[Any]) -> list[str]:
    """Candidate skills plus job skills the seeker's CV names anywhere.

    The skills list holds only what the CV parser put under "skills"; a CV
    naming Next.js in a project, Express in "MERN stack (MongoDB, Express...)"
    or "Communication skills" under soft skills still evidences them.
    """
    text = _cv_evidence_text(profile).casefold()
    found = {skill.casefold(): skill for skill in candidate_skills}
    if text:
        for job in jobs:
            for skill in _job_skills(job):
                if skill.casefold() not in found and _named_in(skill, text):
                    found[skill.casefold()] = skill
    return list(found.values())


def _skill_coverage(
    candidate_skills: Sequence[str],
    hits: Sequence[Any],
    embedding_model: Any = None,
) -> dict[Any, tuple[int, int]]:
    """(covered, listed) job skills per job, via exact + BGE-M3 semantic matching."""
    if not candidate_skills or not hits:
        return {}
    # Only skills the posting names count; implied ones would overstate "this job lists".
    skill_lists = [_stated_job_skills(hit.job) for hit in hits]
    try:
        matches = match_skills_semantically(candidate_skills, skill_lists, model=embedding_model)
    except (RuntimeError, ValueError) as error:
        logger.warning("Skill coverage unavailable; skills factor skipped: %s", error)
        return {}
    coverage = {}
    for hit, skills, matched in zip(hits, skill_lists, matches):
        listed = {skill.casefold() for skill in skills}
        if listed:
            coverage[hit.job_id] = (len({m["job_skill"].casefold() for m in matched}), len(listed))
    return coverage


def _verified_first(results: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Jobs with enough information to check first, then those without.

    A stable partition: each group keeps the re-ranking order, and scores are
    untouched.  ``rank`` becomes the listed position; ``score_rank`` keeps the
    position by final score.
    """
    def limited(result: dict[str, Any]) -> bool:
        return (result.get("suitability") or {}).get("evidence") == "limited"

    ordered = [r for r in results if not limited(r)] + [r for r in results if limited(r)]
    return [{**result, "score_rank": result.get("rank"), "rank": position}
            for position, result in enumerate(ordered, start=1)]


def recommendation_threshold(scores: Sequence[float]) -> float:
    """Cosine cut-off above which an indexed job counts as recommended."""
    if len(scores) < 2:
        return RECOMMEND_MIN_SIMILARITY
    mean = sum(scores) / len(scores)
    std = (sum((score - mean) ** 2 for score in scores) / len(scores)) ** 0.5
    return max(mean + RECOMMEND_Z_SCORE * std, RECOMMEND_MIN_SIMILARITY)


def _cache_get(key: tuple[Any, ...]) -> Any:
    with _result_cache_lock:
        entry = _result_cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at is not None and time.monotonic() > expires_at:
            del _result_cache[key]
            return None
        _result_cache.move_to_end(key)
        return value


def _cache_put(key: tuple[Any, ...], value: Any, ttl: Optional[float] = _RESULT_CACHE_TTL_SECONDS) -> None:
    """Store a value; ``ttl=None`` keeps it until evicted (LRU).

    Rankings depend only on their key (candidate text, index identity and
    size), so they never go stale and are stored without expiry: before, a
    returning user paid the full 7-25 s pipeline again after 15 minutes.
    Pages carrying LLM reasoning keep the TTL so explanations refresh.
    """
    with _result_cache_lock:
        _result_cache[key] = (time.monotonic() + ttl if ttl is not None else None, value)
        _result_cache.move_to_end(key)
        while len(_result_cache) > _RESULT_CACHE_MAX_ENTRIES:
            _result_cache.popitem(last=False)

# ── Disk-persistence helpers ─────────────────────────────────────────────────
# The index is saved under EMPLORERALK_MODEL_CACHE (same dir as the model).
# Two files are written:
#   jobs.faiss           — the FAISS binary
#   jobs.mapping.json    — job IDs + dimension (written by DenseJobIndex.save)
#   jobs.signature.json  — the processed-job signature used as the cache key,
#                          so we can detect when jobs have changed on disk load.

_FAISS_SUBDIR = "faiss_job_index"


def _faiss_index_dir() -> Optional[Path]:
    """Return the directory where the FAISS index is persisted, or None."""
    cache_root = os.getenv("EMPLORERALK_MODEL_CACHE")
    if not cache_root:
        return None
    return Path(cache_root) / _FAISS_SUBDIR


def _save_index_to_disk(index: DenseJobIndex, signature: tuple[Any, ...]) -> None:
    """Persist the FAISS index and its signature to disk."""
    index_dir = _faiss_index_dir()
    if index_dir is None:
        return
    try:
        index.save(index_dir)
        sig_path = index_dir / "jobs.signature.json"
        sig_path.write_text(
            json.dumps(
                {"signature": list(signature), "embedding": embedding_config()},
                default=str,
            ),
            encoding="utf-8",
        )
        logger.info("FAISS job index persisted to %s", index_dir)
    except Exception as exc:
        logger.warning("Could not persist FAISS index to disk: %s", exc)


def _read_saved_signature(index_dir: Path) -> Optional[dict[str, Any]]:
    sig_path = index_dir / "jobs.signature.json"
    if not (sig_path.exists() and (index_dir / "jobs.faiss").exists()
            and (index_dir / "jobs.mapping.json").exists()):
        return None
    saved = json.loads(sig_path.read_text(encoding="utf-8"))
    return saved if isinstance(saved, dict) else None


def _reusable_vectors(signature: tuple[Any, ...]) -> dict[Any, list[float]]:
    """Vectors from the saved index for jobs whose updated_at is unchanged.

    Lets a stale index be refreshed by embedding only new or edited jobs
    instead of re-encoding the whole dataset.  Nothing is reused when the
    embedding settings (model, token cap) differ from the saved ones.
    """
    index_dir = _faiss_index_dir()
    if index_dir is None:
        return {}
    try:
        saved = _read_saved_signature(index_dir)
        if not saved or saved.get("embedding") != embedding_config():
            return {}
        saved_stamps = {row[0]: row[1] for row in saved.get("signature", [])}
        current = {job_id: stamp for job_id, stamp in signature}
        vectors = DenseJobIndex.load(index_dir).vectors_by_id()
        return {
            job_id: vector for job_id, vector in vectors.items()
            if job_id in current and saved_stamps.get(job_id) == current[job_id]
        }
    except Exception as exc:
        logger.warning("Could not reuse saved FAISS vectors: %s", exc)
        return {}


# ── Background pre-warm ──────────────────────────────────────────────────────
# Measured on the first request after a restart: role-alignment domain vectors
# 6.5 s, skill vectors 3.8 s, Cross-Encoder load 1.7 s.  None of that depends
# on the candidate, so it runs in a background thread as soon as the index is
# ready, in small chunks so a request is never blocked for long.
_PREWARM_CHUNK = 128
_prewarmed: set[int] = set()
_prewarm_lock = threading.Lock()


def _start_prewarm(index: DenseJobIndex, embedding_model: Any = None) -> None:
    from app.components.matching.models import embeddings as embedding_module

    # Only for the shared BGE-M3 model (tests and experiments inject others).
    if embedding_model is not None and embedding_model is not embedding_module._model:
        return
    with _prewarm_lock:
        if id(index) in _prewarmed:
            return
        _prewarmed.add(id(index))

    def run() -> None:
        started = time.perf_counter()
        try:
            try:
                load_cross_encoder()
            except RuntimeError as error:
                logger.warning("Pre-warm: Cross-Encoder unavailable (%s).", error)
            phrases: dict[str, None] = {}
            for job in index.jobs:
                if job is None:
                    continue
                _, domain = parse_role(_get_value(job, "title") or "")
                if domain:
                    phrases[domain] = None
                for skill in _job_skills(job):
                    phrases[skill] = None
            items = list(phrases)
            for start in range(0, len(items), _PREWARM_CHUNK):
                _skill_embeddings(items[start:start + _PREWARM_CHUNK])
            save_phrase_cache()
            logger.info(
                "Matching pre-warm done in %.1f s (Cross-Encoder + %d phrase vectors).",
                time.perf_counter() - started, len(items),
            )
        except Exception as error:   # pre-warm is an optimisation only
            logger.warning("Matching pre-warm failed: %s", error)

    threading.Thread(target=run, name="matching-prewarm", daemon=True).start()


def _detach(db: Any, jobs: list[Any]) -> list[Any]:
    """Detach loaded jobs from ``db`` so the shared index can outlive it.

    The cached index is read by every later request.  While its JobPosting
    objects stay attached, any rollback on the loading session expires them
    and a later field read fails once that session is closed.
    """
    expunge = getattr(db, "expunge", None)
    if callable(expunge):
        for job in jobs:
            try:
                expunge(job)
            except Exception:
                pass
    return jobs


def _load_index_from_disk(
    signature: tuple[Any, ...],
    db: Any,
) -> Optional[DenseJobIndex]:
    """Try to load a previously-saved FAISS index if its signature still matches.

    After loading the bare FAISS index we re-attach the live JobPosting ORM
    objects from the DB so downstream code can access job fields.  This DB
    query fetches only the IDs we already know about — it is fast because it
    uses a simple IN filter.
    """
    index_dir = _faiss_index_dir()
    if index_dir is None:
        return None

    try:
        saved = _read_saved_signature(index_dir)
        if saved is None:
            return None
        # Saved signature is a list of [id, updated_at] pairs; convert back to tuple-of-tuples
        saved_sig = tuple(tuple(row) for row in saved.get("signature", []))
        if saved_sig != signature or saved.get("embedding") != embedding_config():
            logger.info(
                "Saved FAISS index is stale (jobs or embedding settings changed) — will refresh."
            )
            return None

        index = DenseJobIndex.load(index_dir)
        # Re-attach live ORM objects so job fields are accessible
        from app.models.job_posting import JobPosting

        saved_ids = list(index.job_ids)
        jobs = db.query(JobPosting).filter(JobPosting.id.in_(saved_ids)).all()
        index.attach_jobs(_detach(db, jobs))
        logger.info(
            "Loaded FAISS job index from disk (%d jobs).", index.size
        )
        return index
    except Exception as exc:
        logger.warning("Could not load FAISS index from disk: %s", exc)
        return None


# ── Pipeline helpers ─────────────────────────────────────────────────────────

def _release_db_connection(db: Any) -> None:
    """Return the SQLAlchemy connection to the pool before long ML work."""
    if db is None or not callable(getattr(db, "rollback", None)):
        return
    try:
        db.rollback()
    except SQLAlchemyError as error:
        logger.warning(
            "Database session rollback failed before ML work (%s); invalidating connection.",
            error,
        )
        invalidate = getattr(db, "invalidate", None)
        if callable(invalidate):
            try:
                invalidate()
            except Exception:
                pass
        else:
            try:
                db.connection().invalidate()
            except Exception:
                pass
        try:
            db.rollback()
        except Exception:
            pass


def _load_seeker(
    db: Any,
    *,
    candidate_id: Optional[int] = None,
    email: Optional[str] = None,
) -> Any:
    if db is None or not callable(getattr(db, "query", None)):
        raise ValueError("db must be an active SQLAlchemy session")
    if candidate_id is None and not email:
        raise ValueError("candidate_id or email must be provided")

    from app.models.candidate_cv import CandidateCV
    from app.models.user import User

    # One round trip for the seeker and their CV (outer join): each query to
    # the remote database costs ~0.27 s, and this runs on every request.
    query = (
        db.query(User, CandidateCV)
        .outerjoin(CandidateCV, CandidateCV.user_id == User.id)
        .filter(User.role == "seeker")
    )
    if candidate_id is not None:
        query = query.filter(User.id == candidate_id)
    else:
        query = query.filter(User.email == email)
    row = query.first()
    if row is None:
        raise LookupError("candidate was not found")
    candidate, cv_record = row
    candidate._matching_cv_record = cv_record   # read by _candidate_profile()
    return candidate


def _candidate_profile(db: Any, candidate: Any) -> dict[str, Any]:
    """Merge the seeker's profile row with their parsed CV, if one was uploaded.

    The User model only stores roles and skills; qualifications, education,
    projects and work experience live in CandidateCV.parsed_data.  Without
    this merge prepare_candidate_text() never sees the CV.
    """
    get_skills = getattr(candidate, "get_skills_list", None)
    profile: dict[str, Any] = {
        "current_role": getattr(candidate, "current_role", None),
        "target_role": getattr(candidate, "target_role", None),
        "skills": get_skills() if callable(get_skills) else getattr(candidate, "skills", None),
    }
    if hasattr(candidate, "_matching_cv_record"):
        record = candidate._matching_cv_record   # already loaded by _load_seeker()
    else:
        try:
            from app.models.candidate_cv import CandidateCV

            record = db.query(CandidateCV).filter(CandidateCV.user_id == candidate.id).first()
        except SQLAlchemyError as error:
            logger.warning("Could not load CV for candidate %s: %s", candidate.id, error)
            record = None
    if record is not None:
        parsed = record.get_parsed_data()
        if parsed:
            profile["cv"] = parsed
    return profile


def _eligible_job_signature(db: Any, limit: Optional[int]) -> tuple[Any, ...]:
    """Build a cache key from *eligible* job IDs and their timestamps.

    Uses the same status filter as embed_processed_job_postings(), and keeps
    only jobs that will actually be indexed (normalized skills, OR a title,
    description or extracted skills that prepare_job_text() can use).
    """
    from sqlalchemy import case, func, or_

    from app.models.job_posting import JobPosting

    # The text checks run in the database: fetching every description just to
    # test it for blankness moved ~1 MB per startup over a slow link.  Only
    # rows with no text at all return their skills JSON for the check below.
    def blank(column: Any) -> Any:
        return func.trim(func.coalesce(column, "")) == ""

    has_text = or_(
        ~blank(JobPosting.title), ~blank(JobPosting.description_raw), ~blank(JobPosting.skills_extracted)
    )
    query = (
        db.query(
            JobPosting.id,
            JobPosting.updated_at,
            case((has_text, True), else_=False).label("has_text"),
            case((has_text, None), else_=JobPosting.skills_processed).label("skills_processed"),
        )
        .filter(JobPosting.status.in_(MATCHABLE_JOB_STATUSES))
        .order_by(JobPosting.id)
    )
    if limit is not None:
        query = query.limit(limit)

    entries = []
    for row in query.all():
        if row.has_text:
            entries.append((row.id, str(row.updated_at)))
            continue
        try:
            sp = json.loads(row.skills_processed) if isinstance(row.skills_processed, str) else row.skills_processed
        except (TypeError, ValueError):
            sp = {}
        if isinstance(sp, dict) and (sp.get("canonical_skills") or sp.get("normalized_items")):
            entries.append((row.id, str(row.updated_at)))
    return tuple(entries)


def _add_reasoning(
    candidate_text: str,
    ranked_jobs: list[dict[str, Any]],
    *,
    llm_client: Any,
    llm_model: Optional[str],
    reasoning_top_k: Optional[int],
) -> list[dict[str, Any]]:
    if reasoning_top_k is None:
        selected = ranked_jobs
    else:
        if reasoning_top_k < 1:
            raise ValueError("reasoning_top_k must be greater than zero")
        selected = ranked_jobs[:reasoning_top_k]
    # The domain-context line is query expansion for retrieval, not something
    # the candidate stated; keep it out of the LLM so it is not cited as a skill.
    stated_text = "\n".join(
        line for line in candidate_text.splitlines()
        if not line.startswith("Domain context for target role:")
    )
    reasoned = reason_about_matches(
        stated_text or candidate_text,
        selected,
        client=llm_client,
        model=llm_model,
    )
    reasoning_by_id = {item.get("job_id"): item.get("llm_reasoning") for item in reasoned}
    return [
        {**item, "llm_reasoning": reasoning_by_id.get(item.get("job_id"))}
        for item in ranked_jobs
    ]


def build_processed_job_index(
    db: Any,
    *,
    limit: Optional[int] = None,
    embedding_model: Any = None,
) -> Optional[DenseJobIndex]:
    """Build (or restore from disk) a dense FAISS index of processed jobs.

    Load order
    ----------
    1. In-memory cache  — keyed on ``limit`` only (not on the job signature).
                          Once an index is loaded into memory it is reused for
                          the entire server process lifetime, regardless of
                          whether the DB grows.  A server restart is required
                          to pick up newly processed jobs.
    2. Disk cache       — loads the saved FAISS binary (~milliseconds) and
                          re-attaches live ORM objects from a fast DB IN query.
                          Accepted even when the DB has grown since the index
                          was built: the index still contains all jobs that were
                          eligible at build time and will serve results while a
                          background rebuild is NOT triggered solely by new jobs.
                          A mismatch only forces a rebuild when explicitly needed.
    3. Full rebuild     — only triggered if no valid disk index exists.
                          Protected by a process-level lock keyed on ``limit``
                          alone so concurrent callers (warm-up thread + early
                          API request) always share the same waiter and only
                          ONE rebuild runs at a time.

    Signature mismatch handling
    ---------------------------
    The signature is used to detect genuinely stale disk indexes (e.g. after
    the server process restarts with a completely different set of jobs).
    However, a growing DB (new jobs added by the collection pipeline) is
    handled by the rebuild triggered at the NEXT server restart, not by
    invalidating the in-memory cache mid-session.  This prevents the repeated-
    rebuild loop: once an index is in memory it stays there for the session.
    """
    # ── 1. In-memory cache  (keyed on limit only) ─────────────────────────────
    with _processed_index_lock:
        cached_index = _processed_index_cache.get(limit)
        if cached_index is not None:
            return cached_index

    # ── 2. Disk cache ─────────────────────────────────────────────────────────
    # Compute signature NOW, once, to check the disk index.
    signature = _eligible_job_signature(db, limit)
    if not signature:
        return None

    disk_index = _load_index_from_disk(signature, db)
    if disk_index is not None:
        with _processed_index_lock:
            _processed_index_cache[limit] = disk_index
        _start_prewarm(disk_index, embedding_model)
        return disk_index

    # ── 3. Full rebuild — only ONE thread per (limit,) at a time ─────────────
    # The lock is keyed on `limit` only, not on the signature.  This means
    # that even if the warm-up thread and an API request computed slightly
    # different signatures (because the DB grew between calls), they share the
    # same waiter and the second caller simply waits for the first to finish
    # rather than starting a parallel rebuild.
    with _index_build_lock:
        waiter = _index_build_waiters.get(limit)
        if waiter is None:
            waiter = threading.Event()
            _index_build_waiters[limit] = waiter
            is_builder = True
        else:
            is_builder = False

    if not is_builder:
        waiter.wait(timeout=1800)
        with _processed_index_lock:
            return _processed_index_cache.get(limit)

    try:
        logger.info(
            "Building FAISS job index from scratch (no valid disk cache found)..."
        )
        job_embeddings = embed_processed_job_postings(
            db,
            limit=limit,
            model=embedding_model,
            reuse=_reusable_vectors(signature),
        )
        if not job_embeddings:
            return None
        index = DenseJobIndex.build(job_embeddings)
        with _processed_index_lock:
            _processed_index_cache[limit] = index
        # Save to disk using the signature computed at the START of this build.
        # This records exactly which jobs were indexed, so the next restart can
        # determine whether a rebuild is truly needed.
        _save_index_to_disk(index, signature)
        _start_prewarm(index, embedding_model)
        return index
    finally:
        waiter.set()
        with _index_build_lock:
            _index_build_waiters.pop(limit, None)


def recommend_jobs(
    candidate_profile: Any,
    *,
    job_embeddings: Optional[Iterable[tuple[Any, Sequence[float]]]] = None,
    job_index: Optional[DenseJobIndex] = None,
    embedding_model: Any = None,
    cross_encoder: Any = None,
    llm_client: Any = None,
    llm_model: Optional[str] = None,
    reasoning_top_k: Optional[int] = 3,
    top_k: int = 10,
    rerank_top_k: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Run candidate preparation, BGE-M3 retrieval, and Cross-Encoder reranking."""
    if top_k < 1:
        raise ValueError("top_k must be greater than zero")
    if rerank_top_k is not None and rerank_top_k < 1:
        raise ValueError("rerank_top_k must be greater than zero")

    candidate_text = prepare_candidate_text(candidate_profile)
    candidate_embedding = generate_embedding(candidate_text, model=embedding_model)
    index = job_index
    if index is None:
        if job_embeddings is None:
            raise ValueError("job_embeddings or job_index must be provided")
        job_embeddings_list = list(job_embeddings)
        if not job_embeddings_list:
            return []
        index = DenseJobIndex.build(job_embeddings_list)

    retrieved = index.search(candidate_embedding, top_k=top_k)
    if not retrieved:
        return []
    candidate_level = analyse_candidate(candidate_profile)
    coverage = _skill_coverage(
        _cv_evidenced_skills(candidate_profile, candidate_level["skills"], [hit.job for hit in retrieved]),
        retrieved,
        embedding_model,
    )
    ranked_jobs = rerank_jobs(
        candidate_text,
        retrieved,
        model=cross_encoder,
        top_k=rerank_top_k,
        suitability={
            hit.job_id: assess_suitability(hit.job, candidate_level, coverage.get(hit.job_id))
            for hit in retrieved
        },
        candidate_context=candidate_context_text(candidate_level),
    )
    return _add_reasoning(
        candidate_text,
        ranked_jobs,
        llm_client=llm_client,
        llm_model=llm_model,
        reasoning_top_k=reasoning_top_k,
    )


def recommend_jobs_from_db(
    db: Any,
    *,
    candidate_id: Optional[int] = None,
    email: Optional[str] = None,
    job_index: Optional[DenseJobIndex] = None,
    embedding_model: Any = None,
    cross_encoder: Any = None,
    llm_client: Any = None,
    llm_model: Optional[str] = None,
    reasoning_top_k: Optional[int] = 3,
    top_k: int = 10,
    rerank_top_k: Optional[int] = None,
    job_limit: Optional[int] = None,
    page: int = 1,
    page_size: int = 12,
) -> dict[str, Any]:
    """Recommend processed jobs for a seeker loaded from the existing database.

    Returns a dict with:
        ``items``             — ranked results for the requested page
        ``total_available``   — total eligible jobs in the FAISS index
        ``total_recommended`` — indexed jobs recommended for this candidate's
                                context (see recommendation_threshold())
        ``recommendation_threshold`` — the BGE-M3 cosine cut-off applied
        ``total_ranked``      — re-ranked jobs that pages slice from

    Two stages: FAISS retrieves the ``top_k`` most similar jobs (of the
    target role when one is set), then only those are re-ranked by the
    Cross-Encoder and the suitability factors.
        ``page``              — current page number (1-indexed)
        ``page_size``         — items per page
    """
    candidate = _load_seeker(db, candidate_id=candidate_id, email=email)
    profile = _candidate_profile(db, candidate)
    candidate_text = prepare_candidate_text(profile)
    candidate_level = analyse_candidate(profile)
    target_role = " ".join(str(profile.get("target_role") or "").split())
    released = False

    def release_once() -> None:
        # Return the DB connection before slow model or LLM work only: on a
        # fully cached request the extra round trip (~0.27 s) is skipped.
        nonlocal released
        if not released:
            _release_db_connection(db)
            released = True

    if top_k < 1:
        raise ValueError("top_k must be greater than zero")
    if page < 1:
        raise ValueError("page must be greater than zero")
    if page_size < 1:
        raise ValueError("page_size must be greater than zero")
    if rerank_top_k is not None and rerank_top_k < 1:
        raise ValueError("rerank_top_k must be greater than zero")

    index = job_index
    if index is None:
        index = build_processed_job_index(db, limit=job_limit, embedding_model=embedding_model)
    if index is None:
        return {"items": [], "stretch_items": [], "total_available": 0, "total_recommended": 0, "total_stretch": 0,
                "total_ranked": 0, "page": page, "page_size": page_size}

    total_available = index.size

    # Injected models/clients (tests, experiments) bypass the shared cache.
    cacheable = embedding_model is None and cross_encoder is None and llm_client is None
    text_hash = hashlib.sha256(candidate_text.encode("utf-8")).hexdigest()
    profile_key = (text_hash, id(index), index.size, top_k, "retrieved")

    with INFERENCE_LOCK:
        analysis = _cache_get(profile_key) if cacheable else None
        if analysis is None:
            release_once()
            candidate_embedding = generate_embedding(candidate_text, model=embedding_model)
            # Target-role alignment decides which jobs FAISS may return: the
            # profile vector alone barely reflects the target role, so a plain
            # top-k for a "Data Analyst" was mostly software jobs.
            role = [None] * index.size
            if target_role:
                try:
                    role = role_scores(
                        target_role,
                        [str(_get_value(job, "title") or "") for job in index.jobs],
                        lambda phrases: _skill_embeddings(phrases, model=embedding_model),
                    )
                except (RuntimeError, ValueError, TypeError) as error:
                    logger.warning("Target-role alignment unavailable; ranking by meaning only: %s", error)
            role_by_id = dict(zip(index.job_ids, role))
            if any(score is not None for score in role):
                # Stage 1 (retrieval): FAISS returns the top-k most similar jobs
                # *of the target role*.  None when no such job is indexed:
                # unrelated roles are never recommended in their place.
                matched_ids = [job_id for job_id, score in role_by_id.items() if (score or 0.0) >= ROLE_DOMAIN_MATCH]
                retrieved = index.search(candidate_embedding, top_k=top_k, allowed_job_ids=matched_ids)
                analysis = (retrieved, None, role_by_id, "target_role", len(matched_ids), len(retrieved))
            else:
                # Stage 1 (retrieval), no target role: FAISS returns the top-k
                # most similar jobs; those below the candidate's own relevance
                # cut-off (mean + 0.5 SD of their similarity to all jobs) are dropped.
                all_scores = [hit.similarity_score for hit in index.search(candidate_embedding, top_k=index.size)]
                threshold = recommendation_threshold(all_scores)
                top = index.search(candidate_embedding, top_k=top_k)
                retrieved = [hit for hit in top if hit.similarity_score >= threshold]
                analysis = (retrieved, threshold, {}, "semantic", 0, len(top))
            if cacheable:
                _cache_put(profile_key, analysis, ttl=None)
        retrieved, threshold, role_by_id, pool_mode, role_matched_count, retrieved_count = analysis

        # Stage 2 (re-ranking) over the retrieved top-k only: the Cross-Encoder
        # score, BGE-M3 similarity and the skills / seniority / experience /
        # qualification / role factors form a single final score, which orders
        # the list and labels each job (strong / partial / stretch).  The
        # counts come from those labels.
        pool_key = (text_hash, id(index), index.size, top_k, rerank_top_k, "integrated")
        page_key = (*pool_key, page, page_size, reasoning_top_k, llm_model)
        page_results = _cache_get(page_key) if cacheable else None
        ranking = _cache_get(pool_key) if cacheable else None
        if ranking is None:
            release_once()
            pool = retrieved
            coverage = _skill_coverage(
                _cv_evidenced_skills(profile, candidate_level["skills"], [hit.job for hit in pool]),
                pool,
                embedding_model,
            )
            fits = {
                hit.job_id: assess_suitability(hit.job, candidate_level, coverage.get(hit.job_id))
                for hit in pool
            }
            for job_id, fit in fits.items():
                fit["factors"]["role"] = role_by_id.get(job_id)   # None outside target-role mode
            context = candidate_context_text(candidate_level)
            if target_role:
                context = f"Target role: {target_role}" + (f"; {context}" if context else "")
            scored = rerank_jobs(
                candidate_text,
                pool,
                model=cross_encoder,
                top_k=None,
                suitability=fits,
                candidate_context=context,
            ) if pool else []
            scored = _verified_first(scored)
            stretch = sum(1 for result in scored if result["suitability"]["fit"] == "stretch")
            unverified = sum(1 for result in scored if result["suitability"]["fit"] == "unverified")
            ranking = (scored[:rerank_top_k] if rerank_top_k else scored, len(scored) - stretch, stretch, unverified)
            if cacheable:
                _cache_put(pool_key, ranking, ttl=None)
        ranked_jobs, recommended_count, stretch_count, unverified_count = ranking

    # Pages list the recommended jobs only; stretch roles (above the
    # candidate's level) are returned apart, in their ranked order.
    recommended_jobs = [r for r in ranked_jobs if (r.get("suitability") or {}).get("fit") != "stretch"]
    stretch_jobs = [r for r in ranked_jobs if (r.get("suitability") or {}).get("fit") == "stretch"]

    if page_results is None:
        if llm_call_expected(llm_client):
            release_once()   # the LLM call can take seconds
        # Paginate: slice the ranked list into the requested page window
        start = (page - 1) * page_size
        end   = start + page_size
        page_results = _add_reasoning(
            candidate_text,
            recommended_jobs[start:end],
            llm_client=llm_client,
            llm_model=llm_model,
            reasoning_top_k=reasoning_top_k,
        )
        if cacheable:
            _cache_put(page_key, page_results)

    return {
        "items": page_results,
        # The seeker's skills as their CV evidences them, for the job cards'
        # matched-skill marks (the profile list alone missed project skills).
        "candidate_skills": _cv_evidenced_skills(
            profile, candidate_level["skills"],
            [r["job"] for r in [*page_results, *stretch_jobs] if r.get("job") is not None],
        ),
        # Stretch roles, listed apart from the recommended pages (no LLM reasoning).
        "stretch_items": stretch_jobs,
        "total_available": total_available,
        # Relevant jobs whose integrated final score is a strong or partial
        # match; "stretch" jobs scored lower and are listed after them.
        "total_recommended": recommended_count,
        "total_stretch": stretch_count,
        # Of the recommended jobs, those whose posting is too incomplete to verify the fit.
        "total_unverified": unverified_count,
        "candidate_level": {
            "career_level": (SUITABILITY_LEVELS[candidate_level["level_rank"]]
                             if candidate_level["level_rank"] is not None else None),
            "experience_years": candidate_level["years"],   # None: no CV to read it from
            "degree": candidate_level["degree"],
            "studying": candidate_level["studying"],
            "has_cv": candidate_level["has_cv"],
            # "target_role": only jobs of the target role were ranked (none when
            #   role_matched_jobs is 0: no such postings are indexed yet);
            # "semantic": no target role set / recognised, closest jobs by meaning.
            "target_role": target_role or None,
            "role_filter": pool_mode,
            "role_matched_jobs": role_matched_count,
            # Stage 1: jobs FAISS returned (top_k); stage 2 re-ranks these.
            "retrieval_top_k": top_k,
            "retrieved_jobs": retrieved_count,
        },
        "recommendation_threshold": round(threshold, 4) if threshold is not None else None,
        # Recommended jobs the pages slice from (stretch roles are in stretch_items).
        "total_ranked": len(recommended_jobs),
        "page": page,
        "page_size": page_size,
    }
