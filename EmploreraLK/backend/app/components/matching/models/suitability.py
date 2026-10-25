"""Career-level, experience and qualification suitability for re-ranking.

Semantic similarity (BGE-M3 + Cross-Encoder) says *what* a job is about; it
does not say whether the candidate meets its requirements.  A "Senior Data
Engineer, 5+ years" posting is semantically close to an undergraduate data
science CV, but it is not a strong match for that candidate.

This module compares, rule by rule and with a readable reason for each:

* career level  — the job's seniority vs. the candidate's level,
* experience    — the job's minimum years vs. the candidate's work history,
* qualification — the job's required degree vs. the candidate's education.

Job requirements come from the NLP extraction agent's stored fields
(``seniority_level``, ``experience_years_min``, ``education_level``); for jobs
it has not processed yet, the same extractors are applied to the title and
description so both kinds of job are judged alike.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any, Optional

# Ordered career ladder shared by jobs and candidates.
LEVELS = ("Intern / Student", "Junior / Entry", "Mid-Level", "Senior", "Lead / Principal", "Manager / Director")
_JOB_LEVEL_RANK = {
    "intern": 0, "junior": 1, "mid-level": 2, "senior": 3,
    "lead / principal": 4, "architect": 4, "manager / director": 5,
}
# Title keywords, most senior first, so "Associate Lead" counts as Lead.
_TITLE_LEVELS = (
    (5, r"\b(manager|director|head\s+of|vp)\b"),
    (4, r"\b(lead|principal|architect|staff)\b"),
    (3, r"\b(senior|sr\.?)\b"),
    (2, r"\b(mid[\s-]*level|intermediate)\b"),
    (1, r"\b(junior|jr\.?|associate|entry[\s-]*level|graduate)\b"),
    (0, r"\b(intern|internship|trainee|apprentice)\b"),
)
_DEGREE_RANK = {"diploma": 1, "bachelor": 2, "master": 3, "phd": 4}
_DEGREE_PATTERNS = (
    ("phd", r"\b(phd|ph\.d|doctorate)\b"),
    ("master", r"\b(master'?s|msc|m\.sc|mba|postgraduate)\b"),
    ("bachelor", r"\b(bachelor'?s|bsc|b\.sc|beng|b\.eng|b\.tech|undergraduate)\b"),
    ("diploma", r"\b(diploma|hnd|higher\s+national\s+diploma)\b"),
)
# Job side: "undergraduate" describes who may apply, not a required degree.
_JOB_DEGREE_PATTERNS = tuple(
    (name, pattern.replace("|undergraduate", "")) for name, pattern in _DEGREE_PATTERNS
)
# A posting open to people still studying for the qualification.
_JOB_ACCEPTS_STUDYING = re.compile(
    # not "undergraduate-level lecturing" or "undergraduate degree"
    r"\b(undergraduates?(?![\s-]*(?:level|lectur|teach|programmes?|programs?|courses?|degrees?))|pursuing|reading\s+for|currently\s+(?:studying|following|reading|enrolled)|"
    r"final[\s-]+year\s+(?:students?|undergraduates?)|university\s+students?)\b",
    re.IGNORECASE,
)
_IN_PROGRESS = re.compile(
    r"\b(undergraduate|reading\s+for|pursuing|currently\s+(studying|following|reading)|"
    r"expected\s+(graduation\s+)?(19|20)\d{2}|final[\s-]+year\s+student)\b|(19|20)\d{2}\s*[-–—]\s*(present|current|now|to\s+date)",
    re.IGNORECASE,
)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_DATE = r"(?:(?P<{p}m>\d{{1,2}}|[A-Za-z]{{3,9}})\.?[\s/.-]+)?(?P<{p}y>(?:19|20)\d{{2}})"
_RANGE_RE = re.compile(
    _DATE.format(p="s") + r"\s*(?:-|–|—|to|until)\s*(?:" + _DATE.format(p="e")
    + r"|(?P<present>present|current|now|to\s+date))",
    re.IGNORECASE,
)
_YEARS_PHRASE = re.compile(
    r"(\d{1,2})\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:professional\s+|industry\s+|work\s+|hands[\s-]on\s+)?experience",
    re.IGNORECASE,
)

STRONG_FIT = 0.8      # requirement fit at or above: requirements met
STRETCH_BELOW = 0.5   # requirement fit below: candidate is under-qualified
SKILL_FACTOR_FLOOR = 0.6  # skills factor when none of the job's listed skills are covered


def _value(source: Any, name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_text(v) for v in value)
    return " ".join(str(value).split())


def _nlp_agent() -> Any:
    """The forecasting NLP extractors (read-only reuse, imported lazily)."""
    try:
        from app.components.forecasting.agents.nlp_extraction_agent import NLPExtractionAgent
    except Exception:  # pragma: no cover - keep matching usable without it
        return None
    return NLPExtractionAgent


# ── Job requirements ─────────────────────────────────────────────────────────

def job_requirements(job: Any) -> dict[str, Any]:
    """Seniority rank, minimum years and required degree of a job posting."""
    title = _text(_value(job, "title"))
    description = _text(_value(job, "description_raw"))
    agent = _nlp_agent()

    # Without description text the stored years, level and education cannot
    # be checked against the posting (they may be left from an earlier
    # collection), so only what the title itself states is used.
    years = _value(job, "experience_years_min") if description else None
    if years is None and agent is not None and description:
        years = agent.extract_experience_years(description)

    # Level evidence, strongest first: a title keyword, a stored NLP level
    # ("Mid-Level" is that extractor's default when it finds nothing, so it
    # is not evidence), then the stated minimum years.  Otherwise unknown,
    # and the level is not used against the candidate.
    rank: Optional[int] = None
    for level_rank, pattern in _TITLE_LEVELS:
        if re.search(pattern, title, re.IGNORECASE):
            rank = level_rank
            break
    if rank is None and description:
        stored = _text(_value(job, "seniority_level")).lower()
        if stored and stored != "mid-level":
            rank = _JOB_LEVEL_RANK.get(stored)
    if rank is None and years:
        rank = 1 if int(years) <= 1 else 2 if int(years) <= 4 else 3

    # The description's own wording decides first: the stored education_level
    # can read "Bachelor's" from "undergraduates ... Diploma/Degree".  The
    # lowest level the posting names is the requirement ("Diploma/Degree"
    # accepts a diploma); "undergraduate" there means students are welcome.
    named = [name for name, pattern in _JOB_DEGREE_PATTERNS if re.search(pattern, description, re.IGNORECASE)]
    if not named and re.search(r"\bdegree\b", description, re.IGNORECASE):
        named.append("bachelor")   # a bare "degree" (a named level, e.g. "Master's degree", wins)
    if not named and description:
        education = _text(_value(job, "education_level"))
        named = [name for name, pattern in _DEGREE_PATTERNS if re.search(pattern, education, re.IGNORECASE)][:1]
    degree = min(named, key=_DEGREE_RANK.__getitem__) if named else None

    return {"level_rank": rank, "min_years": int(years) if years else None, "degree": degree,
            "accepts_in_progress": bool(_JOB_ACCEPTS_STUDYING.search(description)),
            "has_description": bool(description)}


# ── Candidate profile ────────────────────────────────────────────────────────

def _month(token: Optional[str]) -> int:
    if not token:
        return 1
    if token.isdigit():
        return min(max(int(token), 1), 12)
    return _MONTHS.get(token[:3].lower(), 1)


def experience_years(work_experience: str, today: Optional[date] = None) -> float:
    """Total years covered by date ranges in a work-experience section (overlaps merged)."""
    today = today or date.today()
    spans = []
    for m in _RANGE_RE.finditer(work_experience or ""):
        start = int(m.group("sy")) * 12 + _month(m.group("sm")) - 1
        if m.group("present"):
            end = today.year * 12 + today.month - 1
        else:
            end = int(m.group("ey")) * 12 + _month(m.group("em")) - 1
        if end >= start:
            spans.append([start, end + 1])
    merged: list[list[int]] = []
    for span in sorted(spans):
        if merged and span[0] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], span[1])
        else:
            merged.append(span)
    return round(sum(end - start for start, end in merged) / 12, 1)


def candidate_profile(profile: Any) -> dict[str, Any]:
    """Career level, years of experience and education of a candidate.

    Without a parsed CV, experience and education are unknown (None), not
    zero: a sparse profile must not be treated as an entry-level one.
    """
    cv = _value(profile, "cv") or {}
    work = _text(_value(cv, "work_experience"))
    education = _text(_value(cv, "education"))
    full_text = _text(_value(cv, "text"))
    current_role = _text(_value(profile, "current_role"))

    if not full_text and not work and not education:
        rank = None
        if re.search(r"\b(student|undergraduate)\b", current_role, re.IGNORECASE):
            rank = 0
        for level_rank, pattern in _TITLE_LEVELS:
            if rank is None and re.search(pattern, current_role, re.IGNORECASE):
                rank = level_rank
        return {"level_rank": rank, "years": None, "degree": None, "studying": False,
                "has_cv": False, "skills": _candidate_skills(profile)}

    years = experience_years(work)
    stated = [int(n) for n in _YEARS_PHRASE.findall(f"{work} {_text(_value(cv, 'qualifications'))}") if int(n) <= 40]
    if stated:
        years = max(years, float(max(stated)))

    degree = None
    for name, pattern in _DEGREE_PATTERNS:
        if re.search(pattern, f"{education} {full_text}", re.IGNORECASE):
            degree = name
            break
    studying = bool(_IN_PROGRESS.search(f"{education} {full_text}")) and degree in (None, "bachelor", "diploma")

    rank = None
    if re.search(r"\b(student|undergraduate)\b", current_role, re.IGNORECASE):
        rank = 0
    for level_rank, pattern in _TITLE_LEVELS:
        if rank is None and re.search(pattern, current_role, re.IGNORECASE):
            rank = level_rank
    if rank is None:
        if years >= 8:
            rank = 4
        elif years >= 5:
            rank = 3
        elif years >= 2:
            rank = 2
        elif years >= 0.5 or (degree and not studying):
            rank = 1
        else:
            rank = 0 if studying or not degree else 1
    return {"level_rank": rank, "years": years, "degree": degree, "studying": studying,
            "has_cv": True, "skills": _candidate_skills(profile)}


def _candidate_skills(profile: Any) -> list[str]:
    """Profile skills plus skills found in the CV, de-duplicated case-insensitively."""
    found: dict[str, str] = {}
    cv = _value(profile, "cv") or {}
    for source in (_value(profile, "skills"), _value(cv, "skills")):
        if isinstance(source, str):
            source = [part for part in source.split(",")]
        for skill in source or []:
            name = _text(skill)
            if name:
                found.setdefault(name.casefold(), name)
    return list(found.values())


def candidate_context_text(candidate: Mapping[str, Any]) -> str:
    """Career facts appended to the Cross-Encoder query."""
    parts = []
    if candidate.get("level_rank") is not None:
        parts.append(f"Career level: {LEVELS[candidate['level_rank']]}")
    if candidate.get("years") is not None:
        parts.append(f"Professional experience: {candidate['years']:g} years")
    if candidate.get("degree"):
        status = " (in progress)" if candidate.get("studying") else ""
        parts.append(f"Highest qualification: {candidate['degree']}{status}")
    return "; ".join(parts)


def requirements_text(fit: Mapping[str, Any]) -> str:
    """Job requirements placed first in the Cross-Encoder passage (survives 512-token truncation)."""
    parts = []
    if fit.get("job_level"):
        parts.append(f"Seniority: {fit['job_level']}")
    if fit.get("required_years"):
        parts.append(f"Minimum experience: {fit['required_years']} years")
    if fit.get("required_degree"):
        parts.append(f"Required qualification: {fit['required_degree']}")
    return f"Requirements: {'; '.join(parts)}" if parts else ""


# ── Suitability ──────────────────────────────────────────────────────────────

def _level_factor(gap: int) -> float:
    if gap <= -2:
        return 0.6    # clearly over-qualified: possible, but not a strong match
    # Two levels up (e.g. Senior for an entry-level candidate) is a stretch.
    return {-1: 1.0, 0: 1.0, 1: 0.85, 2: 0.45, 3: 0.25}.get(gap, 0.15)


def assess(
    job: Any,
    candidate: Mapping[str, Any],
    skill_coverage: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    """Requirement fit in [0, 1] of one job for an analysed candidate, with reasons.

    ``skill_coverage`` is (job skills the candidate covers, job skills listed),
    from exact plus BGE-M3 semantic skill matching.  The returned ``factors``
    (skills, seniority, experience, qualification; None when unknown) feed the
    re-ranking score in models.reranking.
    """
    req = job_requirements(job)
    reasons: list[str] = []

    # A requirement is only checked when both sides are known.
    level = 1.0
    if req["level_rank"] is not None and candidate["level_rank"] is not None:
        gap = req["level_rank"] - candidate["level_rank"]
        level = _level_factor(gap)
        if gap >= 2:
            reasons.append(f"{LEVELS[req['level_rank']]} role; your profile reads as {LEVELS[candidate['level_rank']]}")
        elif gap <= -2:
            reasons.append(f"{LEVELS[req['level_rank']]} role is below your {LEVELS[candidate['level_rank']]} level")

    experience = 1.0
    if req["min_years"] and candidate["years"] is not None:
        shortfall = req["min_years"] - candidate["years"]
        if shortfall > 0:
            experience = max(0.15, 1.0 - 0.18 * shortfall)
            reasons.append(f"Requires {req['min_years']}+ years of experience; your CV shows about {candidate['years']:g}")

    education = 1.0
    qualification_met = True   # False: the posting asks for a qualification the candidate has not completed
    if req["degree"] and candidate.get("has_cv", True):
        needed = _DEGREE_RANK[req["degree"]]
        # Studying counts as half a level short, unless the posting welcomes students.
        studying_short = candidate["studying"] and not req.get("accepts_in_progress")
        have = _DEGREE_RANK.get(candidate["degree"] or "", 0) - (0.5 if studying_short else 0)
        diff = needed - have
        if diff > 0:
            qualification_met = False
            education = 0.9 if diff <= 0.5 else 0.7 if diff <= 1 else 0.5
            label = {"diploma": "a diploma", "bachelor": "a bachelor's degree",
                     "master": "a master's degree", "phd": "a PhD"}[req["degree"]]
            reasons.append(f"Asks for {label}" + ("; yours is in progress" if candidate["studying"] and diff <= 0.5 else ""))

    skills = None
    if skill_coverage and skill_coverage[1]:
        covered, listed = skill_coverage
        # Soft factor: listed skills are often wish-lists, so a gap lowers the
        # score (to 0.6 at worst) rather than ruling the job out.
        skills = SKILL_FACTOR_FLOOR + (1.0 - SKILL_FACTOR_FLOOR) * (covered / listed)
        if covered / listed < 0.5:
            reasons.append(f"You match {covered} of the {listed} skills this job lists")

    # Evidence check: a fit is only claimed on what the posting shows.
    warnings: list[str] = []
    if not req["has_description"]:
        warnings.append("This job was collected without its description, so its experience, "
                        "qualification and other requirements could not be checked")
    if skills is None:
        warnings.append("No skills were extracted for this job, so skill fit could not be checked")

    score = round(min(level, experience) * education * (skills if skills is not None else 1.0), 3)
    fit = "strong" if score >= STRONG_FIT else "partial" if score >= STRETCH_BELOW else "stretch"
    known = lambda value, checked: round(value, 3) if checked else None  # noqa: E731
    return {
        "suitability": score,
        "fit": fit,
        "factors": {
            "skills": known(skills or 0.0, skills is not None),
            "seniority": known(level, req["level_rank"] is not None and candidate["level_rank"] is not None),
            "experience": known(experience, bool(req["min_years"]) and candidate["years"] is not None),
            "qualification": known(education, bool(req["degree"]) and candidate.get("has_cv", True)),
        },
        "job_level": LEVELS[req["level_rank"]] if req["level_rank"] is not None else None,
        "required_years": req["min_years"],
        "required_degree": req["degree"],
        "reasons": reasons,
        # "limited": not enough job information to call it a strong or partial fit.
        "qualification_met": qualification_met,
        "evidence": "limited" if warnings else "sufficient",
        "evidence_warnings": warnings,
    }
