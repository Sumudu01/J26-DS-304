"""Source-backed educational relationships for skill-gap graph inference.

These relationships describe evidence from the cited courses/tutorials,
not universal requirements for IT or data-science jobs.
"""

from app.components.skill_gap.graph_inference_service import (
    PREREQUISITE_FOR,
    RECOMMENDED_PRIOR_KNOWLEDGE,
    EvidenceSource,
    SkillRelationship,
)

_BERKELEY_CS189_SCOPE = (
    "Required enrollment prerequisite for UC Berkeley CS 189; educational "
    "course scope only, not a universal job requirement."
)
_NEXTJS_TUTORIAL_SCOPE = (
    "Required prior knowledge stated by the official Next.js React Foundations "
    "tutorial; tutorial scope only, not a universal job requirement."
)
_GOOGLE_MLCC_SCOPE = (
    "Recommended preparation for Google's Machine Learning Crash Course only; "
    "not a universal data science, machine learning, or AI engineering job requirement."
)
_PYTORCH_TUTORIAL_SCOPE = (
    "The official PyTorch Learn the Basics tutorial assumes this background; "
    "tutorial scope only, not a universal job requirement."
)
_SCIKIT_LEARN_GUIDE_SCOPE = (
    "The official scikit-learn Getting Started guide assumes this background; "
    "guide scope only, not a universal job requirement."
)


def _course_evidence(
    source_name: str,
    source_url: str,
    evidence_scope: str,
) -> tuple[EvidenceSource, ...]:
    return (
        EvidenceSource(
            source_type="official_educational_source",
            source_name=source_name,
            verified=True,
            note=evidence_scope,
            source_url=source_url,
            evidence_scope=evidence_scope,
            requirement_level="required",
        ),
    )


def _recommended_evidence(
    source_name: str,
    source_url: str,
    evidence_statement: str,
    learning_context: str,
) -> tuple[EvidenceSource, ...]:
    return (
        EvidenceSource(
            source_type="official_educational_source",
            source_name=source_name,
            verified=True,
            note=evidence_statement,
            source_url=source_url,
            evidence_scope=learning_context,
            requirement_level="recommended",
        ),
    )


