import json
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.components.skill_gap.candidate_collection_service import (
	collect_run,
	create_collection_run,
	get_run_response,
)
from app.components.skill_gap.graph_inference_service import (
	PREREQUISITE_FOR,
	RECOMMENDED_PRIOR_KNOWLEDGE,
	infer_hidden_skill_gaps,
)
from app.components.skill_gap.models import CandidateCollectionRun, CandidateProfile
from app.components.skill_gap.normalization import get_job_posting_skills, normalize_skills
from app.components.skill_gap.schemas import (
	CandidateCollectionRequest,
	CandidateCollectionRunResponse,
	CandidateListResponse,
	CandidateProfileDeleteRequest,
	CandidateSkillsUpdateRequest,
	SkillGapAnalysisRequest,
	SkillGapAnalysisResponse,
	SemanticSkillGapAnalysisResponse,
)
from app.models.job_posting import JobPosting
from app.models.user import User
from app.components.skill_gap.semantic_matching_service import DEFAULT_SIMILARITY_THRESHOLD, match_skills

router = APIRouter(prefix="/skill-gap", tags=["Skill Gap Candidate Collection"])

_ROLE_LEVEL_TOKENS = {
	"associate", "entry", "intern", "junior", "lead", "mid", "principal",
	"senior", "staff",
}
_ROLE_TOKEN_GROUPS = {
	"developer": "software_developer",
	"engineer": "software_developer",
	"engineering": "software_developer",
	"programmer": "software_developer",
}
_ROLE_TITLE_ALIASES = {
	"frontend": ("frontend", "front-end", "front end"),
	"backend": ("backend", "back-end", "back end"),
	"fullstack": ("fullstack", "full-stack", "full stack"),
}
_FRONTEND_SKILL_KEYS = {
	"javascript", "typescript", "html", "css", "html/css", "react", "next.js",
	"vue", "angular", "svelte",
}
_FRONTEND_FRAMEWORK_TITLE_KEYS = {"react", "next.js", "vue", "angular", "svelte"}
_FRONTEND_EXCLUDED_ROLE_PATTERN = re.compile(
	r"\b(?:devops|database|data engineer|data scientist|react native|back[\s-]?end|qa|quality assurance|tester|"
	r"mobile|android|ios|security|network)\b",
	re.IGNORECASE,
)
_FRONTEND_NON_TARGET_PREFIX_PATTERN = re.compile(
	r"\b(?:ai|artificial intelligence|machine learning|data science|data scientist)\b",
	re.IGNORECASE,
)
_FRONTEND_CONTEXT_PATTERN = re.compile(
	r"\b(?:front[\s-]?end|client[\s-]?side|user interface|web interface|"
	r"web application|ui development)\b",
	re.IGNORECASE,
)
_FRONTEND_TITLE_ROLE_PATTERN = re.compile(
	r"\b(?:developer|engineer|scientist|analyst|administrator|architect|"
	r"specialist|technician|tester|lead)\b",
	re.IGNORECASE,
)
_FRONTEND_TITLE_SEARCH_TERMS = (
	"frontend", "front-end", "front end", "react", "next", "vue", "angular",
	"svelte", "fullstack", "full-stack", "full stack", "software", "web",
)


def _require_seeker(user: User) -> None:
	if user.role != "seeker":
		raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Seeker access is required.")


def _role_title_tokens(value: str) -> set[str]:
	normalized = value.casefold()
	normalized = re.sub(r"\bartificial intelligence\b", "ai", normalized)
	for canonical, aliases in _ROLE_TITLE_ALIASES.items():
		for alias in aliases:
			if alias != canonical:
				normalized = re.sub(rf"\b{re.escape(alias)}\b", canonical, normalized)
	tokens = re.findall(r"[a-z0-9+#.]+", normalized)
	return {
		_ROLE_TOKEN_GROUPS.get(token, token)
		for token in tokens
		if token not in _ROLE_LEVEL_TOKENS and len(token) > 1
	}


def _role_title_matches(title: str, role: str) -> bool:
	required_tokens = _role_title_tokens(role)
	return bool(required_tokens) and required_tokens.issubset(_role_title_tokens(title))


def _frontend_skill_keys(skills: list[str]) -> set[str]:
	keys = {skill.casefold() for skill in skills}
	if "html/css" in keys:
		keys.update(("html", "css"))
	return keys & _FRONTEND_SKILL_KEYS


def _is_frontend_role(role: str) -> bool:
	return "frontend" in _role_title_tokens(role)


