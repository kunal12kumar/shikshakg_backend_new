"""Starter catalog data. Idempotent and additive: it only inserts rows that are missing, so
re-running it never overwrites changes made through the admin API.

Categories and exams mirror the current frontend (same slugs, so its /exams/{slug} pages line
up). Stages reflect each exam's usual structure. The full syllabus is only seeded for SSC CGL
Tier 1 as a worked example; the content team completes the rest through the admin API.
Everything here should be checked against the latest official notifications.
"""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.modules.catalog.models import (
    GENERAL_PRACTICE_EXAM_SLUG,
    BlueprintSection,
    Exam,
    ExamBlueprint,
    ExamCategory,
    ExamStage,
    ExamSyllabusTopic,
    Subject,
    Subtopic,
    Topic,
)

PRELIMS_MAINS = [("prelims", "Prelims"), ("mains", "Mains")]

# (slug, name, description, [(exam_slug, name, short_name, conducting_body, [(stage_slug, stage_name)])])
CATEGORIES: list[tuple[str, str, str, list[tuple[str, str, str, str, list[tuple[str, str]]]]]] = [
    (
        "upsc",
        "UPSC",
        "Civil Services Examination",
        [
            (
                "upsc",
                "UPSC Civil Services Examination",
                "UPSC CSE",
                "Union Public Service Commission",
                PRELIMS_MAINS,
            ),
        ],
    ),
    (
        "state-psc",
        "State PSC",
        "BPSC, UPPSC, JPSC, MPPSC",
        [
            (
                "bpsc",
                "BPSC Combined Competitive Examination",
                "BPSC",
                "Bihar Public Service Commission",
                [*PRELIMS_MAINS, ("written", "Written Examination")],
            ),
            (
                "uppsc",
                "UPPSC PCS Examination",
                "UPPSC",
                "Uttar Pradesh Public Service Commission",
                PRELIMS_MAINS,
            ),
            (
                "jpsc",
                "JPSC Civil Services Examination",
                "JPSC",
                "Jharkhand Public Service Commission",
                PRELIMS_MAINS,
            ),
            (
                "mppsc",
                "MPPSC State Service Examination",
                "MPPSC",
                "Madhya Pradesh Public Service Commission",
                PRELIMS_MAINS,
            ),
        ],
    ),
    (
        "ssc",
        "SSC",
        "CGL, CHSL, GD, MTS, CPO",
        [
            (
                "ssc-cgl",
                "SSC Combined Graduate Level",
                "SSC CGL",
                "Staff Selection Commission",
                [("tier-1", "Tier 1"), ("tier-2", "Tier 2")],
            ),
            (
                "ssc-chsl",
                "SSC Combined Higher Secondary Level",
                "SSC CHSL",
                "Staff Selection Commission",
                [("tier-1", "Tier 1"), ("tier-2", "Tier 2")],
            ),
            (
                "ssc-gd",
                "SSC General Duty Constable",
                "SSC GD",
                "Staff Selection Commission",
                [("cbe", "Computer Based Examination")],
            ),
            (
                "ssc-mts",
                "SSC Multi Tasking Staff",
                "SSC MTS",
                "Staff Selection Commission",
                [("cbe", "Computer Based Examination")],
            ),
            (
                "ssc-cpo",
                "SSC Central Police Organisation",
                "SSC CPO",
                "Staff Selection Commission",
                [("paper-1", "Paper 1"), ("paper-2", "Paper 2")],
            ),
        ],
    ),
    (
        "railway",
        "Railway",
        "RRB NTPC, Group D, RPF",
        [
            (
                "railway-ntpc",
                "RRB Non-Technical Popular Categories",
                "RRB NTPC",
                "Railway Recruitment Boards",
                [("cbt-1", "CBT 1"), ("cbt-2", "CBT 2")],
            ),
            (
                "railway-group-d",
                "RRB Group D",
                "RRB Group D",
                "Railway Recruitment Boards",
                [("cbt", "CBT")],
            ),
            (
                "rpf",
                "RPF Constable and Sub-Inspector",
                "RPF",
                "Railway Recruitment Boards",
                [("cbt", "CBT")],
            ),
        ],
    ),
    (
        "police",
        "Police",
        "Bihar, UP, Jharkhand Police",
        [
            (
                "bihar-police",
                "Bihar Police Constable",
                "Bihar Police",
                "Central Selection Board of Constable",
                [("written", "Written Examination")],
            ),
            (
                "up-police",
                "UP Police Constable",
                "UP Police",
                "UP Police Recruitment and Promotion Board",
                [("written", "Written Examination")],
            ),
            (
                "jharkhand-police",
                "Jharkhand Police Constable",
                "Jharkhand Police",
                "Jharkhand Staff Selection Commission",
                [("written", "Written Examination")],
            ),
            (
                "bihar-police-constable",
                "Bihar Police Constable (CSBC)",
                "Bihar Police Constable",
                "Central Selection Board of Constable",
                [("written", "Written Examination")],
            ),
            (
                "csbc",
                "CSBC Exams",
                "CSBC",
                "Central Selection Board of Constable",
                [("written", "Written Examination")],
            ),
            (
                "bihar-police-si",
                "Bihar Police Sub-Inspector",
                "Bihar Police SI",
                "Bihar Police Subordinate Services Commission",
                [("written", "Written Examination")],
            ),
            (
                "bihar-police-driver",
                "Bihar Police Driver Constable",
                "Bihar Police Driver",
                "Central Selection Board of Constable",
                [("written", "Written Examination")],
            ),
            (
                "bihar-prohibition-police",
                "Bihar Prohibition Constable",
                "Bihar Prohibition Police",
                "Central Selection Board of Constable",
                [("written", "Written Examination")],
            ),
            (
                "bihar-home-guard",
                "Bihar Home Guard",
                "Bihar Home Guard",
                "Bihar Home Guard Directorate",
                [("written", "Written Examination")],
            ),
        ],
    ),
    (
        "defence",
        "Defence",
        "NDA, CDS, CAPF, AFCAT",
        [
            (
                "nda",
                "National Defence Academy Examination",
                "NDA",
                "Union Public Service Commission",
                [("written", "Written Examination")],
            ),
            (
                "cds",
                "Combined Defence Services Examination",
                "CDS",
                "Union Public Service Commission",
                [("written", "Written Examination")],
            ),
            (
                "capf",
                "CAPF Assistant Commandant Examination",
                "CAPF AC",
                "Union Public Service Commission",
                [("written", "Written Examination")],
            ),
            (
                "afcat",
                "Air Force Common Admission Test",
                "AFCAT",
                "Indian Air Force",
                [("online", "Online Test")],
            ),
        ],
    ),
    (
        "banking",
        "Banking",
        "IBPS, SBI, RBI Exams",
        [
            (
                "ibps-po",
                "IBPS Probationary Officer",
                "IBPS PO",
                "Institute of Banking Personnel Selection",
                PRELIMS_MAINS,
            ),
            (
                "ibps-clerk",
                "IBPS Clerk",
                "IBPS Clerk",
                "Institute of Banking Personnel Selection",
                PRELIMS_MAINS,
            ),
            ("sbi-po", "SBI Probationary Officer", "SBI PO", "State Bank of India", PRELIMS_MAINS),
            (
                "rbi-grade-b",
                "RBI Grade B Officer",
                "RBI Grade B",
                "Reserve Bank of India",
                [("phase-1", "Phase 1"), ("phase-2", "Phase 2")],
            ),
        ],
    ),
    (
        "teaching",
        "Teaching",
        "CTET, STET, UPTET, Super TET",
        [
            (
                "ctet",
                "Central Teacher Eligibility Test",
                "CTET",
                "Central Board of Secondary Education",
                [("paper-1", "Paper 1"), ("paper-2", "Paper 2")],
            ),
            (
                "stet",
                "State Teacher Eligibility Test",
                "STET",
                "State examination boards",
                [("written", "Written Examination")],
            ),
            (
                "uptet",
                "UP Teacher Eligibility Test",
                "UPTET",
                "Uttar Pradesh Basic Education Board",
                [("paper-1", "Paper 1"), ("paper-2", "Paper 2")],
            ),
            (
                "super-tet",
                "UP Super TET",
                "Super TET",
                "Uttar Pradesh Basic Education Board",
                [("written", "Written Examination")],
            ),
        ],
    ),
    (
        "other",
        "Other Govt. Exams",
        "State-level and miscellaneous exams",
        [
            # One catalog exam per recruiting body (owner decision, Phase 2b): each BSSC
            # recruitment (Stenographer, Auditor, …) is a paper under this exam.
            (
                "bssc",
                "BSSC (Bihar SSC) Exams",
                "BSSC",
                "Bihar Staff Selection Commission",
                [("written", "Written Examination")],
            ),
            (
                "bihar-stet",
                "Bihar STET",
                "Bihar STET",
                "Bihar School Examination Board",
                [("written", "Written Examination")],
            ),
            (
                "bpsc-tre",
                "BPSC Teacher Recruitment Exam (TRE)",
                "BPSC TRE",
                "Bihar Public Service Commission",
                [("written", "Written Examination")],
            ),
            (
                "bihar-teacher",
                "Bihar Teacher Recruitment",
                "Bihar Teacher",
                "Bihar Government",
                [("written", "Written Examination")],
            ),
            (
                "drda",
                "DRDA Recruitment",
                "DRDA",
                "District Rural Development Agency, Bihar",
                [("written", "Written Examination")],
            ),
            (
                "bihar-forester",
                "Bihar Forester",
                "Bihar Forester",
                "Bihar Forest Department",
                [("written", "Written Examination")],
            ),
            (
                "bihar-ldc",
                "Bihar LDC",
                "Bihar LDC",
                "Bihar Government",
                [("written", "Written Examination")],
            ),
            (
                "patna-hc",
                "Patna High Court Recruitment",
                "Patna HC",
                "Patna High Court",
                [("written", "Written Examination")],
            ),
            # Holds questions whose source exam is unknown (importer fallback). Inactive, so it
            # is never offered to students; admins can re-home its questions later.
            (
                GENERAL_PRACTICE_EXAM_SLUG,
                "General Practice (exam not specified)",
                "General Practice",
                "Shikshag",
                [("written", "Written Examination")],
            ),
        ],
    ),
]