VERIFIED_SKILL_RELATIONSHIPS = (
    SkillRelationship(
        "Multivariable Calculus",
        "Machine Learning",
        PREREQUISITE_FOR,
        _course_evidence(
            "UC Berkeley CS 189 course prerequisites and MATH 53 course description",
            "https://www2.eecs.berkeley.edu/Courses/CS189/",
            _BERKELEY_CS189_SCOPE
            + " CS 189 requires MATH 53; Berkeley MATH 53 covers partial derivatives, "
            "multiple integrals, and vector calculus.",
        )
        + _course_evidence(
            "UC Berkeley MATH 53 course description",
            "https://classes.berkeley.edu/content/2026-fall-math-53-001-lec-001",
            _BERKELEY_CS189_SCOPE
            + " The course description lists partial derivatives, multiple integrals, "
            "and vector calculus.",
        ),
    ),
    SkillRelationship(
        "Linear Algebra",
        "Machine Learning",
        PREREQUISITE_FOR,
        _course_evidence(
            "UC Berkeley CS 189 course prerequisites",
            "https://www2.eecs.berkeley.edu/Courses/CS189/",
            _BERKELEY_CS189_SCOPE
            + " CS 189 lists MATH 54 as a prerequisite; the relationship uses Linear "
            "Algebra as the skill-level label for that course prerequisite.",
        )
        + _course_evidence(
            "UC Berkeley MATH 54 course listing",
            "https://classes.berkeley.edu/content/2026-fall-math-54-001-lec-001",
            _BERKELEY_CS189_SCOPE
            + " Identifies MATH 54, which CS 189 requires. This edge is based on "
            "the course requirement and the standard subject label, not a job posting.",
        ),
    ),
    SkillRelationship(
        "Probability",
        "Machine Learning",
        PREREQUISITE_FOR,
        _course_evidence(
            "UC Berkeley CS 189 prerequisites and CS 70 course description",
            "https://www2.eecs.berkeley.edu/Courses/CS189/",
            _BERKELEY_CS189_SCOPE
            + " CS 189 requires CS 70; Berkeley CS 70 explicitly covers probability, "
            "random variables, and Bayesian inference.",
        )
        + _course_evidence(
            "UC Berkeley CS 70 course description",
            "https://www2.eecs.berkeley.edu/Courses/CS70/",
            _BERKELEY_CS189_SCOPE
            + " CS 70, a prerequisite to CS 189, explicitly includes probability and "
            "random variables.",
        ),
    ),
    SkillRelationship(
        "Programming Fundamentals",
        "Data Structures And Algorithms",
        PREREQUISITE_FOR,
        _course_evidence(
            "UC Berkeley CS 61B course description and prerequisites",
            "https://www2.eecs.berkeley.edu/Courses/CS61B/",
            "CS 61B covers data structures and algorithms and requires prior CS 61A, "
            "CS 88, or ENGIN 7; this edge summarizes that course-level programming "
            "preparation and is not a universal job requirement.",
        ),
    ),
    SkillRelationship(
        "HTML",
        "Next.js",
        PREREQUISITE_FOR,
        _course_evidence(
            "Next.js React Foundations prerequisite knowledge",
            "https://nextjs.org/learn/react-foundations",
            _NEXTJS_TUTORIAL_SCOPE + " The tutorial assumes knowledge of HTML.",
        ),
    ),
    SkillRelationship(
        "CSS",
        "Next.js",
        PREREQUISITE_FOR,
        _course_evidence(
            "Next.js React Foundations prerequisite knowledge",
            "https://nextjs.org/learn/react-foundations",
            _NEXTJS_TUTORIAL_SCOPE + " The tutorial assumes knowledge of CSS.",
        ),
    ),
    SkillRelationship(
        "JavaScript",
        "Next.js",
        PREREQUISITE_FOR,
        _course_evidence(
            "Next.js React Foundations prerequisite knowledge",
            "https://nextjs.org/learn/react-foundations",
            _NEXTJS_TUTORIAL_SCOPE
            + " The tutorial assumes knowledge of JavaScript and builds from a "
            "JavaScript application.",
        ),
    ),
    SkillRelationship(
        "Python",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google recommends programming experience, ideally in Python, for the "
            "course's programming exercises.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "Algebra",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google recommends comfort with variables, linear equations, graphs of "
            "functions, histograms, and statistical means.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "Linear Algebra",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google lists linear algebra as prerequisite background for understanding "
            "the course material.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "Statistics",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google lists statistics as prerequisite background for understanding "
            "the course material.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "NumPy",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google recommends completing its NumPy tutorial before the course for "
            "learners new to NumPy.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "Pandas",
        "Machine Learning",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "Google Machine Learning Crash Course prerequisites and prework",
            "https://developers.google.com/machine-learning/crash-course/prereqs-and-prework",
            "Google recommends completing its pandas tutorial before the course for "
            "learners new to pandas.",
            _GOOGLE_MLCC_SCOPE,
        ),
    ),
    SkillRelationship(
        "Python",
        "PyTorch",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "PyTorch Learn the Basics",
            "https://docs.pytorch.org/tutorials/beginner/basics/intro.html",
            "The tutorial states that it assumes basic familiarity with Python.",
            _PYTORCH_TUTORIAL_SCOPE,
        ),
    ),
    SkillRelationship(
        "Deep Learning",
        "PyTorch",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "PyTorch Learn the Basics",
            "https://docs.pytorch.org/tutorials/beginner/basics/intro.html",
            "The tutorial states that it assumes familiarity with deep learning concepts.",
            _PYTORCH_TUTORIAL_SCOPE,
        ),
    ),
    SkillRelationship(
        "Machine Learning Practices",
        "scikit-learn",
        RECOMMENDED_PRIOR_KNOWLEDGE,
        _recommended_evidence(
            "scikit-learn Getting Started",
            "https://scikit-learn.org/stable/getting_started.html",
            "The guide states that it assumes basic working knowledge of machine "
            "learning practices such as model fitting, predicting, and cross-validation.",
            _SCIKIT_LEARN_GUIDE_SCOPE,
        ),
    ),
)
