import json
import re
from typing import Iterable, Optional


def _skill_key(value: str) -> str:
    return re.sub(r"[^a-z0-9+#.]", "", " ".join(value.split()).casefold())


_CANONICAL_SKILLS = {
    "javascript": "JavaScript",
    "js": "JavaScript",
    "typescript": "TypeScript",
    "ts": "TypeScript",
    "react": "React",
    "reactjs": "React",
    "vue": "Vue",
    "vuejs": "Vue",
    "angular": "Angular",
    "angularjs": "Angular",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "mysql": "MySQL",
    "mongodb": "MongoDB",
    "html": "HTML",
    "html5": "HTML",
    "css": "CSS",
    "css3": "CSS",
    "api": "API",
    "apis": "APIs",
    "aws": "AWS",
    "gcp": "GCP",
    "sql": "SQL",
    "nosql": "NoSQL",
    " ai ": "Artificial Intelligence",
    "ml": "Machine Learning",
    "c++": "C++",
    "c#": "C#",
    "csharp": "C#",
    "dotnet": ".NET",
    "net": ".NET",
    "ci/cd": "CI/CD",
    "devops": "DevOps",
    "fastapi": "FastAPI",
    "tensorflow": "TensorFlow",
    "pytorch": "PyTorch",
    "numpy": "NumPy",
    "scikit-learn": "scikit-learn",
    "scikitlearn": "scikit-learn",
    "sklearn": "scikit-learn",
    "node": "Node.js",
}
_CANONICAL_BY_KEY = {_skill_key(alias): canonical for alias, canonical in _CANONICAL_SKILLS.items()}


def normalize_skill(value: object) -> Optional[str]:
    if value is None:
        return None
    cleaned = " ".join(str(value).split())
    if not cleaned:
        return None
    canonical = _CANONICAL_BY_KEY.get(_skill_key(cleaned))
    if canonical:
        return canonical
    return " ".join(word[:1].upper() + word[1:].lower() for word in cleaned.split())


def normalize_skills(values: Optional[Iterable[object] | str]) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        candidates = re.split(r"[,;\n|]+", values)
    else:
        candidates = values

    normalized = []
    seen = set()
    for value in candidates:
        skill = normalize_skill(value)
        if skill and skill.casefold() not in seen:
            normalized.append(skill)
            seen.add(skill.casefold())
    return normalized


def get_job_posting_skills(extracted_json: Optional[str], processed_json: Optional[str]) -> list[str]:
    if processed_json:
        try:
            processed = json.loads(processed_json)
        except (TypeError, ValueError):
            processed = {}
        if isinstance(processed, dict):
            canonical_skills = processed.get("canonical_skills")
            if not isinstance(canonical_skills, list) or not canonical_skills:
                normalized_items = processed.get("normalized_items", [])
                canonical_skills = [
                    item["canonical_name"]
                    for item in normalized_items
                    if isinstance(item, dict) and isinstance(item.get("canonical_name"), str)
                ] if isinstance(normalized_items, list) else []
            stored_skills = [skill for skill in canonical_skills if isinstance(skill, str) and skill.strip()]
            if stored_skills:
                return stored_skills

    if not extracted_json:
        return []
    try:
        extracted = json.loads(extracted_json)
    except (TypeError, ValueError):
        extracted = extracted_json
    if isinstance(extracted, str):
        extracted = extracted.split(",")
    if not isinstance(extracted, list):
        return []
    return [skill for skill in extracted if isinstance(skill, str) and skill.strip()]