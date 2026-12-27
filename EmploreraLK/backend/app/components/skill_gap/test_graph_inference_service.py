from app.components.skill_gap.graph_inference_service import (
    PREREQUISITE_FOR,
    RECOMMENDED_PRIOR_KNOWLEDGE,
    SAMPLE_PREREQUISITE_RELATIONSHIPS,
    EvidenceSource,
    SkillRelationship,
    infer_hidden_skill_gaps,
)
from app.components.skill_gap.verified_skill_relationships import (
    VERIFIED_SKILL_RELATIONSHIPS,
)


def test_default_relationships_are_source_backed_and_explain_the_path():
    result = infer_hidden_skill_gaps(["Linear Algebra"], ["Machine Learning"])

    assert result["explicit_missing_skills"] == ["Machine Learning"]
    assert [gap["skill"] for gap in result["hidden_gaps"]] == [
        "Multivariable Calculus",
        "Probability",
    ]
    assert result["hidden_gaps"][0]["explanations"][0]["path"] == [
        "Multivariable Calculus",
        "Machine Learning",
    ]
    assert all(
        source["verified"] is True
        and source["source_url"].startswith("https://")
        and source["requirement_level"] == (
            "required"
            if relationship["relationship_type"] == PREREQUISITE_FOR
            else "recommended"
        )
        for relationship in result["graph"]["relationships"]
        for source in relationship["evidence_sources"]
    )


def test_walks_multiple_prerequisite_hops_using_source_backed_edges():
    evidence = _verified_evidence()
    result = infer_hidden_skill_gaps(
        [],
        ["Advanced Analytics"],
        relationships=(
            SkillRelationship("Foundations", "Intermediate Methods", PREREQUISITE_FOR, (evidence,)),
            SkillRelationship("Intermediate Methods", "Advanced Analytics", PREREQUISITE_FOR, (evidence,)),
        ),
    )

    assert [gap["skill"] for gap in result["hidden_gaps"]] == [
        "Intermediate Methods",
        "Foundations",
    ]
    assert result["hidden_gaps"][1]["explanations"][0]["path"] == [
        "Foundations",
        "Intermediate Methods",
        "Advanced Analytics",
    ]


def test_does_not_duplicate_gaps_or_reclassify_explicit_missing_requirements():
    evidence = _verified_evidence()
    result = infer_hidden_skill_gaps(
        ["JavaScript"],
        ["React", "TensorFlow", "Machine Learning", "Tensorflow"],
        relationships=(
            SkillRelationship("Python", "TensorFlow", PREREQUISITE_FOR, (evidence,)),
            SkillRelationship("Python", "Machine Learning", PREREQUISITE_FOR, (evidence,)),
        ),
    )

    assert result["explicit_missing_skills"] == ["React", "TensorFlow", "Machine Learning"]
    hidden_names = [gap["skill"] for gap in result["hidden_gaps"]]
    assert hidden_names.count("Python") == 1
    assert "Machine Learning" not in hidden_names
    assert "React" not in hidden_names
    python_gap = next(gap for gap in result["hidden_gaps"] if gap["skill"] == "Python")
    assert len(python_gap["explanations"]) == 2


def test_normalizes_candidate_skills_and_does_not_infer_present_prerequisites():
    result = infer_hidden_skill_gaps(
        [" PyThOn ", "python", "machine learning"],
        ["TensorFlow"],
        relationships=SAMPLE_PREREQUISITE_RELATIONSHIPS,
    )

    assert result["candidate_skills"] == ["Python", "Machine Learning"]
    assert result["hidden_gaps"] == []


def test_missing_next_js_prerequisites_are_inferred_with_evidence_paths():
    result = infer_hidden_skill_gaps(["JavaScript"], ["Next.js"])

    gaps_by_skill = {gap["skill"]: gap for gap in result["hidden_gaps"]}
    assert result["explicit_missing_skills"] == ["Next.js"]
    assert set(gaps_by_skill) == {"HTML", "CSS"}
    for skill, gap in gaps_by_skill.items():
        assert gap["explanations"][0]["explicit_missing_skill"] == "Next.js"
        assert gap["explanations"][0]["path"] == [skill, "Next.js"]
        assert gap["explanations"][0]["relationship_types"] == [PREREQUISITE_FOR]
        assert all(
            source["verified"] is True
            and source["requirement_level"] == "required"
            and source["source_url"].startswith("https://")
            and source["evidence_scope"]
            for source in gap["explanations"][0]["evidence_sources"]
        )


def test_present_next_js_prerequisites_are_not_inferred_as_hidden_gaps():
    result = infer_hidden_skill_gaps(["JavaScript", "HTML", "CSS"], ["Next.js"])

    assert result["explicit_missing_skills"] == ["Next.js"]
    assert result["hidden_gaps"] == []


