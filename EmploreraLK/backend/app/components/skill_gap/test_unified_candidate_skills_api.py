import json

from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.components.skill_gap.models import CandidateProfile
from app.core.database import Base
from app.main import app
from app.models.job_posting import JobPosting
from app.models.user import User


def _client_with_candidate(
    *,
    saved_skills=None,
    profile_skills=None,
    other_profile_skills=None,
):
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

    db = test_session()
    user = User(
        id=1,
        email="candidate@example.test",
        name="Candidate",
        role="seeker",
        skills=json.dumps({
            "skills": saved_skills or [],
            "reviewed": True,
            "manual_skills": saved_skills or [],
            "legacy_skills": [],
        }),
    )
    db.add(user)
    db.add(JobPosting(
        job_id="unified-candidate-skill-test",
        title="Senior Data Analyst",
        company="Example Co",
        job_link="https://jobs.example/senior-data-analyst",
        skills_processed=json.dumps({"canonical_skills": ["SQL"]}),
    ))
    db.add(JobPosting(
        job_id="unified-candidate-skill-test-second",
        title="Senior Data Analyst",
        company="Example Co",
        job_link="https://jobs.example/senior-data-analyst-second",
        skills_processed=json.dumps({"canonical_skills": ["SQL"]}),
    ))
    if profile_skills is not None:
        db.add(CandidateProfile(
            owner_user_id=1,
            source_url="https://github.com/candidate",
            source="GitHub",
            skills_json=json.dumps(profile_skills),
        ))
    if other_profile_skills is not None:
        db.add(User(
            id=2,
            email="other@example.test",
            name="Other Candidate",
            role="seeker",
            skills=json.dumps([]),
        ))
        db.add(CandidateProfile(
            owner_user_id=2,
            source_url="https://github.com/other-candidate",
            source="GitHub",
            skills_json=json.dumps(other_profile_skills),
        ))
    db.commit()
    profile = db.query(CandidateProfile).filter_by(owner_user_id=1).first()
    profile_id = profile.id if profile else None
    db.close()

    def override_current_user(db=Depends(get_db)):
        return db.query(User).filter(User.id == 1).one()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_current_user
    return TestClient(app), test_session, engine, profile_id


def _analyze(client, endpoint="/api/skill-gap"):
    return client.post(
        endpoint,
        json={"skills": [], "target_role": "Senior Data Analyst"},
    )


def test_profile_only_skill_is_used_by_regular_and_semantic_analysis():
    client, _, engine, _ = _client_with_candidate(
        profile_skills=["sQl"],
    )
    try:
        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == ["SQL"]
        assert regular.json()["missing_skills"] == []
        assert regular.json()["match_percentage"] == 100
        assert semantic.json()["exact_matches"] == [
            {"candidate_skill": "SQL", "required_skill": "SQL"}
        ]
        assert semantic.json()["missing_skills"] == []
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_saved_skill_is_used_without_a_collected_profile():
    client, _, engine, _ = _client_with_candidate(saved_skills=[" sql "])
    try:
        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == ["SQL"]
        assert regular.json()["missing_skills"] == []
        assert semantic.json()["exact_matches"] == [
            {"candidate_skill": "SQL", "required_skill": "SQL"}
        ]
        assert semantic.json()["missing_skills"] == []
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_another_candidates_collected_skills_are_not_used():
    client, _, engine, _ = _client_with_candidate(
        other_profile_skills=["SQL"],
    )
    try:
        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == []
        assert regular.json()["missing_skills"] == ["SQL"]
        assert semantic.json()["exact_matches"] == []
        assert semantic.json()["missing_skills"] == ["SQL"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_skill_shared_by_saved_and_profile_sources_is_deduplicated():
    client, _, engine, _ = _client_with_candidate(
        saved_skills=["SQL", "sql"],
        profile_skills=["sQl", " SQL "],
    )
    try:
        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == ["SQL"]
        assert semantic.json()["exact_matches"] == [
            {"candidate_skill": "SQL", "required_skill": "SQL"}
        ]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_deleting_only_profile_source_removes_skill_from_analysis():
    client, _, engine, profile_id = _client_with_candidate(
        profile_skills=["SQL"],
    )
    try:
        deleted = client.delete(f"/api/skill-gap/candidates/{profile_id}")
        assert deleted.status_code == 200

        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == []
        assert regular.json()["missing_skills"] == ["SQL"]
        assert regular.json()["match_percentage"] == 0
        assert semantic.json()["exact_matches"] == []
        assert semantic.json()["missing_skills"] == ["SQL"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_deleting_profile_preserves_same_skill_from_saved_source():
    client, test_session, engine, profile_id = _client_with_candidate(
        saved_skills=["SQL"],
        profile_skills=["SQL"],
    )
    try:
        deleted = client.delete(f"/api/skill-gap/candidates/{profile_id}")
        assert deleted.status_code == 200
        assert deleted.json()["skills"] == ["SQL"]

        regular = _analyze(client)
        semantic = _analyze(client, "/api/skill-gap/semantic-analysis")

        assert regular.status_code == semantic.status_code == 200
        assert regular.json()["matching_skills"] == ["SQL"]
        assert regular.json()["missing_skills"] == []
        assert semantic.json()["exact_matches"] == [
            {"candidate_skill": "SQL", "required_skill": "SQL"}
        ]
        db = test_session()
        assert db.query(CandidateProfile).filter_by(owner_user_id=1).count() == 0
        db.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