def _frontend_title_relevance_reason(
	title: str,
	skills: list[str],
	description: str,
) -> Optional[str]:
	title_tokens = _role_title_tokens(title)
	if _FRONTEND_EXCLUDED_ROLE_PATTERN.search(title):
		return None
	role_match = _FRONTEND_TITLE_ROLE_PATTERN.search(title)
	title_prefix = title[:role_match.start()] if role_match else title
	if _FRONTEND_NON_TARGET_PREFIX_PATTERN.search(title_prefix):
		return None

	explicit_frontend_role = re.search(
		r"\bfront[\s-]?end\b.{0,40}\b(?:developer|engineer)\b",
		title,
		re.IGNORECASE,
	)
	if explicit_frontend_role:
		return "explicit_frontend_title"

	framework_title = bool(_FRONTEND_FRAMEWORK_TITLE_KEYS & title_tokens)
	if framework_title and re.search(r"\b(?:developer|engineer)\b", title, re.IGNORECASE):
		return "framework_specific_title"

	frontend_evidence = _frontend_skill_keys(skills)
	if "fullstack" in title_tokens:
		has_frontend_context = bool(_FRONTEND_CONTEXT_PATTERN.search(description))
		has_frontend_stack = (
			len(frontend_evidence) >= 3
			and bool(frontend_evidence & _FRONTEND_FRAMEWORK_TITLE_KEYS)
		)
		if _FRONTEND_NON_TARGET_PREFIX_PATTERN.search(title):
			return None
		if has_frontend_stack:
			return "full_stack_frontend_skill_evidence"
		if has_frontend_context and len(frontend_evidence) >= 2:
			return "full_stack_frontend_description_and_skills"
		return None
	if "web" in title_tokens and re.search(r"\bdeveloper\b", title, re.IGNORECASE):
		if (
			len(frontend_evidence) >= 2
			and not _FRONTEND_NON_TARGET_PREFIX_PATTERN.search(title)
			and _FRONTEND_CONTEXT_PATTERN.search(description)
		):
			return "web_developer_frontend_description_and_skills"
		return None
	if "software_developer" in title_tokens:
		if (
			len(frontend_evidence) >= 2
			and not _FRONTEND_NON_TARGET_PREFIX_PATTERN.search(title)
			and _FRONTEND_CONTEXT_PATTERN.search(description)
		):
			return "software_engineer_frontend_description_and_skills"
	return None


def _role_title_search_terms(role: str) -> set[str]:
	if _is_frontend_role(role):
		return set(_FRONTEND_TITLE_SEARCH_TERMS)
	tokens = _role_title_tokens(role)
	terms = {role.strip()}
	terms.update(tokens)
	if "ai" in tokens:
		terms.add("artificial intelligence")
	if "artificial" in tokens and "intelligence" in tokens:
		terms.add("ai")
	return {term for term in terms if term}


