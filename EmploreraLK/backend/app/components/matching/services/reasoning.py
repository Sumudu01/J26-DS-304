"""Optional LLM reasoning over Cross-Encoder-ranked job recommendations."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv

logger = logging.getLogger("emploreralk.components.matching")

DEFAULT_LLM_MODEL = "gpt-4o-mini"
DEFAULT_LLM_ENDPOINT = "https://api.openai.com/v1/chat/completions"
# After a 429 (quota exhausted / rate limited) the endpoint is not called again
# for this long, so every request does not pay for a failing round trip.
_QUOTA_COOLDOWN_SECONDS = 600
# A rate-limit wait up to this long is waited out once instead of pausing.
_SHORT_WAIT_SECONDS = 15
_quota_blocked_until = 0.0

load_dotenv(Path(__file__).resolve().parents[4] / ".env")


def _value(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


NOT_EVIDENCED = "not evidenced in the provided profile"
# Many collected postings store only a title (the scraper got no description
# text); the model then said "the job names no skills", which reads as if the
# posting itself lists none.
NO_DESCRIPTION = (
    "This posting was saved without its full description, so this assessment is based "
    "on the job title and the skills listed for it; see the original posting for all requirements."
)


def _description(job: Any) -> str:
    return str(_value(job, "description_raw") or "").strip()


def _listed_skills(job: Any) -> list[str]:
    """Skills the posting names (stated, not implied), from the job record."""
    try:
        from ..models.embeddings import _stated_job_skills

        return [str(skill) for skill in _stated_job_skills(job) if str(skill).strip()]
    except Exception:
        return []


def _job_text(job: Any) -> str:
    lines = [
        f"{label}: {_value(job, field)}"
        for label, field in (("Title", "title"), ("Company", "company"), ("Location", "location"))
        if _value(job, field)
    ]
    lines.append(f"Description: {_description(job) or NO_DESCRIPTION}")
    skills = _listed_skills(job)
    if skills:
        lines.append("Skills listed for this job: " + ", ".join(skills))
    return "\n".join(lines)


def _job_reference_text(job: Any) -> str:
    """Everything the job side of the reasoning may be grounded in."""
    return "\n".join([str(_value(job, "title") or ""), _description(job), ", ".join(_listed_skills(job))])

_SYSTEM_PROMPT = "You are a careful recruitment matching analyst."


def _prompt(candidate_text: str, result: Mapping[str, Any]) -> str:
    return (
        "Assess this candidate-job match using only the supplied information. "
        "Return valid JSON with exactly these keys: fit_summary, matching_skills, "
        "skill_gaps, evidence, risks, recommendation. Do not invent facts. "
        "The recommendation must be one of strong_match, possible_match, or weak_match. "
        # Grounding: no skills the job description does not name (e.g. Hadoop or
        # Snowflake added because they are common for a data role).
        "Mention only skills and requirements that appear in the job description below; "
        "never add skills, tools or technologies it does not name, even if they are common "
        "for this kind of role. Cover every skill, tool and technology the job description "
        "names in any of its sections (responsibilities, requirements or must-have, and "
        "preferred or nice-to-have), not only the first list. If the description is not "
        "stored, use only the job title and the skills listed for this job, start "
        f"fit_summary with \"{NO_DESCRIPTION}\" and do not say the job names no skills; if "
        "neither names any skills, leave matching_skills and skill_gaps empty. "
        "In evidence and risks, cite only facts stated in the candidate or job context. "
        "Keep mandatory and nice-to-have requirements distinct: start each skill_gaps item "
        "with \"Mandatory:\" (required, must, minimum, must-have), \"Nice-to-have:\" "
        "(preferred, nice to have, a plus, an advantage, a bonus); a skill the job names "
        "without priority wording gets no label, only its name. End each item with "
        f"\": {NOT_EVIDENCED}\". When a skill is absent from the candidate profile, "
        f"say it is \"{NOT_EVIDENCED}\"; do not claim the candidate lacks it, is missing it "
        "or does not meet it.\n\n"
        f"Candidate context:\n{candidate_text}\n\n"
        f"Job context:\n{_job_text(_value(result, 'job'))}\n\n"
        f"Retrieval similarity score: {_value(result, 'retrieval_similarity_score')}\n"
        f"Cross-Encoder score: {_value(result, 'cross_encoder_score')}\n"
        f"Requirement check (career level, experience, qualifications): {_suitability_text(result)}\n"
        "Do not call it a strong_match when the requirement check reports unmet requirements."
    )


def _suitability_text(result: Mapping[str, Any]) -> str:
    fit = _value(result, "suitability")
    if not isinstance(fit, Mapping):
        return "not assessed"
    reasons = "; ".join(fit.get("reasons") or []) or "requirements met"
    return f"{fit.get('fit')} fit (score {fit.get('suitability')}): {reasons}"


def _parse_response(content: str) -> dict[str, Any]:
    try:
        value = json.loads(content)
    except (TypeError, ValueError) as error:
        raise ValueError("LLM returned invalid JSON reasoning") from error
    if not isinstance(value, dict):
        raise ValueError("LLM reasoning must be a JSON object")
    # The dashboard joins these lists as text; keep them lists of strings.
    for key in ("matching_skills", "skill_gaps", "evidence", "risks"):
        items = value.get(key)
        if isinstance(items, list):
            value[key] = [
                item if isinstance(item, str) else " ".join(str(v) for v in item.values())
                if isinstance(item, dict) else str(item)
                for item in items
            ]
    return value


def _http_reason(client: Any, endpoint: str, api_key: str, model: str, prompt: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": 4096,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    if "gpt-oss" in model:
        body["reasoning_effort"] = "medium"
    response = client.post(endpoint, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=20)
    if response.status_code == 400 and "json_validate_failed" in response.text and "reasoning_effort" in body:
        # A reasoning model can spend the completion budget on hidden reasoning
        # before writing the JSON (seen on long postings): retry with less.
        body["reasoning_effort"] = "low"
        response = client.post(endpoint, headers={"Authorization": f"Bearer {api_key}"}, json=body, timeout=20)
    response.raise_for_status()
    payload = response.json()
    content = payload["choices"][0]["message"]["content"]
    return _parse_response(content)


def _is_quota_error(error: Exception) -> bool:
    """Return True when *error* indicates an OpenAI quota / rate-limit response (HTTP 429)."""
    # httpx raises HTTPStatusError for non-2xx; check status_code attribute
    status_code = getattr(getattr(error, "response", None), "status_code", None)
    if status_code == 429:
        return True
    # Some callers may wrap or re-raise with the status code in the message
    return "429" in str(error)


def _retry_after_seconds(error: Exception) -> Optional[float]:
    """Seconds the provider asks to wait (Retry-After header or "try again in 5.4s")."""
    response = getattr(error, "response", None)
    header = getattr(response, "headers", {}).get("retry-after") if response is not None else None
    try:
        if header is not None:
            return float(header)
    except (TypeError, ValueError):
        pass
    match = re.search(r"try again in ([\d.]+)\s*(ms|s)", str(getattr(response, "text", "") or error))
    if match:
        value = float(match.group(1))
        return value / 1000 if match.group(2) == "ms" else value
    return None


_RECOMMENDATIONS = ("strong_match", "possible_match", "weak_match")


def _checked_reasoning(value: dict[str, Any]) -> dict[str, Any]:
    """Keep the dashboard's fields valid when a model skips part of the schema.

    Smaller models sometimes return the requirement lists but no
    ``skill_gaps``; the gaps are then rebuilt from the model's own requirements
    marked not evidenced, in the required wording.  An unknown recommendation
    is dropped rather than shown.
    """
    if not isinstance(value.get("skill_gaps"), list):
        gaps = []
        for key, label in (("mandatory_requirements", "mandatory"), ("nice_to_have", "nice-to-have")):
            for item in value.get(key) or []:
                if isinstance(item, Mapping) and item.get("status") == NOT_EVIDENCED and item.get("requirement"):
                    requirement = str(item["requirement"])
                    if requirement.startswith("(priority unspecified) "):
                        requirement, label_used = requirement[len("(priority unspecified) "):], "priority unspecified"
                    else:
                        label_used = label
                    gaps.append(f"{requirement} ({label_used}): {NOT_EVIDENCED}")
        if gaps or "mandatory_requirements" in value or "nice_to_have" in value:
            value["skill_gaps"] = gaps
    if value.get("recommendation") not in _RECOMMENDATIONS:
        value.pop("recommendation", None)
    for key in ("evidence", "risks"):
        # The dashboard renders these as lists; some answers give one paragraph.
        if isinstance(value.get(key), str):
            value[key] = [s for s in re.split(r"(?<=[.!?])\s+", value[key].strip()) if s]
        elif isinstance(value.get(key), Mapping):
            value[key] = [str(item) for item in value[key].values() if str(item).strip()]
    _relabel_nice_to_have(value)
    for key in ("fit_summary", "skill_gaps", "evidence", "risks"):
        field = value.get(key)
        if isinstance(field, str):
            value[key] = _not_evidenced_wording(field)
        elif isinstance(field, list):
            value[key] = [_not_evidenced_wording(item) if isinstance(item, str) else item for item in field]
    return value


# Models drift back to "lacks" even when told not to; the profile only shows
# what it states, so absence is reworded as "not evidenced".
_LACK_PATTERNS = (
    (re.compile(r"\blacks (?:any )?evidence (?:of|for)\b", re.I), "has no evidence in the provided profile of"),
    (re.compile(r"\black (?:any )?evidence (?:of|for)\b", re.I), "have no evidence in the provided profile of"),
    (re.compile(r"\black of\b", re.I), "no evidence in the provided profile of"),
    (re.compile(r"\blacking\b", re.I), "without evidence in the provided profile of"),
    (re.compile(r"\blacks\b", re.I), "has no evidence in the provided profile of"),
    (re.compile(r"\black\b", re.I), "have no evidence in the provided profile of"),
    # Same claim in other words, seen in the risks list.
    (re.compile(r"\bno evidence (?:of|for)\b", re.I), "no evidence in the provided profile of"),
    (re.compile(r"\bno (?:demonstrated|proven|mention of)\b", re.I), "no evidence in the provided profile of"),
    (re.compile(r"\babsence of\b", re.I), "no evidence in the provided profile of"),
    (re.compile(r"\bis missing\b", re.I), f"is {NOT_EVIDENCED}"),
    (re.compile(r"\bare missing\b", re.I), f"are {NOT_EVIDENCED}"),
    (re.compile(r"\bmissing\b", re.I), "no evidence in the provided profile of"),
    (re.compile(r"\bis not met\b", re.I), f"is {NOT_EVIDENCED}"),
    (re.compile(r"\bare not met\b", re.I), f"are {NOT_EVIDENCED}"),
    (re.compile(r"\bnot met\b", re.I), NOT_EVIDENCED),
    (re.compile(r"\b(?:does not|doesn't) (?:have|possess)\b", re.I), "has no evidence in the provided profile of"),
    (re.compile(r"\b(?:do not|don't) (?:have|possess)\b", re.I), "have no evidence in the provided profile of"),
    (re.compile(r"\bno (?:prior |professional |demonstrable )?experience\b", re.I), "no evidence in the provided profile of experience"),
    (re.compile(r"\bnot (?:mentioned|listed|shown|stated) in the (?:candidate'?s? )?profile\b", re.I), NOT_EVIDENCED),
)
# Technologies a model tends to add because they are common for a role.  An
# evidence or risk item naming one that neither the job nor the candidate
# context mentions is dropped (a fit_summary sentence is removed).
_COMMON_TECH = (
    "hadoop", "dbt", "snowflake", "redshift", "airflow", "kafka", "kubernetes", "docker", "terraform",
    "aws", "gcp", "google cloud", "azure", "databricks", "spark", "pyspark", "tableau", "power bi",
    "looker", "java", "scala", "golang", "c#", ".net", "react", "angular", "vue", "node.js", "django",
    "flask", "fastapi", "spring boot", "mongodb", "postgresql", "mysql", "nosql", "bigquery", "synapse",
    "jenkins", "git", "ci/cd", "linux", "tensorflow", "pytorch", "scikit-learn", "pandas", "salesforce",
    "sap", "jira", "graphql", "microservices", "typescript", "javascript", "python", "sql", "excel vba",
)
_NO_SKILLS_CLAIM = re.compile(
    r"job description (?:does not|doesn't|did not) (?:list|name|mention|specify|include)"
    r"|no (?:specific )?(?:skills|requirements|technologies)[^.]*(?:listed|named|specified|mentioned)",
    re.I,
)


def _tech_pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.I)


_TECH_PATTERNS = [(term, _tech_pattern(term)) for term in _COMMON_TECH]


def _unsupported_terms(text: str, known: str) -> list[str]:
    return [term for term, pattern in _TECH_PATTERNS if pattern.search(text) and not pattern.search(known)]


_MANDATORY_WORDING = re.compile(r"\b(must|required|requirements?|minimum|mandatory|essential)\b", re.I)
_NICE_LINE_WORDING = re.compile(
    r"\b(preferred|nice[- ]to[- ]have|(?:a|an) (?:big |great )?(?:plus|advantage|bonus)|desirable|good to have)\b", re.I
)
_REQUIREMENT_HEADING = re.compile(
    r"\b(looking for|qualifications?|what you(?:'ll| will)? (?:need|bring|have)|who you are|you have)\b", re.I
)
_NEGATION = re.compile(r"\b(not|no|without|absent)\b", re.I)


def _gap_name(gap: str) -> str:
    return _PRIORITY_PREFIX.sub("", gap).split(f": {NOT_EVIDENCED}")[0].strip(" .:")


def _plain_skill_gaps(value: dict[str, Any]) -> dict[str, Any]:
    """Show skill gaps as skill names only.

    The priority labels and the "not evidenced" wording are used while the
    gaps are checked; the dashboard lists just the gapped skills.
    """
    gaps = value.get("skill_gaps")
    if isinstance(gaps, list):
        names: list[Any] = []
        for gap in gaps:
            name = _gap_name(gap) if isinstance(gap, str) else gap
            # "7+ years experience" is an experience requirement, already shown
            # in the fit badge, not a skill.
            if isinstance(name, str) and re.search(r"\b\d+\s*\+?\s*(?:-\s*\d+\s*)?years?\b", name, re.I):
                continue
            if name and name not in names:
                names.append(name)
        value["skill_gaps"] = names
    return value


def _description_priority(skill: str, description: str) -> Optional[str]:
    """'Mandatory' or 'Nice-to-have' from where the description names the skill.

    The line's own wording ("TypeScript preferred") decides first, then a
    nice-to-have heading, then a requirements heading (which often also holds
    a plain "Our stack" line).  None when the description gives no priority.
    """
    pattern = _tech_pattern(skill)
    heading: Optional[str] = None
    by_line: set[str] = set()
    by_heading: set[str] = set()
    for line in description.splitlines():
        stripped = line.strip()
        is_heading = stripped and not stripped.startswith(("-", "*", "•")) and len(stripped) <= 60
        if is_heading:
            heading = ("Nice-to-have" if _NICE_LINE_WORDING.search(stripped) or "nice to have" in stripped.casefold()
                       else "Mandatory" if _MANDATORY_WORDING.search(stripped) or _REQUIREMENT_HEADING.search(stripped)
                       else None)
        if not pattern.search(stripped) or is_heading:
            continue
        for part in re.split(r"[;.]", stripped):
            if not pattern.search(part):
                continue
            if _NICE_LINE_WORDING.search(part):
                by_line.add("Nice-to-have")
            elif _MANDATORY_WORDING.search(part):
                by_line.add("Mandatory")
            elif heading:
                by_heading.add(heading)
    if by_line:
        return "Mandatory" if "Mandatory" in by_line else "Nice-to-have"
    if by_heading:
        return "Nice-to-have" if "Nice-to-have" in by_heading else "Mandatory"
    return None


def _consistent_skills(value: dict[str, Any], description: str, candidate_text: str) -> dict[str, Any]:
    """Make skill_gaps agree with the description and the profile.

    A gap the candidate profile names word for word is a match, not a gap; a
    Mandatory gap the description only lists as preferred becomes
    Nice-to-have; a skill listed under two priorities is kept once.
    """
    gaps = value.get("skill_gaps")
    if not isinstance(gaps, list):
        return value
    matches = value.get("matching_skills") if isinstance(value.get("matching_skills"), list) else []
    kept: list[Any] = []
    seen: set[str] = set()
    moved: list[str] = []
    for gap in gaps:
        if not isinstance(gap, str):
            kept.append(gap)
            continue
        name = _gap_name(gap)
        if name and _tech_pattern(name).search(candidate_text):
            moved.append(name)
            if name.casefold() not in {str(m).casefold() for m in matches}:
                matches.append(name)
            continue
        label = (_PRIORITY_PREFIX.match(gap).group(1).capitalize() if _PRIORITY_PREFIX.match(gap) else None)
        priority = _description_priority(name, description) if name else None
        if priority and (label or "").casefold() != priority.casefold():
            gap = f"{priority}: {name}: {NOT_EVIDENCED}"
        elif label == "Unspecified":
            # A gap is a skill not evidenced in the profile; "Unspecified:"
            # read as if the skill itself were unclear, so no label is shown.
            gap = f"{name}: {NOT_EVIDENCED}"
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        kept.append(gap)
    value["skill_gaps"] = kept
    if moved:
        value["matching_skills"] = matches
        for key in ("evidence", "risks"):
            if isinstance(value.get(key), list):
                value[key] = [
                    item for item in value[key]
                    if not (isinstance(item, str) and _NEGATION.search(item)
                            and any(_tech_pattern(name).search(item) for name in moved))
                ]
    return value


def _grounded_claims(value: dict[str, Any], job_text: str, candidate_text: str, has_description: bool) -> dict[str, Any]:
    """Keep evidence, risks and fit_summary to what the job and candidate contexts state."""
    known = f"{job_text}\n{candidate_text}"
    for key in ("evidence", "risks"):
        items = value.get(key)
        if isinstance(items, list):
            value[key] = [item for item in items if not _unsupported_terms(str(item), known)]
    summary = value.get("fit_summary")
    if isinstance(summary, str):
        sentences = re.split(r"(?<=[.!?])\s+", summary.strip())
        kept = [s for s in sentences if s and not _unsupported_terms(s, known)]
        if not has_description:
            kept = [s for s in kept if not _NO_SKILLS_CLAIM.search(s) and NO_DESCRIPTION[:40] not in s]
            kept.insert(0, NO_DESCRIPTION)
        value["fit_summary"] = " ".join(kept)
    if not has_description and value.get("recommendation") == "strong_match":
        # Requirements that were never seen cannot support a strong match.
        value["recommendation"] = "possible_match"
    return value
_NICE_WORDING = re.compile(r"\b((?:an? )?(?:big |great )?(?:plus|bonus|advantage)|preferred|desirable|nice to have)\b", re.I)
_UNSPECIFIED = "(priority unspecified) "


_PRIORITY_PREFIX = re.compile(r"^\s*(mandatory|nice-to-have|unspecified)\s*:\s*", re.I)
_GENERIC_WORDS = {
    "and", "or", "the", "with", "for", "of", "in", "on", "to", "a", "an", "experience", "knowledge",
    "skills", "skill", "strong", "good", "years", "year", "proficiency", "familiarity", "understanding",
    "ability", "working", "required", "preferred", "plus", "not", "evidenced", "provided", "profile",
}


def _grounded_skills(value: dict[str, Any], description: str) -> dict[str, Any]:
    """Keep only skill items whose words appear in the job description.

    The model is told to name only skills from the description, but can still
    add ones that are common for the role (Hadoop, dbt, Snowflake...).  An item
    is kept when at least one of its specific words occurs in the description;
    with no description there is nothing to ground skills in.
    """
    words = set(re.findall(r"[a-z0-9+#.]+", description.casefold()))
    for key in ("matching_skills", "skill_gaps"):
        items = value.get(key)
        if not isinstance(items, list):
            continue
        kept = []
        for item in items:
            text = _PRIORITY_PREFIX.sub("", str(item)).split(":")[0].casefold()
            specific = [w.strip(".") for w in re.findall(r"[a-z0-9+#.]+", text)]
            specific = [w for w in specific if w and w not in _GENERIC_WORDS]
            found = sum(1 for w in specific if w in words or f"{w}." in words)
            # At least half of the item's specific words must occur in the
            # description: "Azure Data Lake" does not pass on "Azure" alone.
            if words and specific and found * 2 >= len(specific):
                kept.append(item)
        if key == "skill_gaps":
            kept = [
                item if not isinstance(item, str) or NOT_EVIDENCED in item
                else f"{item.rstrip(' .:')}: {NOT_EVIDENCED}"
                for item in kept
            ]
        value[key] = kept
    return value


def _not_evidenced_wording(text: str) -> str:
    for pattern, replacement in _LACK_PATTERNS:
        text = pattern.sub(
            lambda m, r=replacement: r[:1].upper() + r[1:] if m.group(0)[:1].isupper() else r, text
        )
    return text


def _relabel_nice_to_have(value: dict[str, Any]) -> None:
    """Items the description itself calls a plus or preferred are nice-to-have, not unspecified."""
    relabelled: list[str] = []
    for item in value.get("nice_to_have") or []:
        requirement = item.get("requirement") if isinstance(item, Mapping) else None
        if isinstance(requirement, str) and requirement.startswith(_UNSPECIFIED) and _NICE_WORDING.search(requirement):
            item["requirement"] = requirement[len(_UNSPECIFIED):]
            name = _NICE_WORDING.split(item["requirement"])[0].strip(" ,.-!")
            name = re.sub(r"\s+(?:is|are|would be|will be)$", "", name, flags=re.I)
            relabelled.append(name.casefold())
    if relabelled and isinstance(value.get("skill_gaps"), list):
        value["skill_gaps"] = [
            gap.replace("(priority unspecified)", "(nice-to-have)")
            if isinstance(gap, str) and any(name and name in gap.casefold() for name in relabelled) else gap
            for gap in value["skill_gaps"]
        ]


def llm_call_expected(client: Any = None, api_key: Optional[str] = None) -> bool:
    """True when reason_about_matches() would make a network call right now."""
    if client is not None:
        return True
    if not (api_key or os.getenv("EMPLORERALK_LLM_API_KEY")):
        return False
    return time.monotonic() >= _quota_blocked_until


def reason_about_matches(
    candidate_text: str,
    ranked_jobs: Iterable[Mapping[str, Any]],
    *,
    client: Any = None,
    model: Optional[str] = None,
    endpoint: Optional[str] = None,
    api_key: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Add grounded LLM reasoning after Cross-Encoder ranking when configured.

    429 circuit-breaker
    -------------------
    Once any call to the LLM returns a 429 (rate-limit / quota exhausted) the
    remaining jobs in the batch are immediately skipped with
    ``llm_reasoning=None``.  This prevents up to ``reasoning_top_k × timeout``
    seconds of extra latency (e.g. 3 × 20 s = 60 s) from blocking the whole
    recommendation response when the API key has run out of quota.

    The per-call HTTP timeout is also capped at 8 s (down from 20 s) because
    a 429 response is typically returned quickly; waiting 20 s per failed call
    adds unnecessary latency.
    """
    global _quota_blocked_until
    results = [dict(result) for result in ranked_jobs]
    configured_key = api_key or os.getenv("EMPLORERALK_LLM_API_KEY")
    if not configured_key and client is None:
        return [{**result, "llm_reasoning": None} for result in results]
    if client is None and time.monotonic() < _quota_blocked_until:
        return [{**result, "llm_reasoning": None} for result in results]

    llm_model = model or os.getenv("EMPLORERALK_LLM_MODEL", DEFAULT_LLM_MODEL)
    llm_endpoint = endpoint or os.getenv("EMPLORERALK_LLM_ENDPOINT", DEFAULT_LLM_ENDPOINT)
    # Reduced timeout: 8 s is enough for a healthy API; 429s arrive instantly.
    http_client = client or httpx.Client(timeout=8.0)
    quota_exhausted = False  # circuit-breaker flag
    try:
        for result in results:
            # ── Circuit-breaker: skip remaining calls after a 429 ─────────────
            if quota_exhausted:
                result["llm_reasoning"] = None
                continue

            prompt = _prompt(candidate_text, result)
            try:
                for attempt in (1, 2):
                    try:
                        if client is not None and callable(client):
                            reasoning = client(prompt)
                        elif client is not None and callable(getattr(client, "reason", None)):
                            reasoning = client.reason(prompt)
                        else:
                            reasoning = _http_reason(
                                http_client,
                                llm_endpoint,
                                configured_key or "",
                                llm_model,
                                prompt,
                            )
                        break
                    except Exception as error:
                        # A per-minute rate limit (Groq's free tier: 8,000 tokens a
                        # minute, ~2,500 per explanation) clears in seconds: wait and
                        # retry once instead of dropping explanations for minutes.
                        wait = _retry_after_seconds(error)
                        if attempt == 1 and _is_quota_error(error) and wait is not None and wait <= _SHORT_WAIT_SECONDS:
                            time.sleep(wait + 0.5)
                            continue
                        raise
                if not isinstance(reasoning, Mapping):
                    raise ValueError("LLM reasoning must be a mapping")
                job = _value(result, "job")
                job_text = _job_reference_text(job)
                result["llm_reasoning"] = _plain_skill_gaps(_grounded_claims(
                    _consistent_skills(
                        _grounded_skills(_checked_reasoning(dict(reasoning)), job_text),
                        _description(job),
                        candidate_text,
                    ),
                    job_text,
                    candidate_text,
                    bool(_description(job)),
                ))
            except Exception as error:
                if _is_quota_error(error):
                    quota_exhausted = True
                    # Out of credit has no retry hint: pause the full cooldown.
                    pause = _retry_after_seconds(error) or _QUOTA_COOLDOWN_SECONDS
                    if client is None:
                        _quota_blocked_until = time.monotonic() + pause
                    logger.warning(
                        "LLM 429 (quota or rate limit) — skipping LLM reasoning for "
                        "%d s: %s",
                        pause,
                        error,
                    )
                else:
                    logger.warning(
                        "Skipping LLM reasoning for job %s: %s",
                        result.get("job_id"),
                        error,
                    )
                result["llm_reasoning"] = None
    finally:
        if client is None:
            http_client.close()
    return results
