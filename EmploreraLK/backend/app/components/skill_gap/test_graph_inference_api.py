import json

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.core.database import Base
from app.main import app
from app.components.skill_gap.models import CandidateProfile
from app.models.job_posting import JobPosting
from app.models.user import User


def test_skill_gap_api_returns_inference_fields_without_unverified_edges():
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
        job_id="graph-inference-api-test",
        title="Graph Inference Test Role",
        company="Example Co",
        job_link="https://jobs.example/graph-inference",
        skills_processed=json.dumps({"canonical_skills": ["Machine Learning", "Python"]}),
    ))
    db.add(JobPosting(
        job_id="graph-inference-api-test-second",
        title="Graph Inference Test Role",
        company="Example Co",
        job_link="https://jobs.example/graph-inference-second",
        skills_processed=json.dumps({"canonical_skills": ["Machine Learning", "Python"]}),
    ))
    db.commit()
    db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=1,
        role="seeker",
        skills=json.dumps(["Python"]),
    )
    try:
        response = TestClient(app).post(
            "/api/skill-gap",
            json={"skills": [], "target_role": "Graph Inference Test Role"},
        )

        assert response.status_code == 200
        result = response.json()
        assert result["matching_skills"] == ["Python"]
        assert result["missing_skills"] == ["Machine Learning"]
        assert result["explicit_missing_skills"] == ["Machine Learning"]
        assert {
            gap["skill"] for gap in result["potential_hidden_prerequisite_gaps"]
        } == {"Multivariable Calculus", "Linear Algebra", "Probability"}
        assert result["knowledge_graph"]["relationships"]
        assert all(
            evidence["verified"] is True
            and evidence["requirement_level"] == (
                "required"
                if relationship["relationship_type"] == "PREREQUISITE_FOR"
                else "recommended"
            )
            and evidence["source_name"]
            and evidence["source_url"].startswith("https://")
            and evidence["note"]
            and evidence["evidence_scope"]
            for relationship in result["knowledge_graph"]["relationships"]
            for evidence in relationship["evidence_sources"]
        )
        assert any(
            relationship["relationship_type"] == "RECOMMENDED_PRIOR_KNOWLEDGE"
            for relationship in result["knowledge_graph"]["relationships"]
        )
        recommendations = [
            relationship
            for relationship in result["knowledge_graph"]["relationships"]
            if relationship["relationship_type"] == "RECOMMENDED_PRIOR_KNOWLEDGE"
        ]
        assert {relationship["target"] for relationship in recommendations} == {
            "skill:machine learning"
        }
        assert all(
            "pytorch" not in relationship["source"]
            and "scikit-learn" not in relationship["source"]
            for relationship in result["knowledge_graph"]["relationships"]
        )
        relevant_skill_ids = {
            f"skill:{skill.casefold()}"
            for skill in result["explicit_missing_skills"]
        } | {
            f"skill:{gap['skill'].casefold()}"
            for gap in result["potential_hidden_prerequisite_gaps"]
        }
        assert all(
            relationship["target"] in relevant_skill_ids
            for relationship in result["knowledge_graph"]["relationships"]
        )
        assert all(
            "development_sample" not in evidence["source_type"]
            for relationship in result["knowledge_graph"]["relationships"]
            for evidence in relationship["evidence_sources"]
        )
        assert {
            tuple(explanation["path"])
            for explanation in result["explanation_paths"]
        } == {
            ("Multivariable Calculus", "Machine Learning"),
            ("Linear Algebra", "Machine Learning"),
            ("Probability", "Machine Learning"),
        }
        for explanation in result["explanation_paths"]:
            assert explanation["explicit_missing_skill"] == "Machine Learning"
            assert len(explanation["relationship_types"]) == len(explanation["path"]) - 1
            assert all(
                evidence["verified"] is True
                for evidence in explanation["evidence_sources"]
            )
        assert result["prerequisite_data_available"] is True

        # Existing dashboard response fields and graph shape remain available.
        assert result["match_percentage"] == 50
        assert result["graph_data"]["nodes"]
        assert result["graph_data"]["links"]
        assert result["skill_roadmap"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_next_js_api_infers_only_prerequisites_absent_from_aggregated_candidate_skills():
    scenarios = (
        ([], [], {"HTML", "CSS"}),
        (["HTML"], [], {"CSS"}),
        ([], ["CSS"], {"HTML"}),
        (["HTML"], ["CSS"], set()),
    )

    for index, (stored_skills, request_skills, expected_gaps) in enumerate(scenarios):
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
            job_id=f"next-js-graph-test-{index}",
            title="Next.js Graph Test Role",
            company="Example Co",
            job_link=f"https://jobs.example/next-js-graph-{index}",
            skills_processed=json.dumps({"canonical_skills": ["Next.js"]}),
        ))
        db.add(JobPosting(
            job_id=f"next-js-graph-test-second-{index}",
            title="Next.js Graph Test Role",
            company="Example Co",
            job_link=f"https://jobs.example/next-js-graph-second-{index}",
            skills_processed=json.dumps({"canonical_skills": ["Next.js"]}),
        ))
        if stored_skills:
            db.add(CandidateProfile(
                owner_user_id=1,
                source_url=f"https://profiles.example/next-js-{index}",
                source="test",
                skills_json=json.dumps(stored_skills),
            ))
        db.commit()
        db.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: User(
            id=1,
            role="seeker",
            skills=json.dumps(["JavaScript"]),
        )
        try:
            response = TestClient(app).post(
                "/api/skill-gap",
                json={
                    "skills": request_skills,
                    "target_role": "Next.js Graph Test Role",
                },
            )

            assert response.status_code == 200
            result = response.json()
            assert result["explicit_missing_skills"] == ["Next.js"]
            assert {
                gap["skill"] for gap in result["potential_hidden_prerequisite_gaps"]
            } == expected_gaps

            graph_nodes = {
                node["name"]: node
                for node in result["knowledge_graph"]["nodes"]
            }
            assert graph_nodes["HTML"]["candidate_has_skill"] is ("HTML" in stored_skills)
            assert graph_nodes["CSS"]["candidate_has_skill"] is ("CSS" in request_skills)
            assert all(
                relationship["target"] == "skill:next.js"
                for relationship in result["knowledge_graph"]["relationships"]
            )
            for gap in result["potential_hidden_prerequisite_gaps"]:
                for explanation in gap["explanations"]:
                    assert explanation["explicit_missing_skill"] == "Next.js"
                    assert explanation["path"] == [gap["skill"], "Next.js"]
                    assert explanation["evidence_sources"]
                    assert all(
                        evidence["verified"] is True
                        and evidence["requirement_level"] == "required"
                        and evidence["source_url"].startswith("https://")
                        for evidence in explanation["evidence_sources"]
                    )
            assert result["prerequisite_data_available"] is True
        finally:
            app.dependency_overrides.clear()
            engine.dispose()