def _job_skills_for_role(db: Session, role: str) -> dict[str, Any]:
	role_tokens = _role_title_tokens(role)
	search_terms = _role_title_search_terms(role)
	frontend_role = _is_frontend_role(role)
	if not role_tokens or not search_terms:
		return {
			"postings": [],
			"skills": [],
			"skill_frequencies": [],
			"job_ids": [],
			"contributing_postings": [],
		}
	candidates = db.query(JobPosting).filter(
		or_(*(JobPosting.title.ilike(f"%{term}%") for term in search_terms))
	).order_by(JobPosting.id).all()

	from app.components.forecasting.agents.nlp_extraction_agent import NLPExtractionAgent

	relevant_postings = []
	posting_skills: dict[int, tuple[list[str], dict[str, set[str]], str]] = {}
	for posting in candidates:
		processed_skills = normalize_skills(
			get_job_posting_skills(None, posting.skills_processed)
		)
		if processed_skills:
			stored_skills = processed_skills
			stored_skill_source = "skills_processed"
		else:
			stored_skills = normalize_skills(
				get_job_posting_skills(posting.skills_extracted, None)
			)
			stored_skill_source = "skills_extracted"
		skill_sources: dict[str, set[str]] = {}
		if stored_skills:
			for skill in stored_skills:
				skill_sources.setdefault(skill.casefold(), set()).add(stored_skill_source)
		title_matches = _role_title_matches(posting.title, role) if not frontend_role else False
		relevance_reason = "target_role_title_match" if title_matches else None
		title_tokens = _role_title_tokens(posting.title)
		frontend_probe_candidate = (
			frontend_role
			and (
				title_matches
				or "frontend" in title_tokens
				or bool(_FRONTEND_FRAMEWORK_TITLE_KEYS & title_tokens)
				or "fullstack" in title_tokens
				or "web" in title_tokens
				or "software_developer" in title_tokens
			)
		)
		if not stored_skills and (title_matches or frontend_probe_candidate):
			extraction = NLPExtractionAgent.extract_skills_from_text(
				posting.description_raw or "",
				posting.title,
			)
			stored_skills = normalize_skills(extraction.get("skills", []))
			if stored_skills:
				skill_sources = {
					skill.casefold(): {"title_description_nlp_inference"}
					for skill in stored_skills
				}

		description = posting.description_raw or ""
		if frontend_role:
			relevance_reason = _frontend_title_relevance_reason(
				posting.title,
				stored_skills,
				description,
			)
			title_matches = relevance_reason is not None
		if title_matches:
			relevant_postings.append(posting)
			posting_skills[posting.id] = (
				stored_skills,
				skill_sources,
				relevance_reason or "target_role_title_match",
			)

	target_skill_counts: Counter[str] = Counter()
	target_skill_names: dict[str, str] = {}
	target_skill_sources: dict[str, set[str]] = {}
	for posting in relevant_postings:
		skills, sources_by_skill, _ = posting_skills[posting.id]
		expanded_skills = []
		for skill in skills:
			if skill.casefold() == "html/css":
				sources = sources_by_skill.get(skill.casefold(), set())
				expanded_skills.extend((("HTML", sources), ("CSS", sources)))
			else:
				expanded_skills.append((skill, sources_by_skill.get(skill.casefold(), set())))
		seen_posting_skill_keys = set()
		for skill, skill_sources in expanded_skills:
			key = skill.casefold()
			if key in seen_posting_skill_keys:
				target_skill_sources.setdefault(key, set()).update(skill_sources)
				continue
			seen_posting_skill_keys.add(key)
			target_skill_names.setdefault(key, skill)
			target_skill_counts[key] += 1
			target_skill_sources.setdefault(key, set()).update(skill_sources)

	skill_keys = sorted(
		target_skill_counts,
		key=lambda key: -target_skill_counts[key],
	)
	contributing_postings = []
	for posting in relevant_postings:
		skills, sources_by_skill, relevance_reason = posting_skills[posting.id]
		contributed_skill_names = []
		for skill in skills:
			if skill.casefold() == "html/css":
				contributed_skill_names.extend(("HTML", "CSS"))
			else:
				contributed_skill_names.append(skill)
		unique_contributed_skills: dict[str, str] = {}
		for skill in contributed_skill_names:
			unique_contributed_skills.setdefault(skill.casefold(), skill)
		contributing_postings.append({
			"job_id": posting.job_id,
			"title": posting.title,
			"search_keyword": posting.search_keyword,
			"relevance_reason": relevance_reason,
			"contributed_skills": list(unique_contributed_skills.values()),
			"evidence_sources": sorted({
				source
				for skill_sources in sources_by_skill.values()
				for source in skill_sources
			}),
		})
	percentage_by_skill = {
		key: round(target_skill_counts[key] / len(relevant_postings) * 100)
		if relevant_postings else 0
		for key in skill_keys
	}
	common_skill_keys = {
		key for key in skill_keys
		if (
			target_skill_counts[key] >= 2
			and target_skill_counts[key] * 2 >= len(relevant_postings)
		)
	}
	return {
		"postings": relevant_postings,
		"skills": [target_skill_names[key] for key in skill_keys if key in common_skill_keys],
		"job_ids": [posting.job_id for posting in relevant_postings],
		"contributing_postings": contributing_postings,
		"skill_frequencies": [
			{
				"skill": target_skill_names[key],
				"posting_count": target_skill_counts[key],
				"posting_percentage": percentage_by_skill[key],
				"requirement_level": "common" if key in common_skill_keys else "occasional",
				"job_ids": [
					posting.job_id
					for posting in relevant_postings
					if any(
						skill.casefold() == key
						or (skill.casefold() == "html/css" and key in {"html", "css"})
						for skill in posting_skills[posting.id][0]
					)
				],
				"evidence_sources": sorted(target_skill_sources.get(key, set())),
			}
			for key in skill_keys
		],
	}


