"""Target-role alignment between a candidate's target role and job titles.

Why this exists: the candidate's target role is one line in a long profile
text, so it barely moves the BGE-M3 profile vector (measured: switching
"Software Engineer" to "Data Analyst" changed it by 0.3%, cosine 0.9968) and
software jobs kept topping a Data Analyst's list.  Plain title similarity is
not enough either: "Data Engineer" scored 0.78 against "Data Analyst", above
"Data Analyst - Immediate vacancy (1)", and "Data Analyst" was the closest
title to "Cybersecurity Analyst" because the shared word dominates.

A role is therefore read as *occupation* (the head noun: analyst, engineer /
developer, scientist, manager, ...) plus *domain* (the words that qualify it:
data, cybersecurity, backend, ...), after removing seniority words, bracketed
text and noise such as "Immediate vacancy" or reference codes:

* the occupations must agree (Data Analyst != Data Engineer); a different
  occupation word only counts with an exact domain match (generic titles such
  as consultant / executive for analyst, engineer or administrator targets; a
  generic target such as "IT Support Specialist"; designer <-> engineer);
* management and teaching posts take priority over other occupation words;
* the domains must agree: every target-domain word present in the job's
  domain, or BGE-M3 similarity >= DOMAIN_MATCH (cyber security ~
  information security 0.80; data ~ cybersecurity 0.59);
* a general target domain (software, IT, ...) accepts any job of the same
  occupation that does not name a distinct specialty (data, QA, DevOps, ...);
* frontend and backend are distinct roles even though their words look alike.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Optional

# Measured on the live titles: 0.75 let "Software Engineer - Application &
# Software" (0.76) match "Mobile App Developer"; real matches sit at
# 0.78-0.81 (Gen AI ~ Generative AI, Information Security ~ Cyber Security).
DOMAIN_MATCH = 0.78
# Target occupations a generic title (consultant, specialist, executive, ...) may fill.
_GENERIC_COMPATIBLE = {"analyst", "build", "admin"}

_HEADS = {
    "engineer": "build", "engineers": "build", "engineering": "build", "developer": "build",
    "developers": "build", "development": "build", "programmer": "build", "programmers": "build",
    "sde": "build", "analyst": "analyst", "analysts": "analyst", "scientist": "scientist",
    "scientists": "scientist", "administrator": "admin", "administrators": "admin", "admin": "admin",
    "dba": "admin", "architect": "architect", "architects": "architect", "designer": "designer",
    "designers": "designer", "tester": "tester", "testers": "tester", "lecturer": "lecturer",
    "lecturers": "lecturer", "consultant": "generic", "consultants": "generic", "specialist": "generic",
    "specialists": "generic", "executive": "generic", "executives": "generic", "officer": "generic",
    "officers": "generic", "professional": "generic", "coordinator": "generic",
}
# Management outranks any other occupation word in a title ("Manager - Software Engineering").
_MANAGEMENT = {"manager", "managers", "director", "directors", "head"}
_IGNORED = {
    "senior", "sr", "junior", "jr", "lead", "principal", "associate", "assistant", "intern", "internship",
    "trainee", "chief", "staff", "mid", "level", "entry", "graduate", "i", "ii", "iii", "iv",
    "of", "the", "a", "an", "and", "for", "in", "to", "with", "at", "or",
}
_NOISE = re.compile(
    r"immediate|vacanc|urgent|\bref\w*\d|remote|hybrid|onsite|on-site|colombo|sri lanka|jaffna|galle|kandy|"
    r"\bwfh\b|contract|\bmonths?\b|\(\d+\)|\bec-\d+|\bigt\d",
    re.IGNORECASE,
)
_SYNONYMS = (
    (r"\bcyber[\s-]+security\b", "cybersecurity"),
    (r"\bartificial[\s-]+intelligence\b", "ai"),
    (r"\bgen[\s-]*ai\b", "generative ai"),
    (r"\bmachine[\s-]+learning\b", "ml"),
    (r"\bback[\s-]+end\b", "backend"),
    (r"\bfront[\s-]+end\b", "frontend"),
    (r"\bfull[\s-]*stack\b", "fullstack"),
    (r"\bquality[\s-]+assurance\b", "qa"),
    (r"\binformation[\s-]+technology\b", "it"),
    (r"\bbusiness[\s-]+intelligence\b", "bi"),
)
_GENERAL_DOMAINS = {"software", "it", "application", "applications", "system", "systems", "technology"}
_SPECIALTIES = {
    "data", "database", "qa", "test", "testing", "automation", "devops", "cloud", "security",
    "cybersecurity", "network", "networking", "ml", "ai", "erp", "salesforce", "servicenow", "sap",
    "support", "infrastructure", "firmware", "integration", "bi", "reliability",
}


def parse_role(title: Any) -> tuple[Optional[str], str]:
    """(occupation class, domain words) of a role or job title."""
    text = " ".join(str(title or "").split()).lower().replace("&", " and ")
    for pattern, replacement in _SYNONYMS:
        text = re.sub(pattern, replacement, text)
    text = re.sub(r"\([^)]*\)", " ", text)
    segments = [s for s in re.split(r"\s[-–—|]\s|\||/|,|:|–|—", text) if s.strip() and not _NOISE.search(s)]
    tokens = [w.strip(".") for s in segments for w in re.findall(r"[a-z][a-z.+#]*", s)]
    tokens = [w for w in tokens if w]

    head, head_at = None, None
    if any(w in _MANAGEMENT for w in tokens):
        head = "manager"
        head_at = {i for i, w in enumerate(tokens) if w in _MANAGEMENT}
    elif any(_HEADS.get(w) == "lecturer" for w in tokens):
        # "Visiting Lecturers - IT | Software Engineering" is a teaching post.
        head = "lecturer"
        head_at = {i for i, w in enumerate(tokens) if _HEADS.get(w) == "lecturer"}
    else:
        for i, word in enumerate(tokens):
            kind = _HEADS.get(word)
            # A specific occupation wins over a generic one ("IT Executive - Software Developer").
            if kind and (kind != "generic" or head in (None, "generic")):
                head, head_at = kind, {i}
    domain = [
        w for i, w in enumerate(tokens)
        if i not in (head_at or set()) and w not in _IGNORED and w not in _HEADS and w not in _MANAGEMENT
    ]
    return head, " ".join(dict.fromkeys(domain))


def _contrary(target_domain: set[str], job_domain: set[str]) -> bool:
    """Frontend vs backend are different roles (full-stack covers both)."""
    if "fullstack" in job_domain or "fullstack" in target_domain:
        return False
    return ("frontend" in target_domain and "backend" in job_domain) or (
        "backend" in target_domain and "frontend" in job_domain
    )


def role_scores(target_role: str, titles: Sequence[str], domain_vectors: Any) -> list[Optional[float]]:
    """Alignment of each title with the target role: a score in [DOMAIN_MATCH, 1] or None.

    ``domain_vectors(strings) -> {string: normalized vector}`` embeds domain
    phrases (BGE-M3, cached).  Returns all None when the target role names no
    recognisable occupation, meaning role alignment cannot be applied.
    """
    target_head, target_domain = parse_role(target_role)
    if target_head is None or (target_head == "generic" and not target_domain):
        return [None] * len(titles)
    parsed = [parse_role(title) for title in titles]
    wanted = set(target_domain.split())
    need_vectors = {target_domain} | {d for h, d in parsed if d} if target_domain else set()
    vectors = domain_vectors(sorted(need_vectors)) if need_vectors else {}

    scores: list[Optional[float]] = []
    for head, domain in parsed:
        words = set(domain.split())
        same_occupation = head == target_head
        exact_domain = bool(wanted) and wanted <= words
        if head is None or _contrary(wanted, words):
            scores.append(0.0)
            continue
        if not same_occupation:
            # Different occupation words can still be the same role, but only
            # with an exact domain match:
            #  * generic titles ("Consultant - Cyber Security") for analyst,
            #    engineer/developer or administrator targets;
            #  * a generic target ("IT Support Specialist") for any job except
            #    management or teaching posts;
            #  * designer <-> engineer ("UI/UX Designer" ~ "UI/UX Engineer").
            compatible = (
                # ...not on a general word alone ("Executive - IT Systems" is not a Systems Analyst)
                (head == "generic" and target_head in _GENERIC_COMPATIBLE and target_domain not in _GENERAL_DOMAINS)
                or (target_head == "generic" and head not in ("manager", "lecturer"))
                or {head, target_head} == {"designer", "build"}
            )
            if not (compatible and exact_domain):
                scores.append(0.0)
                continue
            scores.append(1.0)
            continue
        if not wanted:
            scores.append(1.0 if same_occupation else 0.0)
        elif target_domain in _GENERAL_DOMAINS:
            # Checked before word containment: "AI/ML Software Engineer" contains
            # "software" but is a specialty role, not a general software one.
            scores.append(0.0 if words & _SPECIALTIES else 1.0)
        elif exact_domain:
            scores.append(1.0)
        elif domain and target_domain in vectors and domain in vectors:
            similarity = sum(a * b for a, b in zip(vectors[target_domain], vectors[domain]))
            scores.append(round(float(similarity), 3))
        else:
            scores.append(0.0)
    return scores