# subject slug → (name, [(topic slug, topic name, [(subtopic slug, subtopic name)])])
TAXONOMY: dict[str, tuple[str, list[tuple[str, str, list[tuple[str, str]]]]]] = {
    "quantitative-aptitude": (
        "Quantitative Aptitude",
        [
            ("number-system", "Number System", []),
            ("percentage", "Percentage", []),
            ("profit-and-loss", "Profit and Loss", []),
            ("ratio-and-proportion", "Ratio and Proportion", []),
            ("simple-and-compound-interest", "Simple and Compound Interest", []),
            ("time-and-work", "Time and Work", []),
            ("time-speed-distance", "Time, Speed and Distance", []),
            ("averages", "Averages", []),
            ("algebra", "Algebra", []),
            ("geometry", "Geometry", []),
            ("trigonometry", "Trigonometry", []),
            ("mensuration", "Mensuration", []),
            ("data-interpretation", "Data Interpretation", []),
        ],
    ),
    "reasoning": (
        "General Intelligence and Reasoning",
        [
            ("analogy", "Analogy", []),
            ("classification", "Classification", []),
            ("series", "Series", []),
            ("coding-decoding", "Coding-Decoding", []),
            ("blood-relations", "Blood Relations", []),
            ("direction-sense", "Direction Sense", []),
            ("syllogism", "Syllogism", []),
            ("venn-diagrams", "Venn Diagrams", []),
            ("non-verbal-reasoning", "Non-Verbal Reasoning", []),
        ],
    ),
    "english-language": (
        "English Language",
        [
            ("reading-comprehension", "Reading Comprehension", []),
            ("cloze-test", "Cloze Test", []),
            ("error-spotting", "Error Spotting", []),
            ("sentence-improvement", "Sentence Improvement", []),
            ("synonyms-antonyms", "Synonyms and Antonyms", []),
            ("idioms-and-phrases", "Idioms and Phrases", []),
            ("one-word-substitution", "One Word Substitution", []),
            ("voice-and-narration", "Voice and Narration", []),
        ],
    ),
    "history": (
        "History",
        [
            ("indus-valley-civilisation", "Indus Valley Civilisation", []),
            ("vedic-age", "Vedic Age", []),
            (
                "mauryan-empire",
                "Mauryan Empire",
                [
                    ("mauryan-administration", "Mauryan Administration"),
                    ("mauryan-capital", "Mauryan Capital"),
                    ("ashoka-and-dhamma", "Ashoka and Dhamma"),
                ],
            ),
            ("gupta-empire", "Gupta Empire", []),
            ("delhi-sultanate", "Delhi Sultanate", []),
            ("mughal-empire", "Mughal Empire", []),
            ("british-rule", "British Rule in India", []),
            ("freedom-struggle", "Indian Freedom Struggle", []),
        ],
    ),
    "polity": (
        "Indian Polity",
        [
            ("constitution-making", "Making of the Constitution", []),
            ("fundamental-rights", "Fundamental Rights", []),
            ("directive-principles", "Directive Principles of State Policy", []),
            ("parliament", "Parliament", []),
            ("president-and-executive", "President and Union Executive", []),
            ("judiciary", "Judiciary", []),
            ("local-government", "Local Government", []),
        ],
    ),
    "geography": (
        "Geography",
        [
            ("physical-geography", "Physical Geography", []),
            ("indian-geography", "Indian Geography", []),
            ("world-geography", "World Geography", []),
        ],
    ),
    "economics": (
        "Economics",
        [
            ("basic-economics", "Basic Economics", []),
            ("indian-economy", "Indian Economy", []),
            ("budget-and-banking", "Budget and Banking", []),
        ],
    ),
    "general-science": (
        "General Science",
        [
            ("physics", "Physics", []),
            ("chemistry", "Chemistry", []),
            ("biology", "Biology", []),
        ],
    ),
    "current-affairs": (
        "Current Affairs",
        [
            ("national-affairs", "National Affairs", []),
            ("international-affairs", "International Affairs", []),
            ("awards-and-sports", "Awards and Sports", []),
        ],
    ),
}

