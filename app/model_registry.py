"""Imports every ORM model so `Base.metadata` is complete for Alembic autogenerate and
`alembic check`. Add each new module's models here in the phase that creates them."""

from app.db.base import Base
from app.modules.catalog.models import (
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
from app.modules.identity.models import (
    AuthIdentity,
    AuthSession,
    AuthToken,
    PasswordCredential,
    User,
    UserConsent,
    UserExamGoal,
)
from app.modules.pdf_extraction.models import PdfDocument, PdfPage, PdfQuestion
from app.modules.questions.models import (
    ExamPaper,
    ExamSourceAlias,
    PyqPool,
    PyqPoolExam,
    PyqPoolSubject,
    Question,
    QuestionImportItem,
    QuestionImportJob,
    QuestionMedia,
    QuestionReport,
    QuestionTranslation,
)
from app.platform.audit.models import AdminAuditLog
from app.platform.outbox.models import OutboxEvent, ProcessedMessage

__all__ = [
    "AdminAuditLog",
    "AuthIdentity",
    "AuthSession",
    "AuthToken",
    "Base",
    "BlueprintSection",
    "Exam",
    "ExamBlueprint",
    "ExamCategory",
    "ExamPaper",
    "ExamSourceAlias",
    "ExamStage",
    "ExamSyllabusTopic",
    "OutboxEvent",
    "PasswordCredential",
    "PdfDocument",
    "PdfPage",
    "PdfQuestion",
    "ProcessedMessage",
    "PyqPool",
    "PyqPoolExam",
    "PyqPoolSubject",
    "Question",
    "QuestionImportItem",
    "QuestionImportJob",
    "QuestionMedia",
    "QuestionReport",
    "QuestionTranslation",
    "Subject",
    "Subtopic",
    "Topic",
    "User",
    "UserConsent",
    "UserExamGoal",
]
