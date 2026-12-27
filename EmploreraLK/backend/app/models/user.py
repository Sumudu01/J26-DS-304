import json
from datetime import datetime, timezone
from typing import List
from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime
from sqlalchemy.sql import func
from app.core.database import Base

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=True)  # nullable for OAuth-only accounts
    name = Column(String(255), nullable=False)
    role = Column(String(50), default="seeker", nullable=False)  # 'seeker', 'recruiter', 'admin'

    # OAuth fields
    google_id = Column(String(255), unique=True, nullable=True, index=True)
    linkedin_id = Column(String(255), unique=True, nullable=True, index=True)
    avatar_url = Column(String(512), nullable=True)

    # Seeker specific fields
    current_role = Column(String(255), nullable=True)
    target_role = Column(String(255), nullable=True)
    skills = Column(Text, nullable=True)  # JSON list; reviewed lists also carry an internal marker

    # Recruiter specific fields
    company = Column(String(255), nullable=True)

    # Account status
    is_active = Column(Boolean, default=True, nullable=False)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def get_skills_list(self) -> List[str]:
        """Convert skills column to list of strings."""
        if not self.skills:
            return []
        try:
            parsed = json.loads(self.skills)
            if isinstance(parsed, list):
                return [str(s).strip() for s in parsed if str(s).strip()]
            if isinstance(parsed, dict) and isinstance(parsed.get("skills"), list):
                return [str(s).strip() for s in parsed["skills"] if str(s).strip()]
        except Exception:
            pass
        return [s.strip() for s in self.skills.split(",") if s.strip()]

    def has_reviewed_skills(self) -> bool:
        """Whether the seeker has explicitly accepted a skill review list."""
        if not self.skills:
            return False
        try:
            parsed = json.loads(self.skills)
        except (TypeError, ValueError):
            return False
        return isinstance(parsed, dict) and parsed.get("reviewed") is True

    def get_reviewed_skill_sources(self) -> dict[str, List[str]]:
        """Read skill origins while preserving unknown legacy skills safely."""
        skills = self.get_skills_list()
        try:
            parsed = json.loads(self.skills or "[]")
        except (TypeError, ValueError):
            parsed = []
        if not isinstance(parsed, dict) or parsed.get("reviewed") is not True:
            return {"manual_skills": [], "legacy_skills": skills}

        manual_skills = parsed.get("manual_skills")
        legacy_skills = parsed.get("legacy_skills")
        if not isinstance(manual_skills, list) or not isinstance(legacy_skills, list):
            return {"manual_skills": [], "legacy_skills": skills}
        return {
            "manual_skills": [str(skill).strip() for skill in manual_skills if str(skill).strip()],
            "legacy_skills": [str(skill).strip() for skill in legacy_skills if str(skill).strip()],
        }

    def set_skills_list(self, skills_input) -> None:
        """Store skills as a JSON array string."""
        if isinstance(skills_input, list):
            clean_list = [str(s).strip() for s in skills_input if str(s).strip()]
        elif isinstance(skills_input, str):
            clean_list = [s.strip() for s in skills_input.split(",") if s.strip()]
        else:
            clean_list = []
        if self.has_reviewed_skills():
            previous_sources = self.get_reviewed_skill_sources()
            manual_keys = {skill.casefold() for skill in previous_sources["manual_skills"]}
            self.set_reviewed_skills(
                clean_list,
                manual_skills=[
                    skill for skill in clean_list if skill.casefold() in manual_keys
                ],
                legacy_skills=[
                    skill for skill in clean_list if skill.casefold() not in manual_keys
                ],
            )
        else:
            self.skills = json.dumps(clean_list)

    def set_reviewed_skills(
        self,
        skills_input: List[str],
        *,
        manual_skills: List[str] | None = None,
        legacy_skills: List[str] | None = None,
    ) -> None:
        """Persist the seeker's accepted list in the existing skills column."""
        accepted = [str(skill).strip() for skill in skills_input if str(skill).strip()]
        accepted_keys = {skill.casefold() for skill in accepted}
        if manual_skills is None or legacy_skills is None:
            existing_sources = self.get_reviewed_skill_sources()
            if manual_skills is None:
                manual_skills = existing_sources["manual_skills"]
            if legacy_skills is None:
                legacy_skills = existing_sources["legacy_skills"]
        manual_keys = {
            str(skill).strip().casefold()
            for skill in manual_skills
            if str(skill).strip()
        }
        legacy_keys = {
            str(skill).strip().casefold()
            for skill in legacy_skills
            if str(skill).strip()
        }
        self.skills = json.dumps({
            "skills": accepted,
            "reviewed": True,
            "manual_skills": [
                skill for skill in accepted if skill.casefold() in manual_keys
            ],
            "legacy_skills": [
                skill for skill in accepted
                if skill.casefold() in legacy_keys and skill.casefold() not in manual_keys
            ],
        })
