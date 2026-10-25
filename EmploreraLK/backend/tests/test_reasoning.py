"""Tests for grounded LLM alignment reasoning (no network: the LLM is a fake client)."""

from app.components.matching.services import pipeline
from app.components.matching.services import reasoning as R

# Excerpt of a real posting from the live data ("Senior Data Engineer (Azure Databricks / PySpark)").
JOB_DESCRIPTION = """Key Responsibilities
- Build PySpark/Spark transformations and Delta Lake processing on Azure Databricks.
- Integrate Databricks outputs/inputs with Profisee and downstream Azure services.
Must-Have Experience & Skills
- Overall 7+ years of experience and 5+ years data engineering with strong production PySpark/Spark experience.
- Strong Azure Databricks, Delta Lake, SQL and ADLS Gen2.
- Strong data-quality/testing practices and Git/CI/CD.
Preferred / Nice-to-Have
- Databricks certification.
- Azure Data Factory or equivalent orchestration.
- Purview/Unity Catalog governance exposure."""

JOB = {"title": "Senior Data Engineer", "company": "Example", "description_raw": JOB_DESCRIPTION}
CANDIDATE = "Target role: Data Engineer\nTechnical skills: Python, SQL, Azure, GitHub"


def _result(job_id=1, job=JOB):
    return {"job_id": job_id, "job": job, "retrieval_similarity_score": 0.6, "cross_encoder_score": -3.0,
            "suitability": {"fit": "partial", "suitability": 0.6, "reasons": []}}


def test_prompt_keeps_style_and_states_the_grounding_rules():
    prompt = R._prompt(CANDIDATE, _result())
    # existing style and keys are preserved
    assert prompt.startswith("Assess this candidate-job match using only the supplied information.")
    assert "fit_summary, matching_skills, skill_gaps, evidence, risks, recommendation" in prompt
    # grounding, coverage of every section, priority labels and wording
    assert "never add skills, tools or technologies it does not name" in prompt
    assert "responsibilities, requirements or must-have, and preferred or nice-to-have" in prompt
    assert '"Unspecified:"' not in prompt and "without priority wording gets no label" in prompt
    for label in ('"Mandatory:"', '"Nice-to-have:"'):
        assert label in prompt
    assert R.NOT_EVIDENCED in prompt
    # the actual job description and candidate profile are what the model sees
    assert "Azure Data Factory or equivalent orchestration" in prompt
    assert CANDIDATE in prompt


def test_invented_skills_are_removed_and_listed_ones_kept():
    out = R._grounded_skills({
        "matching_skills": ["SQL", "Kubernetes"],
        "skill_gaps": ["Mandatory: Git/CI/CD", "Nice-to-have: Azure Data Factory",
                       "Mandatory: Hadoop", "Nice-to-have: dbt", "Unspecified: Redshift", "Mandatory: Snowflake"],
    }, JOB_DESCRIPTION)
    assert out["matching_skills"] == ["SQL"]
    assert [g.split(":")[1].strip() for g in out["skill_gaps"]] == ["Git/CI/CD", "Azure Data Factory"]


def test_skill_gaps_keep_priority_and_say_not_evidenced():
    out = R._grounded_skills({"skill_gaps": ["Mandatory: Azure Databricks", "Nice-to-have: Databricks certification",
                                             f"Mandatory: Delta Lake: {R.NOT_EVIDENCED}"]}, JOB_DESCRIPTION)
    assert out["skill_gaps"] == [
        f"Mandatory: Azure Databricks: {R.NOT_EVIDENCED}",
        f"Nice-to-have: Databricks certification: {R.NOT_EVIDENCED}",
        f"Mandatory: Delta Lake: {R.NOT_EVIDENCED}",
    ]


def test_no_job_description_means_no_skill_claims():
    out = R._grounded_skills({"matching_skills": ["Python"], "skill_gaps": ["Mandatory: Hadoop"]}, "")
    assert out["matching_skills"] == [] and out["skill_gaps"] == []