# SSC CGL Tier 1: 4 sections x 25 questions, 2 marks each, -0.5 for a wrong answer, 60 minutes.
SSC_CGL_TIER1_SECTIONS: list[tuple[str, str | None, list[str]]] = [
    ("General Intelligence and Reasoning", "reasoning", ["reasoning"]),
    (
        "General Awareness",
        None,
        ["history", "polity", "geography", "economics", "general-science", "current-affairs"],
    ),
    ("Quantitative Aptitude", "quantitative-aptitude", ["quantitative-aptitude"]),
    ("English Comprehension", "english-language", ["english-language"]),
]


@dataclass(slots=True)
class SeedReport:
    categories: int = 0
    exams: int = 0
    stages: int = 0
    subjects: int = 0
    topics: int = 0
    subtopics: int = 0
    syllabus_topics: int = 0
    blueprints: int = 0


async def _insert_missing(
    session: AsyncSession, model: type, values: dict[str, object], conflict: list[str]
) -> int:
    """Insert one row unless it exists; 1 if inserted, else 0. Counted with RETURNING, because
    rowcount is -1 for INSERT … ON CONFLICT through SQLAlchemy 2.1 + async psycopg."""
    inserted = await session.execute(
        insert(model)
        .values(id=uuid7(), **values)
        .on_conflict_do_nothing(index_elements=conflict)
        .returning(model.id)  # type: ignore[attr-defined]
    )
    return 1 if inserted.first() is not None else 0


