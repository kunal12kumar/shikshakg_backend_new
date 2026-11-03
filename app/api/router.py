"""The /api/v1 router. Domain routers are mounted here as each phase lands (plan §10)."""

from fastapi import APIRouter, Depends

from app.api.files import router as files_router
from app.core.rate_limit import baseline_limit
from app.modules.ai.router import admin_router as ai_admin_router
from app.modules.ai.router import explain_router as ai_explain_router
from app.modules.ai.router import insight_router as ai_insight_router
from app.modules.ai.router import student_router as ai_student_router
from app.modules.aitutor.router import admin_router as ai_tutor_admin_router
from app.modules.aitutor.router import router as ai_tutor_router
from app.modules.analytics.router import admin_router as analytics_admin_router
from app.modules.analytics.router import router as analytics_router
from app.modules.assessments.router import admin_router as assessments_admin_router
from app.modules.assessments.router import public_router as assessments_public_router
from app.modules.assessments.router import student_router as assessments_student_router
from app.modules.catalog.prerequisites import admin_router as prerequisites_admin_router
from app.modules.catalog.prerequisites import router as prerequisites_router
from app.modules.catalog.router import admin_router as catalog_admin_router
from app.modules.catalog.router import public_router as catalog_public_router
from app.modules.commerce.router import admin_router as commerce_admin_router
from app.modules.commerce.router import payments_router as commerce_payments_router
from app.modules.commerce.router import public_router as commerce_public_router
from app.modules.commerce.router import student_router as commerce_student_router
from app.modules.courses.router import admin_router as courses_admin_router
from app.modules.courses.router import public_router as courses_public_router
from app.modules.courses.router import student_router as courses_student_router
from app.modules.examevents.router import admin_router as exam_events_admin_router
from app.modules.examevents.router import router as exam_events_router
from app.modules.identity.router import auth_router, users_router
from app.modules.announcements.router import admin_router as announcements_admin_router
from app.modules.currentaffairs.router import admin_router as current_affairs_admin_router
from app.modules.currentaffairs.router import router as current_affairs_router
from app.modules.dailyquiz.router import admin_router as daily_quiz_admin_router
from app.modules.dailyquiz.router import router as daily_quiz_router
from app.modules.engagement.router import router as engagement_router
from app.modules.notifications.router import router as notifications_router
from app.modules.staffops.router import admin_router as staffops_admin_router
from app.modules.pdf_extraction.router import admin_router as pdf_admin_router
from app.modules.questions.router import admin_router as questions_admin_router
from app.modules.questions.router import public_router as pyq_public_router
from app.modules.questions.router import student_router as pyq_student_router
from app.modules.readiness.router import router as readiness_router
from app.modules.recommendations.router import router as recommendations_router
from app.modules.studyplan.router import router as study_plans_router

api_v1 = APIRouter(prefix="/api/v1", dependencies=[Depends(baseline_limit)])
api_v1.include_router(auth_router)
api_v1.include_router(users_router)
api_v1.include_router(catalog_public_router)
api_v1.include_router(catalog_admin_router)
api_v1.include_router(pyq_public_router)
api_v1.include_router(pyq_student_router)
api_v1.include_router(questions_admin_router)
api_v1.include_router(pdf_admin_router)
api_v1.include_router(commerce_public_router)
api_v1.include_router(commerce_student_router)
api_v1.include_router(commerce_payments_router)
api_v1.include_router(commerce_admin_router)
api_v1.include_router(assessments_public_router)
api_v1.include_router(assessments_student_router)
api_v1.include_router(assessments_admin_router)
api_v1.include_router(courses_public_router)
api_v1.include_router(courses_student_router)
api_v1.include_router(courses_admin_router)
api_v1.include_router(ai_admin_router)
api_v1.include_router(ai_student_router)
api_v1.include_router(ai_explain_router)
api_v1.include_router(ai_insight_router)
api_v1.include_router(ai_tutor_router)
api_v1.include_router(ai_tutor_admin_router)
api_v1.include_router(analytics_router)
api_v1.include_router(analytics_admin_router)
api_v1.include_router(recommendations_router)
api_v1.include_router(readiness_router)
api_v1.include_router(prerequisites_router)
api_v1.include_router(prerequisites_admin_router)
api_v1.include_router(exam_events_router)
api_v1.include_router(exam_events_admin_router)
api_v1.include_router(notifications_router)
api_v1.include_router(engagement_router)
api_v1.include_router(daily_quiz_router)
api_v1.include_router(daily_quiz_admin_router)
api_v1.include_router(announcements_admin_router)
api_v1.include_router(staffops_admin_router)
api_v1.include_router(current_affairs_router)
api_v1.include_router(current_affairs_admin_router)
api_v1.include_router(study_plans_router)
api_v1.include_router(files_router)