def test_reason_about_matches_end_to_end_with_a_fake_llm():
    seen = {}

    def fake_llm(prompt):
        seen["prompt"] = prompt
        return {
            "fit_summary": "The candidate lacks Azure Databricks experience.",
            "matching_skills": ["SQL", "Snowflake"],
            "skill_gaps": ["Mandatory: Azure Databricks", "Nice-to-have: Azure Data Factory", "Mandatory: Hadoop"],
            "evidence": ["SQL listed in technical skills"],
            "risks": [],
            "recommendation": "possible_match",
        }

    out = R.reason_about_matches(CANDIDATE, [_result()], client=fake_llm)[0]["llm_reasoning"]
    assert "Azure Data Factory or equivalent orchestration" in seen["prompt"]
    assert out["matching_skills"] == ["SQL"]
    assert out["skill_gaps"] == ["Azure Databricks", "Azure Data Factory"]  # skill names only
    assert "lacks" not in out["fit_summary"] and "no evidence in the provided profile" in out["fit_summary"]
    assert out["recommendation"] == "possible_match"


def test_reasoning_never_changes_ranking_and_only_explains_the_top_jobs():
    ranked = [{"job_id": i, "rank": i, "final_score": 1 - i / 10, "job": JOB} for i in range(1, 6)]
    explained = []

    def fake_llm(prompt):
        explained.append(prompt)
        return {"fit_summary": "ok", "matching_skills": [], "skill_gaps": [], "recommendation": "weak_match"}

    out = pipeline._add_reasoning(CANDIDATE, ranked, llm_client=fake_llm, llm_model=None, reasoning_top_k=3)
    assert [r["job_id"] for r in out] == [1, 2, 3, 4, 5]          # order unchanged
    assert [r["final_score"] for r in out] == [r["final_score"] for r in ranked]
    assert len(explained) == 3                                      # only the top 3 go to the LLM
    assert all(r["llm_reasoning"] for r in out[:3]) and all(r["llm_reasoning"] is None for r in out[3:])


def test_unknown_recommendation_is_dropped():
    out = R._checked_reasoning({"fit_summary": "x", "skill_gaps": [], "recommendation": "maybe"})
    assert "recommendation" not in out


def test_risks_use_not_evidenced_wording():
    out = R._checked_reasoning({"skill_gaps": [], "risks": [
        "Missing CDC/incremental loading and schema-evolution experience.",
        "Preferred qualifications such as Azure Data Factory are not met.",
        "No demonstrated PySpark or Spark production experience.",
        "No evidence of data-quality testing frameworks or CI/CD pipelines.",
        "Absence of large-scale enterprise dataset handling.",
        "The candidate does not have Delta Lake experience.",
    ]})
    assert out["risks"] == [
        "No evidence in the provided profile of CDC/incremental loading and schema-evolution experience.",
        f"Preferred qualifications such as Azure Data Factory are {R.NOT_EVIDENCED}.",
        "No evidence in the provided profile of PySpark or Spark production experience.",
        "No evidence in the provided profile of data-quality testing frameworks or CI/CD pipelines.",
        "No evidence in the provided profile of large-scale enterprise dataset handling.",
        "The candidate has no evidence in the provided profile of Delta Lake experience.",
    ]


def test_evidence_and_risks_naming_unlisted_technologies_are_dropped():
    out = R._grounded_claims({
        "fit_summary": "Good SQL overlap. Hadoop exposure would help.",
        "evidence": ["SQL listed in technical skills", "Used Snowflake at work"],
        "risks": ["No Azure Databricks evidence", "No Kafka streaming evidence"],
    }, JOB_DESCRIPTION, CANDIDATE, has_description=True)
    assert out["fit_summary"] == "Good SQL overlap."
    assert out["evidence"] == ["SQL listed in technical skills"]
    assert out["risks"] == ["No Azure Databricks evidence"]


def test_job_without_stored_description_is_reported_honestly():
    job = {"title": "Python Backend Developer", "company": "Example", "description_raw": "",
           "skills_extracted": '["Python", "FastAPI", "AWS"]'}
    prompt = R._prompt(CANDIDATE, _result(job=job))
    assert f"Description: {R.NO_DESCRIPTION}" in prompt
    assert "Skills listed for this job: Python, FastAPI, AWS" in prompt

    def fake_llm(prompt):
        return {"fit_summary": "The job description does not list any specific skills, so no direct comparison can be made.",
                "matching_skills": ["Python"], "skill_gaps": ["Unspecified: FastAPI", "Mandatory: Kubernetes"],
                "evidence": [], "risks": [], "recommendation": "possible_match"}

    out = R.reason_about_matches(CANDIDATE, [_result(job=job)], client=fake_llm)[0]["llm_reasoning"]
    assert out["fit_summary"] == R.NO_DESCRIPTION
    assert out["matching_skills"] == ["Python"]
    assert out["skill_gaps"] == ["FastAPI"]


