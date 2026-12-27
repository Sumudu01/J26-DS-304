import pytest

from app.components.skill_gap.semantic_matching_service import cosine_similarity, match_skills


def test_exact_alias_match_skips_embedding():
    def unexpected_embedding(_text):
        raise AssertionError("Embeddings should not be generated for exact matches.")

    result = match_skills([" JS ", "JavaScript"], ["JavaScript"], embedding_fn=unexpected_embedding)

    assert result["exact_matches"] == [
        {"candidate_skill": "JavaScript", "required_skill": "JavaScript"}
    ]
    assert result["potential_semantic_matches"] == []
    assert result["missing_skills"] == []
    assert result["semantic_matching_error"] is None


def test_semantic_match_returns_score_and_consumes_required_skill():
    vectors = {
        "K8s": [1.0, 0.0],
        "Kubernetes": [0.98, 0.2],
    }

    def embedding_fn(text):
        return vectors[text.removeprefix("Technical skill: ").removesuffix(".")]

    result = match_skills(["K8s"], ["Kubernetes"], embedding_fn=embedding_fn)

    assert result["exact_matches"] == []
    assert result["potential_semantic_matches"] == [{
        "candidate_skill": "K8s",
        "required_skill": "Kubernetes",
        "similarity": pytest.approx(0.9798),
    }]
    assert result["missing_skills"] == []


def test_related_field_alone_does_not_pass_similarity_threshold():
    vectors = {
        "Frontend development": [1.0, 0.0],
        "Backend development": [0.8, 0.6],
    }

    def embedding_fn(text):
        return vectors[text.removeprefix("Technical skill: ").removesuffix(".")]

    result = match_skills(
        ["Frontend development"],
        ["Backend development"],
        embedding_fn=embedding_fn,
    )

    assert result["potential_semantic_matches"] == []
    assert result["missing_skills"] == ["Backend development"]


def test_ambiguous_best_match_is_not_suggested():
    vectors = {
        "Platform A": [1.0, 0.0],
        "Platform B": [0.0, 1.0],
        "Required X": [0.96, 0.28],
        "Required Y": [0.95, 0.3122499],
    }

    def embedding_fn(text):
        return vectors[text.removeprefix("Technical skill: ").removesuffix(".")]

    result = match_skills(
        ["Platform A", "Platform B"],
        ["Required X", "Required Y"],
        embedding_fn=embedding_fn,
        similarity_threshold=0.8,
        ambiguity_margin=0.05,
    )

    assert result["potential_semantic_matches"] == []
    assert result["missing_skills"] == ["Required X", "Required Y"]


def test_embedding_failure_preserves_exact_results_and_marks_other_skills_missing():
    def failed_embedding(_text):
        raise RuntimeError("model unavailable")

    result = match_skills(
        ["JS", "React"],
        ["JavaScript", "Python"],
        embedding_fn=failed_embedding,
    )

    assert result["exact_matches"] == [
        {"candidate_skill": "JavaScript", "required_skill": "JavaScript"}
    ]
    assert result["potential_semantic_matches"] == []
    assert result["missing_skills"] == ["Python"]
    assert "RuntimeError" in result["semantic_matching_error"]
    assert "model unavailable" not in result["semantic_matching_error"]


def test_cosine_similarity_checks_vectors():
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 1.0], [1.0, 1.0]) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        cosine_similarity([1.0], [1.0, 0.0])