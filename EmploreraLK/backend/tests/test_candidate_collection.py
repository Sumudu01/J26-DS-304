import json

import pytest
from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db
from app.api.v1 import skill_gap as skill_gap_api
from app.components.skill_gap import candidate_collection_service as service
from app.components.skill_gap.models import CandidateCollectionRun, CandidateProfile
from app.components.skill_gap.models import ensure_candidate_ownership_columns
from app.components.skill_gap.semantic_matching_service import match_skills
from app.core.database import Base
from app.main import app
from app.models.job_posting import JobPosting
from app.models.user import User


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise service.requests.HTTPError(f"HTTP {self.status_code}")


def test_public_url_normalizes_github_and_rejects_unsupported_or_private(monkeypatch):
    assert service._public_url("https://github.com/octocat?tab=repositories") == (
        "https://github.com/octocat",
        "github",
    )
    with pytest.raises(service.CandidateCollectionError, match="LinkedIn"):
        service._public_url("https://www.linkedin.com/in/example")

    monkeypatch.setattr(
        service.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("127.0.0.1", 443))],
    )
    with pytest.raises(service.CandidateCollectionError, match="Private"):
        service._public_url("https://portfolio.example/profile")


def test_portfolio_extraction_checks_robots_and_redacts_contact_details(monkeypatch):
    monkeypatch.setattr(
        service.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    responses = iter([
        FakeResponse("User-agent: *\nAllow: /"),
        FakeResponse(
            '<html><head><title>Profile</title>'
            '<meta name="description" content="Python developer email me dev@example.com">'
            '</head><body><h1>Casey Candidate</h1><p>Python, FastAPI, PostgreSQL</p></body></html>'
        ),
    ])
    monkeypatch.setattr(service.requests, "get", lambda *args, **kwargs: next(responses))

    candidate = service.collect_profile("https://portfolio.example/profile")

    assert candidate["full_name"] == "Casey Candidate"
    assert candidate["source"] == "Portfolio"
    assert "dev@example.com" not in candidate["bio"]
    assert "[redacted]" in candidate["bio"]
    assert {"Python", "FastAPI", "PostgreSQL"}.issubset(candidate["skills"])


def test_collection_run_persists_candidate_data_and_status(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    test_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    request_db = test_session()
    run = service.create_collection_run(request_db, ["https://github.com/octocat"], owner_user_id=101)
    request_db.close()
    monkeypatch.setattr(service, "SessionLocal", test_session)
    monkeypatch.setattr(
        service,
        "collect_profile",
        lambda url: {
            "source_url": "https://github.com/octocat",
            "source": "GitHub",
            "full_name": "Octocat",
            "headline": "Python developer",
            "location": None,
            "bio": "Python developer",
            "skills": ["Python"],
            "projects": [{"name": "hello-world"}],
            "raw_data": {"public_repositories": 1},
        },
    )

    service.collect_run(run.run_id, ["https://github.com/octocat"])

    db = test_session()
    persisted_run = db.query(CandidateCollectionRun).filter_by(run_id=run.run_id).one()
    candidate = db.query(CandidateProfile).filter_by(source_url="https://github.com/octocat").one()
    assert persisted_run.status == "completed"
    assert persisted_run.collected_count == 1
    assert persisted_run.failed_count == 0
    assert json.loads(candidate.skills_json) == ["Python"]
    assert json.loads(candidate.raw_json) == {"public_repositories": 1}
    db.close()
    engine.dispose()


def test_same_public_url_can_be_collected_by_multiple_users_and_not_duplicated_per_user(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    test_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    db = test_session()
    first_user_run = service.create_collection_run(
        db,
        ["https://github.com/octocat", "https://github.com/octocat"],
        owner_user_id=101,
    )
    second_user_run = service.create_collection_run(
        db,
        ["https://github.com/octocat"],
        owner_user_id=202,
    )
    repeated_run = service.create_collection_run(
        db,
        ["https://github.com/octocat"],
        owner_user_id=101,
    )
    first_user_run_id = first_user_run.run_id
    second_user_run_id = second_user_run.run_id
    repeated_run_id = repeated_run.run_id
    db.close()

    monkeypatch.setattr(service, "SessionLocal", test_session)
    monkeypatch.setattr(
        service,
        "collect_profile",
        lambda url: {
            "source_url": "https://github.com/octocat",
            "source": "GitHub",
            "full_name": "Octocat",
            "headline": "Python developer",
            "location": None,
            "bio": "Python developer",
            "skills": ["Python"],
            "projects": [],
            "raw_data": {},
        },
    )

    service.collect_run(
        first_user_run_id,
        ["https://github.com/octocat", "https://github.com/octocat"],
    )
    service.collect_run(second_user_run_id, ["https://github.com/octocat"])
    service.collect_run(repeated_run_id, ["https://github.com/octocat"])

    db = test_session()
    profiles = db.query(CandidateProfile).filter_by(
        source_url="https://github.com/octocat"
    ).all()
    assert {profile.owner_user_id for profile in profiles} == {101, 202}
    assert len(profiles) == 2
    assert json.loads(
        db.query(CandidateCollectionRun)
        .filter_by(run_id=first_user_run_id)
        .one()
        .results_json
    )[1]["status"] == "duplicate_in_run"
    assert json.loads(
        db.query(CandidateCollectionRun)
        .filter_by(run_id=repeated_run_id)
        .one()
        .results_json
    )[0]["status"] == "already_stored"
    db.close()
    engine.dispose()


def test_collection_endpoint_is_seeker_scoped_and_queues_work(monkeypatch):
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

    current_user = {"id": 1, "role": "seeker"}
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id=current_user["id"], role=current_user["role"])
    monkeypatch.setattr(skill_gap_api, "collect_run", lambda *args: None)
    client = TestClient(app)
    try:
        payload = {"profile_urls": ["https://github.com/octocat"]}
        accepted = client.post("/api/skill-gap/candidates/collect", json=payload)
        assert accepted.status_code == 202
        assert accepted.json()["status"] == "queued"
        assert accepted.json()["requested_count"] == 1
        run_id = accepted.json()["run_id"]

        current_user["id"] = 2
        assert client.get(f"/api/skill-gap/candidate-collections/{run_id}").status_code == 404
        assert client.get("/api/skill-gap/candidates").json()["total"] == 0

        current_user["role"] = "recruiter"
        denied = client.post("/api/skill-gap/candidates/collect", json=payload)
        assert denied.status_code == 403
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_skill_gap_analysis_compares_profile_with_matching_job_skills():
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
        job_id="data-scientist-test",
        title="Data Scientist",
        company="Example Co",
        job_link="https://jobs.example/data-scientist",
        search_keyword="Data Scientist",
        skills_extracted=json.dumps(["Python", "SQL", "TensorFlow"]),
    ))
    db.commit()
    db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id=1, role="seeker", skills='["Python"]')
    try:
        response = TestClient(app).post("/api/skill-gap", json={"skills": [], "target_role": "Data Scientist"})
        assert response.status_code == 200
        result = response.json()
        assert result["match_percentage"] == 33
        assert result["matching_skills"] == ["Python"]
        assert result["missing_skills"] == ["SQL", "TensorFlow"]
        assert result["skill_roadmap"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_skill_gap_uses_all_canonical_processed_job_skills():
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

    canonical_skills = [
        "Python", "SQL", "TensorFlow", "Java", "JavaScript", "TypeScript", "React",
        "Angular", "Vue", "Node.js", "Docker", "Kubernetes", "AWS", "Azure",
        "PostgreSQL", "MongoDB",
    ]
    db = test_session()
    db.add(JobPosting(
        job_id="processed-skills-test",
        title="Data Scientist",
        company="Example Co",
        job_link="https://jobs.example/processed-skills",
        search_keyword="Data Scientist",
        skills_extracted=json.dumps(["StaleExtractedSkill"]),
        skills_processed=json.dumps({"canonical_skills": canonical_skills}),
    ))
    db.add(JobPosting(
        job_id="different-data-role-test",
        title="Data Engineer",
        company="Example Co",
        job_link="https://jobs.example/data-engineer",
        search_keyword="Data Engineer",
        skills_processed=json.dumps({"canonical_skills": ["Terraform"]}),
    ))
    db.commit()
    db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id=1, role="seeker", skills="[]")
    try:
        response = TestClient(app).post(
            "/api/skill-gap",
            json={"skills": ["JS", "ReactJS", "NodeJS"], "target_role": "Data Scientist"},
        )
        assert response.status_code == 200
        result = response.json()
        assert result["target_skills"] == canonical_skills
        assert result["matching_skills"] == ["JavaScript", "React", "Node.js"]
        assert len(result["missing_skills"]) == 13
        assert "StaleExtractedSkill" not in result["target_skills"]
        assert "Terraform" not in result["target_skills"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_semantic_skill_gap_endpoint_returns_exact_potential_and_missing(monkeypatch):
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
        job_id="semantic-api-test",
        title="Frontend Developer",
        company="Example Co",
        job_link="https://jobs.example/frontend",
        skills_processed=json.dumps({"canonical_skills": ["JavaScript", "Kubernetes", "Python"]}),
    ))
    db.commit()
    db.close()

    def mocked_match(candidate_skills, required_skills):
        vectors = {"K8s": [1.0, 0.0], "Kubernetes": [0.98, 0.2], "Python": [0.0, 1.0]}
        return match_skills(
            candidate_skills,
            required_skills,
            embedding_fn=lambda text: vectors[text.removeprefix("Technical skill: ").removesuffix(".")],
        )

    monkeypatch.setattr(skill_gap_api, "match_skills", mocked_match)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id=1, role="seeker", skills='["JS", "K8s"]')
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
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_startup_upgrade_adds_ownership_columns_to_legacy_tables():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE candidate_profiles (id INTEGER PRIMARY KEY, source_url TEXT)"))
        connection.execute(text(
            "CREATE UNIQUE INDEX ix_candidate_profiles_source_url "
            "ON candidate_profiles (source_url)"
        ))
        connection.execute(text("CREATE TABLE candidate_collection_runs (id INTEGER PRIMARY KEY, run_id TEXT)"))

    ensure_candidate_ownership_columns(engine)
    ensure_candidate_ownership_columns(engine)

    inspector = inspect(engine)
    for table_name in ("candidate_profiles", "candidate_collection_runs"):
        assert "owner_user_id" in {column["name"] for column in inspector.get_columns(table_name)}
    profile_indexes = inspector.get_indexes("candidate_profiles")
    assert not any(
        index["unique"] and index["column_names"] == ["source_url"]
        for index in profile_indexes
    )
    assert any(
        index["unique"]
        and index["column_names"] == ["owner_user_id", "source_url"]
        for index in profile_indexes
    )
    engine.dispose()


