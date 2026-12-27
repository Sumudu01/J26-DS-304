import math
import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Optional

from app.components.skill_gap.normalization import normalize_skills

DEFAULT_SIMILARITY_THRESHOLD = 0.92
DEFAULT_AMBIGUITY_MARGIN = 0.05


def _required_skill_names(skills: Optional[Iterable[object] | str]) -> list[str]:
    if skills is None:
        return []
    values = re.split(r"[,;\n|]+", skills) if isinstance(skills, str) else skills
    unique = []
    seen = set()
    for value in values:
        if value is None:
            continue
        name = " ".join(str(value).split())
        key = name.casefold()
        if name and key not in seen:
            unique.append(name)
            seen.add(key)
    return unique


def _vector(values: Any) -> list[float]:
    if hasattr(values, "tolist"):
        values = values.tolist()
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise ValueError("Embedding must be a one-dimensional sequence of numbers.")
    result = [float(value) for value in values]
    if not result or any(not math.isfinite(value) for value in result):
        raise ValueError("Embedding must contain finite numeric values.")
    return result


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """Return cosine similarity for two non-empty, same-sized vectors."""
    if not left or not right or len(left) != len(right):
        raise ValueError("Embeddings must be non-empty and have matching dimensions.")
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        raise ValueError("Cannot compare a zero-length embedding.")
    score = sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)
    return max(-1.0, min(1.0, score))


def _generate_embedding(text: str) -> list[float]:
    from app.components.matching.embeddings import generate_embedding

    return generate_embedding(text)


def _best_index(scores: dict[tuple[int, int], float], fixed_index: int, *, candidate_axis: bool) -> int:
    possible_indices = sorted(
        pair[1] if candidate_axis else pair[0]
        for pair in scores
        if (pair[0] if candidate_axis else pair[1]) == fixed_index
    )
    if not possible_indices:
        raise ValueError("No similarity scores available for comparison.")
    return max(
        possible_indices,
        key=lambda other: scores[(fixed_index, other) if candidate_axis else (other, fixed_index)],
    )


def match_skills(
    candidate_skills: Optional[Iterable[object] | str],
    required_skills: Optional[Iterable[object] | str],
    *,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
    embedding_fn: Optional[Callable[[str], Sequence[float]]] = None,
) -> dict[str, Any]:
    """Match exact candidate skills first, then suggest conservative semantic pairs.

    Semantic matches are one-to-one mutual-best suggestions. Required skills that
    do not qualify as an exact or semantic match remain in ``missing_skills``.
    """
    if not math.isfinite(similarity_threshold) or not 0.0 <= similarity_threshold <= 1.0:
        raise ValueError("similarity_threshold must be between 0 and 1.")
    if not math.isfinite(ambiguity_margin) or ambiguity_margin < 0.0:
        raise ValueError("ambiguity_margin must be a non-negative finite number.")

    candidates = normalize_skills(candidate_skills)
    required = _required_skill_names(required_skills)
    candidate_by_key = {skill.casefold(): skill for skill in candidates}

    exact_matches = []
    unmatched_required = []
    for skill in required:
        candidate = candidate_by_key.get(skill.casefold())
        if candidate is None:
            unmatched_required.append(skill)
        else:
            exact_matches.append({"candidate_skill": candidate, "required_skill": skill})

    exact_candidate_keys = {match["candidate_skill"].casefold() for match in exact_matches}
    unmatched_candidates = [
        skill for skill in candidates if skill.casefold() not in exact_candidate_keys
    ]
    result: dict[str, Any] = {
        "exact_matches": exact_matches,
        "potential_semantic_matches": [],
        "missing_skills": list(unmatched_required),
        "semantic_matching_error": None,
    }
    if not unmatched_candidates or not unmatched_required:
        return result

    embed = embedding_fn or _generate_embedding
    try:
        candidate_vectors = [
            _vector(embed(f"Technical skill: {skill}.")) for skill in unmatched_candidates
        ]
        required_vectors = [
            _vector(embed(f"Technical skill: {skill}.")) for skill in unmatched_required
        ]
        scores = {
            (candidate_index, required_index): cosine_similarity(candidate_vector, required_vector)
            for candidate_index, candidate_vector in enumerate(candidate_vectors)
            for required_index, required_vector in enumerate(required_vectors)
        }

        candidate_best = {
            candidate_index: _best_index(scores, candidate_index, candidate_axis=True)
            for candidate_index in range(len(unmatched_candidates))
        }
        required_best = {
            required_index: _best_index(scores, required_index, candidate_axis=False)
            for required_index in range(len(unmatched_required))
        }

        semantic_matches = []
        matched_required_indices = set()
        for candidate_index, required_index in candidate_best.items():
            if required_best[required_index] != candidate_index:
                continue
            score = scores[(candidate_index, required_index)]
            if score < similarity_threshold:
                continue
            candidate_alternatives = [
                scores[(candidate_index, other_index)]
                for other_index in range(len(unmatched_required))
                if other_index != required_index
            ]
            required_alternatives = [
                scores[(other_index, required_index)]
                for other_index in range(len(unmatched_candidates))
                if other_index != candidate_index
            ]
            if candidate_alternatives and score - max(candidate_alternatives) < ambiguity_margin:
                continue
            if required_alternatives and score - max(required_alternatives) < ambiguity_margin:
                continue
            semantic_matches.append({
                "candidate_skill": unmatched_candidates[candidate_index],
                "required_skill": unmatched_required[required_index],
                "similarity": round(score, 4),
            })
            matched_required_indices.add(required_index)

        result["potential_semantic_matches"] = semantic_matches
        result["missing_skills"] = [
            skill
            for index, skill in enumerate(unmatched_required)
            if index not in matched_required_indices
        ]
    except Exception as error:
        result["semantic_matching_error"] = (
            f"Semantic matching unavailable ({type(error).__name__}); "
            "unmatched required skills were left missing."
        )
    return result