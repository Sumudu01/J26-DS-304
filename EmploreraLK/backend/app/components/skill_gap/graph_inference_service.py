"""In-memory, evidence-backed skill relationship graph inference."""

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from typing import Iterable, Optional
from urllib.parse import urlparse

from app.components.skill_gap.normalization import normalize_skill, normalize_skills

PREREQUISITE_FOR = "PREREQUISITE_FOR"
RECOMMENDED_PRIOR_KNOWLEDGE = "RECOMMENDED_PRIOR_KNOWLEDGE"
SUPPORTED_RELATIONSHIP_TYPES = {
    PREREQUISITE_FOR,
    RECOMMENDED_PRIOR_KNOWLEDGE,
}


@dataclass(frozen=True)
class EvidenceSource:
    source_type: str
    source_name: str
    verified: bool
    note: str
    source_url: str = ""
    evidence_scope: str = ""
    requirement_level: str = ""


@dataclass(frozen=True)
class SkillRelationship:
    source_skill: str
    target_skill: str
    relationship_type: str
    evidence_sources: tuple[EvidenceSource, ...]


_SAMPLE_EVIDENCE = EvidenceSource(
    source_type="development_sample",
    source_name="Initial skill-gap development sample",
    verified=False,
    note="Illustrative relationship only; not validated research evidence.",
)

# Unverified examples remain available for isolated traversal tests only.
SAMPLE_PREREQUISITE_RELATIONSHIPS = (
    SkillRelationship("Python", "Machine Learning", PREREQUISITE_FOR, (_SAMPLE_EVIDENCE,)),
    SkillRelationship("Machine Learning", "TensorFlow", PREREQUISITE_FOR, (_SAMPLE_EVIDENCE,)),
    SkillRelationship("JavaScript", "React", PREREQUISITE_FOR, (_SAMPLE_EVIDENCE,)),
    SkillRelationship("HTML", "CSS", PREREQUISITE_FOR, (_SAMPLE_EVIDENCE,)),
)


def _skill_key(value: str) -> str:
    return value.casefold()


def _relationship_payload(relationship: SkillRelationship) -> dict:
    source_skill = normalize_skill(relationship.source_skill)
    target_skill = normalize_skill(relationship.target_skill)
    if source_skill is None or target_skill is None:
        raise ValueError("Skill relationships must have non-empty skill names.")
    return {
        "source": f"skill:{_skill_key(source_skill)}",
        "target": f"skill:{_skill_key(target_skill)}",
        "relationship_type": relationship.relationship_type,
        "evidence_sources": [asdict(source) for source in relationship.evidence_sources],
    }