async def seed_catalog(session_factory: async_sessionmaker[AsyncSession]) -> SeedReport:
    report = SeedReport()
    async with session_factory() as session, session.begin():
        for order, (cat_slug, cat_name, cat_description, exams) in enumerate(CATEGORIES):
            report.categories += await _insert_missing(
                session,
                ExamCategory,
                {
                    "slug": cat_slug,
                    "name": cat_name,
                    "description": cat_description,
                    "display_order": order,
                },
                ["slug"],
            )
            category_id = await session.scalar(
                select(ExamCategory.id).where(ExamCategory.slug == cat_slug)
            )
            for exam_order, (exam_slug, name, short_name, body, stages) in enumerate(exams):
                report.exams += await _insert_missing(
                    session,
                    Exam,
                    {
                        "category_id": category_id,
                        "slug": exam_slug,
                        "name": name,
                        "short_name": short_name,
                        "conducting_body": body,
                        "display_order": exam_order,
                        "is_active": exam_slug != GENERAL_PRACTICE_EXAM_SLUG,
                    },
                    ["slug"],
                )
                exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
                for sequence, (stage_slug, stage_name) in enumerate(stages, start=1):
                    report.stages += await _insert_missing(
                        session,
                        ExamStage,
                        {
                            "exam_id": exam_id,
                            "slug": stage_slug,
                            "name": stage_name,
                            "sequence": sequence,
                        },
                        ["exam_id", "slug"],
                    )

        for subject_slug, (subject_name, topics) in TAXONOMY.items():
            report.subjects += await _insert_missing(
                session, Subject, {"slug": subject_slug, "name": subject_name}, ["slug"]
            )
            subject_id = await session.scalar(
                select(Subject.id).where(Subject.slug == subject_slug)
            )
            for topic_slug, topic_name, subtopics in topics:
                report.topics += await _insert_missing(
                    session,
                    Topic,
                    {"subject_id": subject_id, "slug": topic_slug, "name": topic_name},
                    ["subject_id", "slug"],
                )
                topic_id = await session.scalar(
                    select(Topic.id).where(Topic.subject_id == subject_id, Topic.slug == topic_slug)
                )
                for sub_slug, sub_name in subtopics:
                    report.subtopics += await _insert_missing(
                        session,
                        Subtopic,
                        {"topic_id": topic_id, "slug": sub_slug, "name": sub_name},
                        ["topic_id", "slug"],
                    )

        report.syllabus_topics, report.blueprints = await _seed_ssc_cgl_tier1(session)
    return report


