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


def test_reviewed_skills_are_saved_per_authenticated_user_and_used_by_analysis():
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
    db.add_all([
        User(
            id=1,
            email="candidate@example.test",
            name="Candidate",
            hashed_password="not-used",
            role="seeker",
            skills=json.dumps(["Python"]),
        ),
        User(
            id=2,
            email="other@example.test",
            name="Other Candidate",
            hashed_password="not-used",
            role="seeker",
            skills=json.dumps(["Go"]),
        ),
        CandidateProfile(
            owner_user_id=1,
            source_url="https://github.com/candidate",
            source="GitHub",
            skills_json=json.dumps(["HTML"]),
        ),
        JobPosting(
            job_id="reviewed-skill-analysis-test",
            title="Reviewed Skills Test Role",
            company="Example Co",
            job_link="https://jobs.example/reviewed-skills",
            skills_processed=json.dumps({"canonical_skills": ["Python", "HTML", "JavaScript"]}),
        ),
        JobPosting(
            job_id="reviewed-skill-analysis-test-second",
            title="Reviewed Skills Test Role",
            company="Example Co",
            job_link="https://jobs.example/reviewed-skills-second",
            skills_processed=json.dumps({"canonical_skills": ["Python", "HTML", "JavaScript"]}),
        ),
    ])
    db.commit()
    db.close()

    def override_current_user(db=Depends(get_db)):
        return db.query(User).filter(User.id == 1).one()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_current_user
    client = TestClient(app)
    try:
        response = client.put(
            "/api/skill-gap/candidate-skills",
            json={"skills": ["Python", "CSS", "JS", "Python", ""]},
        )
        assert response.status_code == 200
        assert response.json()["skills"] == ["Python", "CSS", "JavaScript"]

        restored = client.get("/api/auth/me")
        assert restored.status_code == 200
        assert restored.json()["skills"] == ["Python", "CSS", "JavaScript"]

        analysis = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Reviewed Skills Test Role"},
        )
        assert analysis.status_code == 200
        assert analysis.json()["matching_skills"] == ["Python", "HTML", "JavaScript"]
        assert analysis.json()["missing_skills"] == []

        empty_review = client.put(
            "/api/skill-gap/candidate-skills",
            json={"skills": []},
        )
        assert empty_review.status_code == 200
        assert empty_review.json()["skills"] == []
        empty_analysis = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Reviewed Skills Test Role"},
        )
        assert empty_analysis.status_code == 200
        assert empty_analysis.json()["matching_skills"] == ["HTML"]
        assert empty_analysis.json()["missing_skills"] == ["Python", "JavaScript"]

        db = test_session()
        assert db.query(User).filter(User.id == 1).one().has_reviewed_skills() is True
        assert db.query(User).filter(User.id == 2).one().get_skills_list() == ["Go"]
        assert json.loads(
            db.query(CandidateProfile).filter_by(owner_user_id=1).one().skills_json
        ) == ["HTML"]
        db.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_reviewed_skills_endpoint_requires_authentication():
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
    try:
        response = TestClient(app).put(
            "/api/skill-gap/candidate-skills",
            json={"skills": ["Python"]},
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_existing_profile_editor_preserves_reviewed_skill_authority():
    user = User(skills=json.dumps(["Python"]))

    assert user.has_reviewed_skills() is False
    user.set_reviewed_skills(["Python", "CSS"])
    assert user.get_skills_list() == ["Python", "CSS"]
    assert user.has_reviewed_skills() is True

    user.set_skills_list(["JavaScript"])
    assert user.get_skills_list() == ["JavaScript"]
    assert user.has_reviewed_skills() is True