def infer_hidden_skill_gaps(
    candidate_skills: Optional[Iterable[object] | str],
    target_required_skills: Optional[Iterable[object] | str],
    *,
    relationships: Optional[Iterable[SkillRelationship]] = None,
) -> dict:
    """Find absent prerequisites of explicitly missing target-role skills.

    Prerequisite edges point from a prerequisite to the skill that depends on
    it. Traversal walks those edges backward from each explicit missing skill.
    """
    if relationships is None:
        from app.components.skill_gap.verified_skill_relationships import (
            VERIFIED_SKILL_RELATIONSHIPS,
        )

        relationships = VERIFIED_SKILL_RELATIONSHIPS

    candidates = normalize_skills(candidate_skills)
    requirements = normalize_skills(target_required_skills)
    candidate_keys = {_skill_key(skill) for skill in candidates}
    requirement_keys = {_skill_key(skill) for skill in requirements}
    explicit_missing = [
        skill for skill in requirements if _skill_key(skill) not in candidate_keys
    ]
    explicit_missing_keys = {_skill_key(skill) for skill in explicit_missing}

    normalized_relationships_by_key: dict[
        tuple[str, str, str], SkillRelationship
    ] = {}
    prerequisites_by_skill: dict[str, list[SkillRelationship]] = defaultdict(list)
    skill_names: dict[str, str] = {}
    for relationship in relationships:
        if relationship.relationship_type not in SUPPORTED_RELATIONSHIP_TYPES:
            continue
        prerequisite = normalize_skill(relationship.source_skill)
        dependent = normalize_skill(relationship.target_skill)
        if prerequisite is None or dependent is None:
            raise ValueError("Skill relationships must have non-empty skill names.")
        normalized = SkillRelationship(
            source_skill=prerequisite,
            target_skill=dependent,
            relationship_type=relationship.relationship_type,
            evidence_sources=relationship.evidence_sources,
        )
        relationship_key = (
            _skill_key(prerequisite),
            _skill_key(dependent),
            normalized.relationship_type,
        )
        existing = normalized_relationships_by_key.get(relationship_key)
        if existing:
            evidence_sources = list(existing.evidence_sources)
            evidence_sources.extend(
                source
                for source in normalized.evidence_sources
                if source not in evidence_sources
            )
            normalized = SkillRelationship(
                source_skill=prerequisite,
                target_skill=dependent,
                relationship_type=normalized.relationship_type,
                evidence_sources=tuple(evidence_sources),
            )
        normalized_relationships_by_key[relationship_key] = normalized
        skill_names.setdefault(_skill_key(prerequisite), prerequisite)
        skill_names.setdefault(_skill_key(dependent), dependent)

    normalized_relationships = list(normalized_relationships_by_key.values())
    inference_relationships = [
        relationship
        for relationship in normalized_relationships
        if _is_verified_required_relationship(relationship)
    ]
    prerequisites_by_skill = defaultdict(list)
    for relationship in inference_relationships:
        prerequisites_by_skill[_skill_key(relationship.target_skill)].append(relationship)

    for skill in candidates + requirements:
        skill_names.setdefault(_skill_key(skill), skill)

    hidden_by_key: dict[str, dict] = {}
    for missing_skill in explicit_missing:
        missing_key = _skill_key(missing_skill)
        visited = {missing_key}
        pending = deque([(missing_key, [missing_key])])
        while pending:
            current_key, path_to_requirement = pending.popleft()
            for relationship in prerequisites_by_skill.get(current_key, []):
                prerequisite_key = _skill_key(relationship.source_skill)
                if prerequisite_key in visited:
                    continue
                visited.add(prerequisite_key)
                path = [prerequisite_key, *path_to_requirement]

                if (
                    prerequisite_key not in candidate_keys
                    and prerequisite_key not in requirement_keys
                ):
                    explanation = {
                        "explicit_missing_skill": missing_skill,
                        "path": [skill_names[key] for key in path],
                        "relationship_types": [
                            PREREQUISITE_FOR for _ in range(len(path) - 1)
                        ],
                        "evidence_sources": [
                            asdict(source)
                            for path_relationship in _relationships_for_path(
                                path, inference_relationships
                            )
                            for source in path_relationship.evidence_sources
                        ],
                    }
                    gap = hidden_by_key.setdefault(prerequisite_key, {
                        "skill": skill_names[prerequisite_key],
                        "explanations": [],
                    })
                    explanation_key = (
                        explanation["explicit_missing_skill"],
                        tuple(explanation["path"]),
                    )
                    existing_keys = {
                        (item["explicit_missing_skill"], tuple(item["path"]))
                        for item in gap["explanations"]
                    }
                    if explanation_key not in existing_keys:
                        gap["explanations"].append(explanation)

                pending.append((prerequisite_key, path))

    hidden_keys = set(hidden_by_key)
    nodes = [
        {
            "id": f"skill:{key}",
            "name": name,
            "candidate_has_skill": key in candidate_keys,
            "is_target_requirement": key in requirement_keys,
            "is_explicitly_missing": key in explicit_missing_keys,
            "is_potential_hidden_gap": key in hidden_keys,
        }
        for key, name in skill_names.items()
    ]
    graph_relationships = [
        _relationship_payload(relationship)
        for relationship in normalized_relationships
    ]

    return {
        "candidate_skills": candidates,
        "target_required_skills": requirements,
        "explicit_missing_skills": explicit_missing,
        "hidden_gaps": list(hidden_by_key.values()),
        "graph": {
            "nodes": nodes,
            "relationships": graph_relationships,
        },
    }


def _relationships_for_path(
    path: list[str],
    relationships: list[SkillRelationship],
) -> list[SkillRelationship]:
    by_pair = {
        (_skill_key(item.source_skill), _skill_key(item.target_skill)): item
        for item in relationships
        if item.relationship_type == PREREQUISITE_FOR
    }
    return [
        by_pair[(_skill_key(prerequisite), _skill_key(dependent))]
        for prerequisite, dependent in zip(path, path[1:])
        if (_skill_key(prerequisite), _skill_key(dependent)) in by_pair
    ]


def _is_verified_required_relationship(relationship: SkillRelationship) -> bool:
    if relationship.relationship_type != PREREQUISITE_FOR:
        return False
    return _has_verified_evidence(relationship, requirement_level="required")


def _has_verified_evidence(
    relationship: SkillRelationship,
    *,
    requirement_level: str,
) -> bool:
    return bool(relationship.evidence_sources) and all(
        source.verified is True
        and bool(source.source_name.strip())
        and bool(source.note.strip())
        and source.requirement_level == requirement_level
        and bool(source.evidence_scope.strip())
        and urlparse(source.source_url).scheme == "https"
        and bool(urlparse(source.source_url).netloc)
        for source in relationship.evidence_sources
    )