STACK_DESCRIPTION = """What We're Looking For
- Strong Python and Django.
- Strong React — real production interfaces; TypeScript preferred
- Our stack: Python (Django, FastAPI), Celery, Redis, PostgreSQL; React + TypeScript.
Nice To Have
- Celery or other background-job systems; Redis; PostgreSQL"""


def test_priority_labels_follow_the_description_and_duplicates_are_merged():
    out = R._consistent_skills({"matching_skills": [], "skill_gaps": [
        "Mandatory: Django", "Mandatory: TypeScript", "Mandatory: Redis", "Nice-to-have: Redis",
        "Mandatory: PostgreSQL", "Unspecified: Kafka",
    ]}, STACK_DESCRIPTION, CANDIDATE)
    assert out["skill_gaps"] == [
        "Mandatory: Django",
        f"Nice-to-have: TypeScript: {R.NOT_EVIDENCED}",
        f"Nice-to-have: Redis: {R.NOT_EVIDENCED}",
        f"Nice-to-have: PostgreSQL: {R.NOT_EVIDENCED}",
        f"Kafka: {R.NOT_EVIDENCED}",
    ]


def test_a_gap_the_profile_names_becomes_a_match():
    candidate = CANDIDATE + "\nCertifications: AWS Fundamentals of Machine Learning and Artificial Intelligence"
    out = R._consistent_skills({
        "matching_skills": [],
        "skill_gaps": [f"Unspecified: Artificial Intelligence: {R.NOT_EVIDENCED}"],
        "evidence": ["Artificial Intelligence is not mentioned in the profile.", "Machine Learning listed."],
        "risks": [],
    }, "", candidate)
    assert out["matching_skills"] == ["Artificial Intelligence"]
    assert out["skill_gaps"] == []
    assert out["evidence"] == ["Machine Learning listed."]


def test_paragraph_evidence_and_risks_become_lists():
    out = R._checked_reasoning({"skill_gaps": [], "evidence": "SQL is listed. Python is listed.", "risks": "Junior level."})
    assert out["evidence"] == ["SQL is listed.", "Python is listed."]
    assert out["risks"] == ["Junior level."]


def test_json_budget_failure_retries_with_lower_reasoning_effort():
    import httpx

    sent = []

    def handler(request):
        body = __import__("json").loads(request.content)
        sent.append(body.get("reasoning_effort"))
        if body.get("reasoning_effort") == "medium":
            return httpx.Response(400, json={"error": {"code": "json_validate_failed"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"fit_summary": "ok"}'}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        out = R._http_reason(client, "https://llm.example/v1/chat/completions", "key", "openai/gpt-oss-120b", "prompt")
    assert sent == ["medium", "low"] and out["fit_summary"] == "ok"


def test_mapping_evidence_becomes_a_list_and_proven_is_reworded():
    out = R._checked_reasoning({"skill_gaps": [], "evidence": {"SQL": "SQL is listed."},
                                "risks": ["No proven experience with large datasets.", "Candidate has no mention of Redis."]})
    assert out["evidence"] == ["SQL is listed."]
    assert out["risks"] == ["No evidence in the provided profile of experience with large datasets.",
                            "Candidate has no evidence in the provided profile of Redis."]


def test_skill_gaps_are_shown_as_skill_names_only():
    out = R._plain_skill_gaps({"skill_gaps": [f"Mandatory: Delta Lake: {R.NOT_EVIDENCED}",
                                              f"Nice-to-have: Azure Data Factory: {R.NOT_EVIDENCED}",
                                              f"Adaptability: {R.NOT_EVIDENCED}", "Nice-to-have: Delta Lake",
                                              f"Mandatory: Overall 7+ years experience: {R.NOT_EVIDENCED}"]})
    assert out["skill_gaps"] == ["Delta Lake", "Azure Data Factory", "Adaptability"]


def test_no_strong_match_without_a_job_description():
    out = R._grounded_claims({"fit_summary": "Great fit.", "recommendation": "strong_match"}, "React Developer", CANDIDATE,
                             has_description=False)
    assert out["recommendation"] == "possible_match"
    kept = R._grounded_claims({"fit_summary": "Great fit.", "recommendation": "strong_match"}, JOB_DESCRIPTION, CANDIDATE,
                              has_description=True)
    assert kept["recommendation"] == "strong_match"
