import json

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.api.v1 import skill_gap as skill_gap_api
from app.components.skill_gap.semantic_matching_service import match_skills
from app.core.database import Base
from app.main import app
from app.models.job_posting import JobPosting
from app.models.user import User


def test_semantic_skill_gap_api_uses_mocked_embeddings(monkeypatch):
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
    db.add(JobPosting(
        job_id="semantic-component-api-test",
        title="Frontend Developer",
        company="Example Co",
        job_link="https://jobs.example/frontend",
        skills_processed=json.dumps({"canonical_skills": ["JavaScript", "Kubernetes", "Python"]}),
    ))
    db.add(JobPosting(
        job_id="semantic-component-api-test-second",
        title="Frontend Developer",
        company="Example Co",
        job_link="https://jobs.example/frontend-second",
        skills_processed=json.dumps({"canonical_skills": ["JavaScript", "Kubernetes", "Python"]}),
    ))
    db.commit()
    db.close()

    vectors = {
        "K8s": [1.0, 0.0],
        "Kubernetes": [0.98, 0.2],
        "Python": [0.0, 1.0],
    }

    def mocked_match(candidate_skills, required_skills):
        return match_skills(
            candidate_skills,
            required_skills,
            embedding_fn=lambda text: vectors[text.removeprefix("Technical skill: ").removesuffix(".")],
        )

    monkeypatch.setattr(skill_gap_api, "match_skills", mocked_match)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=1,
        role="seeker",
        skills=json.dumps(["JS", "K8s"]),
    )
    try:
        response = TestClient(app).post(
            "/api/skill-gap/semantic-analysis",
            json={"skills": [], "target_role": "Frontend Developer"},
        )

        assert response.status_code == 200
        result = response.json()
        assert result["target_skills"] == ["JavaScript", "Kubernetes", "Python"]
        assert result["exact_matches"] == [
            {"candidate_skill": "JavaScript", "required_skill": "JavaScript"}
        ]
        assert result["potential_semantic_matches"][0]["candidate_skill"] == "K8s"
        assert result["potential_semantic_matches"][0]["required_skill"] == "Kubernetes"
        assert result["missing_skills"] == ["Python"]
        assert result["similarity_threshold"] == 0.92
    finally:
        app.dependency_overrides.clear()
        engine.dispose()