def test_deleting_shared_url_profile_preserves_other_users_profile_and_skills():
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
    first_profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/shared-public-profile",
        source="GitHub",
        skills_json=json.dumps(["Python"]),
    )
    second_profile = CandidateProfile(
        owner_user_id=2,
        source_url="https://github.com/shared-public-profile",
        source="GitHub",
        skills_json=json.dumps(["React"]),
    )
    first_user = User(
        id=1,
        email="first-owner@example.test",
        name="First Owner",
        hashed_password="not-used",
        role="seeker",
    )
    first_user.set_reviewed_skills(
        ["Python", "Docker"],
        manual_skills=["Docker"],
        legacy_skills=[],
    )
    second_user = User(
        id=2,
        email="second-owner@example.test",
        name="Second Owner",
        hashed_password="not-used",
        role="seeker",
    )
    second_user.set_reviewed_skills(
        ["React", "SQL"],
        manual_skills=["SQL"],
        legacy_skills=[],
    )
    db.add_all([first_profile, second_profile, first_user, second_user])
    db.commit()
    first_profile_id = first_profile.id
    second_profile_id = second_profile.id
    db.close()

    current_user_id = {"value": 1}

    def override_current_user(db=Depends(get_db)):
        return db.query(User).filter_by(id=current_user_id["value"]).one()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_current_user
    client = TestClient(app)
    try:
        deleted = client.delete(f"/api/skill-gap/candidates/{first_profile_id}")
        assert deleted.status_code == 200
        assert deleted.json()["skills"] == ["Docker"]

        first_list = client.get("/api/skill-gap/candidates")
        assert first_list.status_code == 200
        assert first_list.json()["total"] == 0
        assert client.get("/api/skill-gap/candidate-skills").json()["skills"] == ["Docker"]

        current_user_id["value"] = 2
        second_list = client.get("/api/skill-gap/candidates")
        assert second_list.status_code == 200
        assert second_list.json()["total"] == 1
        assert second_list.json()["items"][0]["id"] == second_profile_id
        assert second_list.json()["items"][0]["source_url"] == (
            "https://github.com/shared-public-profile"
        )
        assert client.get("/api/skill-gap/candidate-skills").json()["skills"] == [
            "React",
            "SQL",
        ]
        db = test_session()
        assert db.query(CandidateProfile).filter_by(id=first_profile_id).one_or_none() is None
        assert db.query(CandidateProfile).filter_by(id=second_profile_id).one()
        assert db.query(User).filter_by(id=2).one().get_skills_list() == ["React", "SQL"]
        db.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_candidate_deletes_only_owned_profile_and_deleted_skills_leave_analysis():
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
    deleted_profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/unwanted-profile",
        source="GitHub",
        skills_json=json.dumps(["Python"]),
    )
    retained_profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://portfolio.example/owned-profile",
        source="Portfolio",
        skills_json=json.dumps(["Django"]),
    )
    other_profile = CandidateProfile(
        owner_user_id=2,
        source_url="https://github.com/other-candidate",
        source="GitHub",
        skills_json=json.dumps(["SQL"]),
    )
    db.add_all([
        User(
            id=1,
            email="profile-owner@example.test",
            name="Profile Owner",
            hashed_password="not-used",
            role="seeker",
            skills=json.dumps([]),
        ),
        User(
            id=2,
            email="other-owner@example.test",
            name="Other Owner",
            hashed_password="not-used",
            role="seeker",
            skills=json.dumps([]),
        ),
        deleted_profile,
        retained_profile,
        other_profile,
        JobPosting(
            job_id="delete-profile-analysis-test",
            title="Delete Profile Test Role",
            company="Example Co",
            job_link="https://jobs.example/delete-profile",
            skills_processed=json.dumps({"canonical_skills": ["Python", "Django", "SQL"]}),
        ),
    ])
    db.commit()
    deleted_profile_id = deleted_profile.id
    retained_profile_id = retained_profile.id
    other_profile_id = other_profile.id
    db.close()

    current_user_id = {"value": 1}
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=current_user_id["value"],
        role="seeker",
        skills=json.dumps([]),
    )
    client = TestClient(app)
    try:
        deleted = client.delete(f"/api/skill-gap/candidates/{deleted_profile_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True

        listed = client.get("/api/skill-gap/candidates")
        assert listed.status_code == 200
        assert listed.json()["total"] == 1
        assert [item["id"] for item in listed.json()["items"]] == [retained_profile_id]

        analysis = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Delete Profile Test Role"},
        )
        assert analysis.status_code == 200
        assert analysis.json()["matching_skills"] == ["Django"]
        assert analysis.json()["missing_skills"] == ["Python", "SQL"]

        current_user_id["value"] = 2
        forbidden_by_ownership = client.delete(
            f"/api/skill-gap/candidates/{retained_profile_id}"
        )
        assert forbidden_by_ownership.status_code == 404

        db = test_session()
        assert db.query(CandidateProfile).filter_by(id=retained_profile_id).one()
        assert db.query(CandidateProfile).filter_by(id=other_profile_id).one()
        db.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_delete_profile_rejects_unauthenticated_and_nonexistent_profile():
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
    client = TestClient(app)
    try:
        unauthenticated = client.delete("/api/skill-gap/candidates/123")
        assert unauthenticated.status_code == 401

        app.dependency_overrides[get_current_user] = lambda: User(id=1, role="seeker")
        nonexistent = client.delete("/api/skill-gap/candidates/123")
        assert nonexistent.status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_deleting_source_profile_preserves_reviewed_skills():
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
    profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/reviewed-candidate",
        source="GitHub",
        skills_json=json.dumps(["Python"]),
    )
    user = User(
        id=1,
        email="reviewed-candidate@example.test",
        name="Reviewed Candidate",
        hashed_password="not-used",
        role="seeker",
    )
    user.set_reviewed_skills(
        ["JavaScript", "CSS"],
        manual_skills=["JavaScript", "CSS"],
        legacy_skills=[],
    )
    db.add_all([profile, user])
    db.commit()
    profile_id = profile.id
    db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id=1, role="seeker")
    try:
        deleted = TestClient(app).delete(f"/api/skill-gap/candidates/{profile_id}")
        assert deleted.status_code == 200

        db = test_session()
        persisted_user = db.query(User).filter_by(id=1).one()
        assert persisted_user.get_skills_list() == ["JavaScript", "CSS"]
        assert persisted_user.has_reviewed_skills()
        assert db.query(CandidateProfile).filter_by(owner_user_id=1).count() == 0
        db.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_delete_reconciles_profile_skills_and_preserves_shared_and_manual_skills(monkeypatch):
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
    retained_profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/nithar",
        source="GitHub",
        skills_json=json.dumps(["Python", "SQL"]),
    )
    unwanted_profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/other-person",
        source="GitHub",
        skills_json=json.dumps(["Python", "React", "Docker", "Java"]),
    )
    user = User(
        id=1,
        email="nithar@example.test",
        name="Nithar",
        hashed_password="not-used",
        role="seeker",
    )
    user.set_reviewed_skills(
        ["Python", "SQL", "React", "Docker", "Java"],
        manual_skills=["Docker"],
        legacy_skills=[],
    )
    db.add_all([
        user,
        retained_profile,
        unwanted_profile,
        JobPosting(
            job_id="reviewed-source-deletion-test",
            title="Reviewed Source Deletion Role",
            company="Example Co",
            job_link="https://jobs.example/reviewed-source-deletion",
            skills_processed=json.dumps({
                "canonical_skills": ["Python", "SQL", "React", "Docker", "Java"],
            }),
        ),
    ])
    db.commit()
    unwanted_profile_id = unwanted_profile.id
    retained_profile_id = retained_profile.id
    db.close()

    def override_current_user(db=Depends(get_db)):
        return db.query(User).filter_by(id=1).one()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_current_user

    semantic_candidate_skills = {}

    def mocked_match_skills(candidate_skills, required_skills):
        semantic_candidate_skills["skills"] = candidate_skills
        return {
            "exact_matches": [
                {"candidate_skill": skill, "required_skill": skill}
                for skill in candidate_skills
                if skill in required_skills
            ],
            "potential_semantic_matches": [],
            "missing_skills": [
                skill for skill in required_skills if skill not in candidate_skills
            ],
            "semantic_matching_error": None,
        }

    monkeypatch.setattr(skill_gap_api, "match_skills", mocked_match_skills)
    client = TestClient(app)
    try:
        deleted = client.request(
            "DELETE",
            f"/api/skill-gap/candidates/{unwanted_profile_id}",
            json={
                "skills": ["Python", "SQL", "React", "Docker", "Java"],
                "manual_skills": ["Docker"],
                "legacy_skills": [],
            },
        )
        assert deleted.status_code == 200
        assert deleted.json()["skills"] == ["Python", "SQL", "Docker"]
        assert deleted.json()["manual_skills"] == ["Docker"]

        listed = client.get("/api/skill-gap/candidates")
        assert listed.status_code == 200
        assert listed.json()["total"] == 1
        assert [profile["id"] for profile in listed.json()["items"]] == [retained_profile_id]

        restored_skills = client.get("/api/skill-gap/candidate-skills")
        assert restored_skills.status_code == 200
        assert restored_skills.json()["skills"] == ["Python", "SQL", "Docker"]
        assert restored_skills.json()["manual_skills"] == ["Docker"]

        regular_analysis = client.post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Reviewed Source Deletion Role"},
        )
        assert regular_analysis.status_code == 200
        assert regular_analysis.json()["matching_skills"] == ["Python", "SQL", "Docker"]
        assert regular_analysis.json()["missing_skills"] == ["React", "Java"]

        semantic_analysis = client.post(
            "/api/skill-gap/semantic-analysis",
            json={"skills": [], "target_role": "Reviewed Source Deletion Role"},
        )
        assert semantic_analysis.status_code == 200
        assert semantic_candidate_skills["skills"] == ["Python", "SQL", "Docker"]
        assert {
            match["required_skill"]
            for match in semantic_analysis.json()["exact_matches"]
        } == {"Python", "SQL", "Docker"}
        assert semantic_analysis.json()["missing_skills"] == ["React", "Java"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_failed_profile_delete_keeps_profile_and_reviewed_skills(monkeypatch):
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
    profile = CandidateProfile(
        owner_user_id=1,
        source_url="https://github.com/failure-test",
        source="GitHub",
        skills_json=json.dumps(["React"]),
    )
    user = User(
        id=1,
        email="failure@example.test",
        name="Failure Test",
        hashed_password="not-used",
        role="seeker",
    )
    user.set_reviewed_skills(["React"])
    db.add_all([profile, user])
    db.commit()
    profile_id = profile.id
    db.close()

    def fail_before_delete(mapper, connection, target):
        raise RuntimeError("Simulated delete failure")

    event.listen(CandidateProfile, "before_delete", fail_before_delete)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=1,
        role="seeker",
        skills=json.dumps({"skills": ["React"], "reviewed": True, "manual_skills": [], "legacy_skills": []}),
    )
    try:
        client = TestClient(app, raise_server_exceptions=False)
        failed = client.request(
            "DELETE",
            f"/api/skill-gap/candidates/{profile_id}",
            json={"skills": ["React"], "manual_skills": [], "legacy_skills": []},
        )
        assert failed.status_code == 500

        db = test_session()
        assert db.query(CandidateProfile).filter_by(id=profile_id).one()
        assert db.query(User).filter_by(id=1).one().get_skills_list() == ["React"]
        db.close()
    finally:
        event.remove(CandidateProfile, "before_delete", fail_before_delete)
        app.dependency_overrides.clear()
        engine.dispose()