import json

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.models.job_posting import JobPosting
from app.models.user import User


def _job(job_id, title, *, extracted=None, processed=None, description=None):
    return JobPosting(
        job_id=job_id,
        title=title,
        company="Example Co",
        job_link=f"https://jobs.example/{job_id}",
        skills_extracted=json.dumps(extracted) if extracted is not None else None,
        skills_processed=json.dumps(processed) if processed is not None else None,
        description_raw=description,
    )


def _client_with_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    test_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db():
        db = test_session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=1,
        role="seeker",
        skills=json.dumps(["JavaScript", "Git"]),
    )
    return TestClient(app), test_session, engine


def test_role_requirements_use_relevant_titles_and_real_posting_frequencies():
    client, test_session, engine = _client_with_db()
    db = test_session()
    db.add_all([
        _job(
            "frontend-senior",
            "Senior Frontend Engineer",
            processed={"canonical_skills": ["JavaScript", "React"]},
        ),
        _job(
            "frontend-hyphenated",
            "Front-end Developer",
            extracted=["js", "react", "HTML"],
        ),
        _job(
            "backend-unrelated",
            "Backend Developer",
            processed={"canonical_skills": ["Python", "Docker"]},
        ),
        _job(
            "data-unrelated",
            "Data Engineer",
            processed={"canonical_skills": ["SQL"]},
        ),
    ])
    db.commit()
    db.close()

    try:
        response = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Frontend Developer"},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["relevant_postings_count"] == 2
        assert result["relevant_job_ids"] == ["frontend-senior", "frontend-hyphenated"]
        assert result["target_skills"] == ["JavaScript", "React"]
        assert result["skill_frequencies"] == [
            {
                "skill": "JavaScript",
                "posting_count": 2,
                "posting_percentage": 100,
                "requirement_level": "common",
                "job_ids": ["frontend-senior", "frontend-hyphenated"],
                "evidence_sources": ["skills_extracted", "skills_processed"],
            },
            {
                "skill": "React",
                "posting_count": 2,
                "posting_percentage": 100,
                "requirement_level": "common",
                "job_ids": ["frontend-senior", "frontend-hyphenated"],
                "evidence_sources": ["skills_extracted", "skills_processed"],
            },
            {
                "skill": "HTML",
                "posting_count": 1,
                "posting_percentage": 50,
                "requirement_level": "occasional",
                "job_ids": ["frontend-hyphenated"],
                "evidence_sources": ["skills_extracted"],
            },
        ]
        assert result["matching_skills"] == ["JavaScript"]
        assert result["missing_skills"] == ["React"]
        assert result["requirements_refreshed_at"]
        assert result["requirements_message"] is None
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_role_requirements_refresh_reflects_added_updated_and_removed_postings():
    client, test_session, engine = _client_with_db()
    db = test_session()
    original = _job(
        "frontend-original",
        "Frontend Developer",
        processed={"canonical_skills": ["React"]},
    )
    removed = _job(
        "frontend-removed",
        "Associate Frontend Engineer",
        extracted=["JavaScript", "React"],
    )
    db.add_all([original, removed])
    db.commit()
    removed_id = removed.id
    original_id = original.id
    db.close()

    try:
        first = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Frontend Developer"},
        )
        assert first.status_code == 200
        assert first.json()["target_skills"] == ["React"]
        assert first.json()["relevant_postings_count"] == 2

        db = test_session()
        db.query(JobPosting).filter_by(id=original_id).one().set_processed_skills(
            {"canonical_skills": ["TypeScript", "JavaScript"]}
        )
        db.query(JobPosting).filter_by(id=removed_id).delete()
        db.add(_job(
            "frontend-new",
            "Front-end Software Developer",
            processed={"canonical_skills": ["TypeScript", "Next.js"]},
        ))
        db.commit()
        db.close()

        refreshed = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Frontend Developer"},
        )
        assert refreshed.status_code == 200
        result = refreshed.json()
        assert result["relevant_postings_count"] == 2
        assert result["target_skills"] == ["TypeScript"]
        assert {item["skill"] for item in result["skill_frequencies"]} == {
            "TypeScript",
            "JavaScript",
            "Next.js",
        }
        frequencies = {item["skill"]: item for item in result["skill_frequencies"]}
        assert frequencies["TypeScript"]["posting_count"] == 2
        assert frequencies["TypeScript"]["requirement_level"] == "common"
        assert frequencies["JavaScript"]["posting_count"] == 1
        assert frequencies["JavaScript"]["requirement_level"] == "occasional"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_role_requirements_extract_from_descriptions_and_return_empty_state_safely():
    client, test_session, engine = _client_with_db()
    db = test_session()
    db.add_all([
        _job(
            "frontend-description",
            "Frontend Developer",
            description="Build web interfaces using React and TypeScript.",
        ),
        _job(
            "irrelevant-empty",
            "Warehouse Supervisor",
            description="Coordinate inventory and warehouse staff.",
        ),
    ])
    db.commit()
    db.close()

    try:
        response = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Frontend Developer"},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["relevant_postings_count"] == 1
        assert result["target_skills"] == []
        assert {item["skill"] for item in result["skill_frequencies"]} == {"React", "TypeScript"}
        assert all(
            item["requirement_level"] == "occasional"
            for item in result["skill_frequencies"]
        )
        assert result["requirements_message"]

        db = test_session()
        db.query(JobPosting).delete()
        db.add(_job(
            "frontend-no-skills",
            "Frontend Developer",
            description="Coordinate an office team without technical requirements.",
        ))
        db.commit()
        db.close()

        empty = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Frontend Developer"},
        )
        assert empty.status_code == 200
        empty_result = empty.json()
        assert empty_result["relevant_postings_count"] == 1
        assert empty_result["target_skills"] == []
        assert empty_result["skill_frequencies"] == []
        assert empty_result["requirements_message"]

        unrelated = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Data Scientist"},
        )
        assert unrelated.status_code == 200
        assert unrelated.json()["relevant_postings_count"] == 0
        assert unrelated.json()["target_skills"] == []
        assert unrelated.json()["requirements_message"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_frontend_role_filter_uses_title_and_skill_evidence_not_search_keyword():
    client, test_session, engine = _client_with_db()
    db = test_session()
    devops_posting = _job(
        "devops-frontend-noise",
        "DevOps Engineer",
        processed={"canonical_skills": ["React", "JavaScript", "CSS"]},
    )
    devops_posting.search_keyword = "Frontend Developer"
    db.add_all([
        _job(
            "react-developer",
            "React Developer",
            extracted=["React", "react", "JS", "JavaScript", "Next.js"],
        ),
        _job(
            "full-stack-frontend",
            "Full Stack Developer",
            processed={"canonical_skills": ["JavaScript", "React", "CSS", "HTML/CSS", "Kafka"]},
        ),
        _job(
            "full-stack-low-evidence",
            "Full-Stack Engineer",
            processed={"canonical_skills": ["React"]},
        ),
        _job(
            "software-engineer-frontend-evidence",
            "Software Engineer",
            description="Frontend work with TypeScript, HTML and CSS.",
        ),
        devops_posting,
        _job(
            "database-admin-frontend-noise",
            "Database Administrator",
            processed={"canonical_skills": ["React", "JavaScript", "CSS"]},
        ),
        _job(
            "ai-full-stack-noise",
            "Software Engineer - AI Full Stack",
            processed={"canonical_skills": ["React", "JavaScript", "TypeScript", "PyTorch"]},
        ),
        _job(
            "ai-software-engineer-noise",
            "Intern - Software Engineer AI",
            processed={"canonical_skills": ["React", "JavaScript", "CSS", "Machine Learning"]},
        ),
        _job(
            "data-science-software-noise",
            "Senior Software Engineer, Data Science",
            processed={"canonical_skills": ["React", "JavaScript", "CSS", "Apache Spark"]},
        ),
        _job(
            "react-native-mobile-noise",
            "Lead Software Engineer - React Native",
            processed={"canonical_skills": ["React", "JavaScript", "CSS", "TypeScript"]},
        ),
        _job(
            "backend-developer",
            "Backend Developer",
            processed={"canonical_skills": ["Python", "FastAPI"]},
        ),
    ])
    # A matching search keyword alone is not evidence of role relevance.
    db.commit()
    db.close()

    try:
        response = client.post(
            "/api/skill-gap",
            json={"skills": ["JavaScript"], "target_role": "Frontend Developer"},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["relevant_postings_count"] == 3
        frequencies = {
            item["skill"]: item for item in result["skill_frequencies"]
        }
        assert frequencies["JavaScript"]["posting_count"] == 2
        assert frequencies["JavaScript"]["posting_percentage"] == 67
        assert frequencies["CSS"]["posting_count"] == 2
        assert frequencies["HTML"]["posting_count"] == 2
        assert frequencies["Next.js"]["posting_count"] == 1
        assert frequencies["Next.js"]["requirement_level"] == "occasional"
        assert frequencies["Kafka"]["job_ids"] == ["full-stack-frontend"]
        assert frequencies["Kafka"]["requirement_level"] == "occasional"
        assert frequencies["TypeScript"]["evidence_sources"] == [
            "title_description_nlp_inference"
        ]
        assert result["relevant_job_ids"] == [
            "react-developer",
            "full-stack-frontend",
            "software-engineer-frontend-evidence",
        ]
        posting_evidence = {
            item["job_id"]: item for item in result["contributing_postings"]
        }
        assert posting_evidence["react-developer"]["relevance_reason"] == "framework_specific_title"
        assert posting_evidence["full-stack-frontend"]["relevance_reason"] == "full_stack_frontend_skill_evidence"
        assert posting_evidence["software-engineer-frontend-evidence"]["relevance_reason"] == (
            "software_engineer_frontend_description_and_skills"
        )
        assert "Kafka" in posting_evidence["full-stack-frontend"]["contributed_skills"]
        assert "Python" not in frequencies
        assert "FastAPI" not in frequencies
        assert "PyTorch" not in frequencies
        assert "Machine Learning" not in frequencies
        assert "Apache Spark" not in frequencies
        assert "react-native-mobile-noise" not in result["relevant_job_ids"]
        assert result["matching_skills"] == ["JavaScript"]
        assert set(result["missing_skills"]) == set(result["target_skills"]) - {
            "JavaScript"
        }
        assert result["explicit_missing_skills"] == result["missing_skills"]
        assert result["potential_hidden_prerequisite_gaps"] == []
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_role_switch_uses_new_role_requirements_and_candidate_skill_comparison():
    client, test_session, engine = _client_with_db()
    db = test_session()
    db.add_all([
        _job(
            "frontend-role-switch",
            "Frontend Developer",
            processed={"canonical_skills": ["JavaScript", "React"]},
        ),
        _job(
            "frontend-role-switch-second",
            "Front-end Developer",
            processed={"canonical_skills": ["JavaScript", "React"]},
        ),
        _job(
            "ai-role-switch",
            "AI Engineer",
            processed={"canonical_skills": ["Python", "Machine Learning"]},
        ),
        _job(
            "ai-role-switch-second",
            "Artificial Intelligence Engineer",
            processed={"canonical_skills": ["Python", "Machine Learning"]},
        ),
    ])
    db.commit()
    db.close()

    try:
        frontend = client.post(
            "/api/skill-gap",
            json={
                "skills": ["JavaScript"],
                "target_role": "Frontend Developer",
            },
        )
        ai = client.post(
            "/api/skill-gap",
            json={
                "skills": ["JavaScript"],
                "target_role": "AI Engineer",
            },
        )
        assert frontend.status_code == ai.status_code == 200
        frontend_result = frontend.json()
        ai_result = ai.json()
        assert frontend_result["target_role"] == "Frontend Developer"
        assert frontend_result["target_skills"] == ["JavaScript", "React"]
        assert frontend_result["matching_skills"] == ["JavaScript"]
        assert frontend_result["missing_skills"] == ["React"]
        assert ai_result["target_role"] == "AI Engineer"
        assert ai_result["target_skills"] == ["Python", "Machine Learning"]
        assert ai_result["matching_skills"] == []
        assert ai_result["missing_skills"] == ["Python", "Machine Learning"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