async def _seed_ssc_cgl_tier1(session: AsyncSession) -> tuple[int, int]:
    stage_id = await session.scalar(
        select(ExamStage.id)
        .join(Exam, Exam.id == ExamStage.exam_id)
        .where(Exam.slug == "ssc-cgl", ExamStage.slug == "tier-1")
    )
    subject_rows = dict((await session.execute(select(Subject.slug, Subject.id))).all())
    mapped = 0
    position = 0
    for _, _, subject_slugs in SSC_CGL_TIER1_SECTIONS:
        for subject_slug in subject_slugs:
            subject_id = subject_rows[subject_slug]
            topic_ids = (
                await session.scalars(
                    select(Topic.id).where(Topic.subject_id == subject_id).order_by(Topic.slug)
                )
            ).all()
            for topic_id in topic_ids:
                inserted = await session.execute(
                    insert(ExamSyllabusTopic)
                    .values(
                        exam_stage_id=stage_id,
                        topic_id=topic_id,
                        subject_id=subject_id,
                        position=position,
                    )
                    .on_conflict_do_nothing(index_elements=["exam_stage_id", "topic_id"])
                    .returning(ExamSyllabusTopic.topic_id)
                )
                mapped += 1 if inserted.first() is not None else 0
                position += 1

    has_blueprint = await session.scalar(
        select(func.count())
        .select_from(ExamBlueprint)
        .where(ExamBlueprint.exam_stage_id == stage_id)
    )
    if has_blueprint:
        return mapped, 0
    blueprint = ExamBlueprint(
        id=uuid7(),
        exam_stage_id=stage_id,
        version=1,
        name="SSC CGL Tier 1",
        duration_seconds=60 * 60,
        total_questions=100,
        total_marks=Decimal("200"),
        default_correct_marks=Decimal("2"),
        default_negative_marks=Decimal("0.5"),
        is_active=True,
    )
    session.add(blueprint)
    # Flush the parent first: without relationship() mappings SQLAlchemy does not order
    # INSERTs by foreign key, and the sections would reach PostgreSQL before their blueprint.
    await session.flush()
    session.add_all(
        BlueprintSection(
            id=uuid7(),
            blueprint_id=blueprint.id,
            position=position,
            name=name,
            subject_id=subject_rows[subject_slug] if subject_slug else None,
            question_count=25,
            marks_per_question=Decimal("2"),
            negative_marks=Decimal("0.5"),
            difficulty_mix={"easy": 30, "medium": 50, "hard": 20},
        )
        for position, (name, subject_slug, _) in enumerate(SSC_CGL_TIER1_SECTIONS, start=1)
    )
    await session.flush()
    return mapped, 1