def _candidate_skills_for_analysis(
	db: Session,
	user: User,
	request_skills: list[str],
) -> list[str]:
	candidate_skills = user.get_skills_list()
	profiles = db.query(CandidateProfile.skills_json).filter(
		CandidateProfile.owner_user_id == user.id,
	).all()
	for row in profiles:
		try:
			stored_skills = json.loads(row.skills_json or "[]")
		except (TypeError, ValueError):
			continue
		if isinstance(stored_skills, list):
			candidate_skills.extend(stored_skills)
	candidate_skills.extend(request_skills)
	return normalize_skills(candidate_skills)


@router.post("", response_model=SkillGapAnalysisResponse, summary="Analyze a seeker's skill gap")
def analyze_skill_gap(
	payload: SkillGapAnalysisRequest,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict[str, Any]:
	_require_seeker(user)
	role = payload.target_role.strip()
	requirements = _job_skills_for_role(db, role)
	target_skills = requirements["skills"]
	target_skill_names = {skill.casefold(): skill for skill in target_skills}
	target_keys = [skill.casefold() for skill in target_skills]

	normalized_profile_skills = _candidate_skills_for_analysis(db, user, payload.skills)
	profile_skill_names = {skill.casefold(): skill for skill in normalized_profile_skills}

	matching_keys = [key for key in target_keys if key in profile_skill_names]
	missing_keys = [key for key in target_keys if key not in profile_skill_names]
	matching_skills = [profile_skill_names[key] for key in matching_keys]
	missing_skills = [target_skill_names[key] for key in missing_keys]
	match_percentage = round(len(matching_keys) / len(target_keys) * 100) if target_keys else 0
	graph_inference = infer_hidden_skill_gaps(normalized_profile_skills, target_skills)
	def has_verified_evidence(relationship: dict[str, Any], requirement_level: str) -> bool:
		evidence_sources = relationship["evidence_sources"]
		return bool(evidence_sources) and all(
			evidence["verified"] is True
			and evidence["requirement_level"] == requirement_level
			and evidence["source_name"].strip()
			and evidence["note"].strip()
			and evidence["evidence_scope"].strip()
			and urlparse(evidence["source_url"]).scheme == "https"
			and urlparse(evidence["source_url"]).netloc
			for evidence in evidence_sources
		)

	eligible_relationships = [
		relationship
		for relationship in graph_inference["graph"]["relationships"]
		if relationship["relationship_type"] == PREREQUISITE_FOR
		and has_verified_evidence(relationship, "required")
	]
	eligible_recommendations = [
		relationship
		for relationship in graph_inference["graph"]["relationships"]
		if relationship["relationship_type"] == RECOMMENDED_PRIOR_KNOWLEDGE
		and has_verified_evidence(relationship, "recommended")
	]
	relevant_skill_ids = {
		f"skill:{skill.casefold()}"
		for skill in graph_inference["explicit_missing_skills"]
	}
	changed = True
	while changed:
		changed = False
		for relationship in eligible_relationships:
			if relationship["target"] in relevant_skill_ids and relationship["source"] not in relevant_skill_ids:
				relevant_skill_ids.add(relationship["source"])
				changed = True
	relevant_relationships = [
		relationship
		for relationship in eligible_relationships
		if relationship["target"] in relevant_skill_ids
	]
	relevant_recommendations = [
		relationship
		for relationship in eligible_recommendations
		if relationship["target"] in relevant_skill_ids
	]
	graph_skill_ids = relevant_skill_ids | {
		relationship["source"] for relationship in relevant_recommendations
	}
	eligible_relationship_keys = {
		(relationship["source"], relationship["target"])
		for relationship in relevant_relationships
	}

	def is_relevant_explanation(explanation: dict[str, Any]) -> bool:
		path = explanation["path"]
		return (
			explanation["explicit_missing_skill"] in graph_inference["explicit_missing_skills"]
			and len(path) > 1
			and all(
				(
					f"skill:{path[index].casefold()}",
					f"skill:{path[index + 1].casefold()}",
				) in eligible_relationship_keys
				for index in range(len(path) - 1)
			)
		)

	hidden_gaps = []
	for gap in graph_inference["hidden_gaps"]:
		explanations = [
			explanation
			for explanation in gap["explanations"]
			if is_relevant_explanation(explanation)
		]
		if explanations:
			hidden_gaps.append({**gap, "explanations": explanations})
	explanation_paths = [
		explanation
		for gap in hidden_gaps
		for explanation in gap["explanations"]
	]

	nodes = [
		{"id": "candidate", "name": "Your profile", "group": "candidate"},
		{"id": "target", "name": role, "group": "target"},
	]
	links = []
	for key in target_keys:
		node_id = f"skill:{key}"
		group = "matched_skill" if key in matching_keys else "missing_skill"
		nodes.append({"id": node_id, "name": target_skill_names[key], "group": group})
		links.append({"source": "target", "target": node_id})
		if key in matching_keys:
			links.append({"source": "candidate", "target": node_id})

	roadmap = []
	if missing_skills:
		midpoint = (len(missing_skills) + 1) // 2
		roadmap = [
			{"title": "Build core skills", "skills": missing_skills[:midpoint]},
		]
		if missing_skills[midpoint:]:
			roadmap.append({"title": "Apply and deepen skills", "skills": missing_skills[midpoint:]})

	return {
		"target_role": role,
		"relevant_postings_count": len(requirements["postings"]),
		"relevant_job_ids": requirements["job_ids"],
		"contributing_postings": requirements["contributing_postings"],
		"skill_frequencies": requirements["skill_frequencies"],
		"requirements_refreshed_at": datetime.now(timezone.utc).isoformat(),
		"requirements_message": (
			None
			if target_skills
			else (
				"Relevant postings were found, but no skills appeared in enough distinct postings to identify common requirements."
				if requirements["skill_frequencies"]
				else "No relevant job postings with usable skill information were found for this role."
			)
		),
		"match_percentage": match_percentage,
		"matching_skills": matching_skills,
		"missing_skills": missing_skills,
		"explicit_missing_skills": graph_inference["explicit_missing_skills"],
		"potential_hidden_prerequisite_gaps": hidden_gaps,
		"knowledge_graph": {
			"nodes": [
				node for node in graph_inference["graph"]["nodes"]
				if node["id"] in graph_skill_ids
			],
			"relationships": relevant_relationships + relevant_recommendations,
		},
		"explanation_paths": explanation_paths,
		"prerequisite_data_available": bool(eligible_relationships),
		"target_skills": target_skills,
		"graph_data": {"nodes": nodes, "links": links},
		"skill_roadmap": roadmap,
	}


@router.post(
	"/semantic-analysis",
	response_model=SemanticSkillGapAnalysisResponse,
	summary="Find exact and potential semantic skill matches for a seeker",
)
def analyze_semantic_skill_gap(
	payload: SkillGapAnalysisRequest,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict[str, Any]:
	_require_seeker(user)
	role = payload.target_role.strip()
	target_skills = _job_skills_for_role(db, role)["skills"]
	candidate_skills = _candidate_skills_for_analysis(db, user, payload.skills)
	result = match_skills(candidate_skills, target_skills)
	return {
		"target_role": role,
		"target_skills": target_skills,
		"similarity_threshold": DEFAULT_SIMILARITY_THRESHOLD,
		**result,
	}


@router.post(
	"/candidates/collect",
	response_model=CandidateCollectionRunResponse,
	status_code=status.HTTP_202_ACCEPTED,
	summary="Collect candidate details from public profiles",
)
def collect_candidates(
	payload: CandidateCollectionRequest,
	background_tasks: BackgroundTasks,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict:
	_require_seeker(user)
	run = create_collection_run(db, payload.profile_urls, user.id)
	background_tasks.add_task(collect_run, run.run_id, payload.profile_urls)
	return get_run_response(run)


@router.get(
	"/candidate-collections/{run_id}",
	response_model=CandidateCollectionRunResponse,
	summary="Get candidate collection status",
)
def get_candidate_collection_status(
	run_id: str,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict:
	_require_seeker(user)
	run = db.query(CandidateCollectionRun).filter(
		CandidateCollectionRun.run_id == run_id,
		CandidateCollectionRun.owner_user_id == user.id,
	).first()
	if not run:
		raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate collection run not found.")
	return get_run_response(run)


@router.get(
	"/candidates",
	response_model=CandidateListResponse,
	summary="List stored candidate profiles",
)
def list_candidates(
	query: str | None = Query(None, description="Search candidate name, headline, or skills"),
	limit: int = Query(50, ge=1, le=200),
	offset: int = Query(0, ge=0),
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict:
	_require_seeker(user)
	candidates_query = db.query(CandidateProfile).filter(CandidateProfile.owner_user_id == user.id)
	if query:
		term = f"%{query.strip()}%"
		candidates_query = candidates_query.filter(
			(CandidateProfile.full_name.ilike(term))
			| (CandidateProfile.headline.ilike(term))
			| (CandidateProfile.skills_json.ilike(term))
		)
	total = candidates_query.count()
	candidates = candidates_query.order_by(CandidateProfile.collected_at.desc()).offset(offset).limit(limit).all()
	return {"total": total, "items": [candidate.to_dict() for candidate in candidates]}


@router.delete(
	"/candidates/{profile_id}",
	summary="Delete one of the seeker's collected profiles",
)
def delete_candidate_profile(
	profile_id: int,
	payload: CandidateProfileDeleteRequest | None = None,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict[str, Any]:
	_require_seeker(user)
	profile = db.query(CandidateProfile).filter(
		CandidateProfile.id == profile_id,
		CandidateProfile.owner_user_id == user.id,
	).first()
	if not profile:
		raise HTTPException(
			status_code=status.HTTP_404_NOT_FOUND,
			detail="Collected profile not found.",
		)

	current_skills = normalize_skills(
		payload.skills if payload is not None else user.get_skills_list()
	)
	stored_sources = user.get_reviewed_skill_sources()
	manual_skills = normalize_skills(
		payload.manual_skills
		if payload is not None and payload.manual_skills is not None
		else stored_sources["manual_skills"]
	)
	legacy_skills = normalize_skills(
		payload.legacy_skills
		if payload is not None and payload.legacy_skills is not None
		else stored_sources["legacy_skills"]
	)

	db.delete(profile)
	if payload is not None or user.has_reviewed_skills():
		retained_profile_skills = []
		remaining_profiles = db.query(CandidateProfile.skills_json).filter(
			CandidateProfile.owner_user_id == user.id,
			CandidateProfile.id != profile_id,
		).all()
		for row in remaining_profiles:
			try:
				profile_skills = json.loads(row.skills_json or "[]")
			except (TypeError, ValueError):
				continue
			if isinstance(profile_skills, list):
				retained_profile_skills.extend(profile_skills)

		manual_keys = {skill.casefold() for skill in manual_skills}
		legacy_keys = {skill.casefold() for skill in legacy_skills}
		retained_keys = {
			skill.casefold() for skill in normalize_skills(retained_profile_skills)
		}
		skills_to_keep = [
			skill for skill in current_skills
			if skill.casefold() in manual_keys
			or skill.casefold() in legacy_keys
			or skill.casefold() in retained_keys
		]
		manual_skills = [
			skill for skill in skills_to_keep if skill.casefold() in manual_keys
		]
		legacy_skills = [
			skill for skill in skills_to_keep
			if skill.casefold() in legacy_keys and skill.casefold() not in manual_keys
		]
		user.set_reviewed_skills(
			skills_to_keep,
			manual_skills=manual_skills,
			legacy_skills=legacy_skills,
		)
		db.add(user)
	db.commit()
	return {
		"deleted": True,
		"skills": user.get_skills_list(),
		**user.get_reviewed_skill_sources(),
	}


@router.get(
	"/candidate-skills",
	summary="Get a seeker's reviewed skills and known origins",
)
def get_candidate_skills(
	user: User = Depends(get_current_user),
) -> dict[str, list[str]]:
	_require_seeker(user)
	return {
		"skills": user.get_skills_list(),
		**user.get_reviewed_skill_sources(),
	}


@router.put(
	"/candidate-skills",
	summary="Save a seeker's reviewed skill list",
)
def update_candidate_skills(
	payload: CandidateSkillsUpdateRequest,
	db: Session = Depends(get_db),
	user: User = Depends(get_current_user),
) -> dict[str, list[str]]:
	_require_seeker(user)
	normalized_skills = normalize_skills(payload.skills)
	existing_sources = user.get_reviewed_skill_sources()
	manual_skills = normalize_skills(
		payload.manual_skills
		if payload.manual_skills is not None
		else existing_sources["manual_skills"]
	)
	legacy_skills = normalize_skills(
		payload.legacy_skills
		if payload.legacy_skills is not None
		else existing_sources["legacy_skills"]
	)
	accepted_keys = {skill.casefold() for skill in normalized_skills}
	manual_skills = [
		skill for skill in manual_skills if skill.casefold() in accepted_keys
	]
	legacy_skills = [
		skill for skill in legacy_skills if skill.casefold() in accepted_keys
	]
	user.set_reviewed_skills(
		normalized_skills,
		manual_skills=manual_skills,
		legacy_skills=legacy_skills,
	)
	db.add(user)
	db.commit()
	db.refresh(user)
	return {
		"skills": user.get_skills_list(),
		**user.get_reviewed_skill_sources(),
	}