def test_unverified_sample_relationships_are_not_eligible_for_inference():
    result = infer_hidden_skill_gaps(
        [], 
        ["React"],
        relationships=SAMPLE_PREREQUISITE_RELATIONSHIPS,
    )

    assert result["explicit_missing_skills"] == ["React"]
    assert result["hidden_gaps"] == []
    assert result["graph"]["relationships"]


def test_traversal_handles_cycles_and_custom_evidence():
    evidence = _verified_evidence()
    relationships = (
        SkillRelationship("A", "B", PREREQUISITE_FOR, (evidence,)),
        SkillRelationship("B", "A", PREREQUISITE_FOR, (evidence,)),
        SkillRelationship("B", "C", PREREQUISITE_FOR, (evidence,)),
    )

    result = infer_hidden_skill_gaps([], ["C"], relationships=relationships)

    assert result["explicit_missing_skills"] == ["C"]
    assert [gap["skill"] for gap in result["hidden_gaps"]] == ["B", "A"]
    assert result["hidden_gaps"][1]["explanations"][0]["path"] == ["A", "B", "C"]


def test_graph_exposes_sample_edges_even_when_no_requirements_are_missing():
    result = infer_hidden_skill_gaps(
        ["Python", "Machine Learning"],
        ["Machine Learning"],
        relationships=SAMPLE_PREREQUISITE_RELATIONSHIPS,
    )

    assert result["explicit_missing_skills"] == []
    assert result["hidden_gaps"] == []
    assert len(result["graph"]["relationships"]) == len(SAMPLE_PREREQUISITE_RELATIONSHIPS)


def _verified_evidence(requirement_level="required"):
    return EvidenceSource(
        source_type="official_educational_source",
        source_name="Test university course prerequisites",
        verified=True,
        note="Test-only source-backed evidence.",
        source_url="https://university.example/course-prerequisites",
        evidence_scope="Course prerequisite only; not a universal job requirement.",
        requirement_level=requirement_level,
    )


def test_recommended_relationship_is_not_used_as_a_required_prerequisite():
    result = infer_hidden_skill_gaps(
        [],
        ["Next.js"],
        relationships=(
            SkillRelationship("React", "Next.js", PREREQUISITE_FOR, (_verified_evidence("recommended"),)),
        ),
    )

    assert result["explicit_missing_skills"] == ["Next.js"]
    assert result["hidden_gaps"] == []


def test_relationship_with_any_unverified_evidence_is_not_used_for_inference():
    unverified_evidence = EvidenceSource(
        source_type="development_sample",
        source_name="Unverified sample",
        verified=False,
        note="Not validated.",
    )
    result = infer_hidden_skill_gaps(
        [],
        ["Next.js"],
        relationships=(
            SkillRelationship(
                "React",
                "Next.js",
                PREREQUISITE_FOR,
                (_verified_evidence(), unverified_evidence),
            ),
        ),
    )

    assert result["hidden_gaps"] == []


def test_recommended_prior_knowledge_is_returned_but_not_inferred():
    evidence = _verified_evidence("recommended")
    result = infer_hidden_skill_gaps(
        [],
        ["Next.js"],
        relationships=(
            SkillRelationship(
                "React",
                "Next.js",
                RECOMMENDED_PRIOR_KNOWLEDGE,
                (evidence,),
            ),
        ),
    )
    assert result["hidden_gaps"] == []
    assert result["hidden_gaps"] == []
    assert result["graph"]["relationships"][0]["relationship_type"] == (
        RECOMMENDED_PRIOR_KNOWLEDGE
    )


def test_duplicate_relationships_merge_evidence_and_do_not_duplicate_hidden_gaps():
    first_evidence = _verified_evidence()
    second_evidence = EvidenceSource(
        source_type="official_educational_source",
        source_name="Another official course",
        verified=True,
        note="A second source supports this same scoped prerequisite.",
        source_url="https://university.example/another-course",
        evidence_scope="Prerequisite for this course only; not a universal job requirement.",
        requirement_level="required",
    )
    relationship = SkillRelationship(
        "JS",
        "React",
        PREREQUISITE_FOR,
        (first_evidence,),
    )
    duplicate = SkillRelationship(
        "JavaScript",
        "React",
        PREREQUISITE_FOR,
        (first_evidence, second_evidence),
    )

    result = infer_hidden_skill_gaps(
        [],
        ["React"],
        relationships=(relationship, duplicate),
    )

    assert len(result["graph"]["relationships"]) == 1
    assert len(result["graph"]["relationships"][0]["evidence_sources"]) == 2
    assert [gap["skill"] for gap in result["hidden_gaps"]] == ["JavaScript"]
    assert len(result["hidden_gaps"][0]["explanations"]) == 1


def test_unsupported_relationship_type_does_not_create_hidden_gap():
    evidence = _verified_evidence()
    result = infer_hidden_skill_gaps(
        [],
        ["React"],
        relationships=(
            SkillRelationship("JavaScript", "React", "RELATED_TO", (evidence,)),
        ),
    )

    assert result["hidden_gaps"] == []
    assert result["graph"]["relationships"] == []
