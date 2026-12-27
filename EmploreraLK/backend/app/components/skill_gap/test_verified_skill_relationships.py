from app.components.skill_gap.graph_inference_service import (
    PREREQUISITE_FOR,
    RECOMMENDED_PRIOR_KNOWLEDGE,
    infer_hidden_skill_gaps,
)
from app.components.skill_gap.normalization import normalize_skill
from app.components.skill_gap.verified_skill_relationships import (
    VERIFIED_SKILL_RELATIONSHIPS,
)


def test_dataset_contains_source_backed_prerequisites_and_recommendations():
    assert len(VERIFIED_SKILL_RELATIONSHIPS) == 16

    for relationship in VERIFIED_SKILL_RELATIONSHIPS:
        assert relationship.relationship_type in {
            PREREQUISITE_FOR,
            RECOMMENDED_PRIOR_KNOWLEDGE,
        }
        assert normalize_skill(relationship.source_skill) == relationship.source_skill
        assert normalize_skill(relationship.target_skill) == relationship.target_skill
        assert relationship.evidence_sources
        for evidence in relationship.evidence_sources:
            assert evidence.verified is True
            assert evidence.source_name
            assert evidence.source_url.startswith("https://")
            assert evidence.note
            assert evidence.evidence_scope
            assert "not a universal" in evidence.evidence_scope
            if relationship.relationship_type == PREREQUISITE_FOR:
                assert evidence.requirement_level == "required"
            else:
                assert evidence.requirement_level == "recommended"

    assert sum(
        relationship.relationship_type == PREREQUISITE_FOR
        for relationship in VERIFIED_SKILL_RELATIONSHIPS
    ) == 7
    assert sum(
        relationship.relationship_type == RECOMMENDED_PRIOR_KNOWLEDGE
        for relationship in VERIFIED_SKILL_RELATIONSHIPS
    ) == 9


def test_default_inference_uses_source_backed_relationships():
    result = infer_hidden_skill_gaps([], ["Machine Learning"])

    assert result["explicit_missing_skills"] == ["Machine Learning"]
    assert {gap["skill"] for gap in result["hidden_gaps"]} == {
        "Multivariable Calculus",
        "Linear Algebra",
        "Probability",
    }
    assert all(
        evidence["verified"]
        and evidence["source_url"].startswith("https://")
        and evidence["requirement_level"] == "required"
        for gap in result["hidden_gaps"]
        for explanation in gap["explanations"]
        for evidence in explanation["evidence_sources"]
    )


def test_normalized_requirement_aliases_reach_the_same_relationships():
    result = infer_hidden_skill_gaps(["JS"], ["Next.js"])

    assert result["candidate_skills"] == ["JavaScript"]
    assert result["explicit_missing_skills"] == ["Next.js"]
    gaps = {gap["skill"]: gap for gap in result["hidden_gaps"]}
    assert set(gaps) == {"HTML", "CSS"}
    assert gaps["HTML"]["explanations"][0]["path"] == ["HTML", "Next.js"]
    assert gaps["CSS"]["explanations"][0]["path"] == ["CSS", "Next.js"]
    for gap in gaps.values():
        evidence = gap["explanations"][0]["evidence_sources"][0]
        assert evidence["source_name"] == "Next.js React Foundations prerequisite knowledge"
        assert evidence["source_url"] == "https://nextjs.org/learn/react-foundations"
        assert evidence["verified"] is True
        assert evidence["requirement_level"] == "required"


def test_recommendation_edges_load_with_evidence_but_do_not_infer_hidden_gaps():
    result = infer_hidden_skill_gaps([], ["Machine Learning"])

    recommendations = [
        relationship
        for relationship in result["graph"]["relationships"]
        if relationship["relationship_type"] == RECOMMENDED_PRIOR_KNOWLEDGE
    ]
    assert len(recommendations) == 9
    assert {gap["skill"] for gap in result["hidden_gaps"]} == {
        "Multivariable Calculus", "Linear Algebra", "Probability",
    }
    assert all(
        evidence["verified"] is True
        and evidence["requirement_level"] == "recommended"
        and evidence["source_name"]
        and evidence["source_url"].startswith("https://")
        and evidence["note"]
        and evidence["evidence_scope"]
        for relationship in recommendations
        for evidence in relationship["evidence_sources"]
    )


def test_normalization_aliases_share_recommended_graph_nodes():
    result = infer_hidden_skill_gaps(
        ["numpy", "SKLEARN", "pytorch"],
        ["Machine Learning", "Scikit-learn", "PyTorch"],
    )

    assert result["candidate_skills"] == ["NumPy", "scikit-learn", "PyTorch"]
