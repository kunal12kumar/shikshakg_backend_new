"""Composition root: builds the long-lived services once, so the API, the CLI and tests wire
them identically."""

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import ProcessRole, Settings
from app.core.rate_limit import RateLimiter
from app.core.redis import create_redis
from app.core.security import AccessTokenService, PasswordService
from app.db.session import create_engine, create_session_factory
from app.modules.ai.explanations import ExplanationService
from app.modules.ai.fromsource import FromSourceService, SourceLimits
from app.modules.ai.insights import InsightService
from app.modules.ai.policy import PolicyService
from app.modules.ai.practice import PracticeService
from app.modules.ai.quota import QuotaService
from app.modules.aitutor.service import TutorService
from app.modules.analytics.adaptive import AdaptivePracticeService
from app.modules.analytics.mastery import MasteryParams
from app.modules.analytics.practice import MistakePracticeService
from app.modules.analytics.service import AnalyticsService
from app.modules.announcements.service import AnnouncementService
from app.modules.assessments.admin import AssessmentAdminService
from app.modules.assessments.content_cache import AttemptContentCache
from app.modules.assessments.service import AssessmentService
from app.modules.catalog.cache import CatalogCache
from app.modules.catalog.prerequisites import PrerequisiteService
from app.modules.catalog.service import CatalogService
from app.modules.commerce.admin import CommerceAdminService
from app.modules.commerce.service import CommerceService
from app.modules.courses.admin import CourseAdminService
from app.modules.courses.service import CourseService
from app.modules.currentaffairs.service import CurrentAffairsService
from app.modules.dailyquiz.service import DailyQuizService
from app.modules.engagement.service import EngagementService
from app.modules.examevents.service import ExamEventService
from app.modules.identity.google import GoogleTokenVerifier, KeyResolver, google_jwks_resolver
from app.modules.identity.revocation import SessionRevocations
from app.modules.identity.service import IdentityService
from app.modules.notifications.inbox import InboxService
from app.modules.notifications.service import NotificationService
from app.modules.pdf_extraction.service import PdfExtractionService
from app.modules.questions.admin import QuestionAdminService
from app.modules.questions.curation import CurationService
from app.modules.questions.imports import ImportLimits
from app.modules.questions.service import QuestionService
from app.modules.readiness.service import ReadinessService
from app.modules.recommendations.cache import RecommendationCache
from app.modules.recommendations.service import RecommendationService
from app.modules.staffops.actionlog import ActionLogService
from app.modules.staffops.dashboard import DashboardService
from app.modules.staffops.users import StaffUsersService
from app.modules.studyplan.service import StudyPlanService
from app.platform.llm.bedrock import BedrockClient
from app.platform.llm.semaphore import DistributedSemaphore
from app.platform.payments import RazorpayGateway
from app.platform.scan import ClamAvScanner
from app.platform.storage import FileUrlSigner, ObjectStorage, create_storage


@dataclass(slots=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    rate_limiter: RateLimiter
    identity: IdentityService
    catalog: CatalogService
    questions: QuestionService
    question_admin: QuestionAdminService
    storage: ObjectStorage
    file_signer: FileUrlSigner
    curation: CurationService
    pdf_extraction: PdfExtractionService
    commerce: CommerceService
    commerce_admin: CommerceAdminService
    assessments: AssessmentService
    assessments_admin: AssessmentAdminService
    courses: CourseService
    courses_admin: CourseAdminService
    ai_policies: PolicyService
    ai_quota: QuotaService
    ai_practice: PracticeService
    ai_explanations: ExplanationService
    ai_tutor: TutorService
    ai_from_source: FromSourceService
    ai_insights: InsightService
    analytics: AnalyticsService
    mistake_practice: MistakePracticeService
    adaptive_practice: AdaptivePracticeService
    recommendations: RecommendationService
    readiness: ReadinessService
    prerequisites: PrerequisiteService
    exam_events: ExamEventService
    notifications: NotificationService
    inbox: InboxService
    engagement: EngagementService
    daily_quiz: DailyQuizService
    announcements: AnnouncementService
    current_affairs: CurrentAffairsService
    staff_users: StaffUsersService
    action_log: ActionLogService
    dashboard: DashboardService
    study_plans: StudyPlanService

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()


def build_container(
    settings: Settings,
    *,
    role: ProcessRole | None = None,
    google_key_resolver: KeyResolver | None = None,
) -> Container:
    engine = create_engine(settings, role=role)
    session_factory = create_session_factory(engine)
    redis = create_redis(settings.REDIS_URL.get_secret_value())
    access_tokens = AccessTokenService(settings)
    identity = IdentityService(
        settings=settings,
        session_factory=session_factory,
        redis=redis,
        passwords=PasswordService(settings),
        access_tokens=access_tokens,
        google=GoogleTokenVerifier(
            settings.GOOGLE_CLIENT_ID,
            google_key_resolver or google_jwks_resolver(settings.GOOGLE_JWKS_URL),
        ),
        # Revocation marks live as long as the longest access token they must block.
        revocations=SessionRevocations(
            redis, ttl_seconds=int(access_tokens.ttl.total_seconds()) + 60
        ),
    )
    storage = create_storage(settings)
    signer = FileUrlSigner(
        settings.JWT_SECRET_KEY.get_secret_value(), ttl_seconds=settings.FILE_URL_TTL_SECONDS
    )

    def file_url(key: str, ttl_seconds: int | None = None) -> str:
        """A short-lived link to a stored file: straight to S3 when that is the backend (the API
        never carries the bytes), else a signed API path."""
        ttl = ttl_seconds if ttl_seconds is not None else settings.FILE_URL_TTL_SECONDS
        direct = storage.presigned_url(key, ttl_seconds=ttl)
        if direct is not None:
            return direct
        return f"/api/v1/files/{signer.sign(key, ttl_seconds=ttl)}"

    def media_url(key: str) -> str:
        return file_url(key)

    attempt_content = AttemptContentCache(
        redis,
        ttl_seconds=settings.ATTEMPT_CONTENT_CACHE_TTL_SECONDS,
        local_ttl_seconds=settings.ATTEMPT_CONTENT_LOCAL_TTL_SECONDS,
    )

    import_limits = ImportLimits(
        max_bytes=settings.QUESTION_IMPORT_MAX_BYTES,
        max_records=settings.QUESTION_IMPORT_MAX_RECORDS,
    )
    catalog = CatalogService(
        session_factory, CatalogCache(redis, ttl_seconds=settings.CATALOG_CACHE_TTL_SECONDS)
    )
    gateway = RazorpayGateway(settings)
    razorpay_key_id = settings.RAZORPAY_KEY_ID or ""
    razorpay_key_secret = (
        settings.RAZORPAY_KEY_SECRET.get_secret_value() if settings.RAZORPAY_KEY_SECRET else ""
    )
    ai_policies = PolicyService(session_factory)
    ai_quota = QuotaService()
    return Container(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        rate_limiter=RateLimiter(redis),
        identity=identity,
        catalog=catalog,
        questions=QuestionService(
            session_factory,
            report_review_threshold=settings.QUESTION_REPORT_REVIEW_THRESHOLD,
            media_url=media_url,
        ),
        question_admin=QuestionAdminService(
            session_factory, import_limits=import_limits, content_cache=attempt_content
        ),
        storage=storage,
        file_signer=signer,
        curation=CurationService(
            session_factory, storage, media_url, content_cache=attempt_content
        ),
        pdf_extraction=PdfExtractionService(
            session_factory,
            storage,
            max_bytes=settings.PDF_MAX_BYTES,
            max_pages=settings.PDF_MAX_PAGES,
            import_limits=import_limits,
        ),
        commerce=CommerceService(
            session_factory,
            gateway,
            razorpay_key_id=razorpay_key_id,
            razorpay_key_secret=razorpay_key_secret,
            order_pending_ttl_minutes=settings.ORDER_PENDING_TTL_MINUTES,
            refund_request_window_days=settings.REFUND_REQUEST_WINDOW_DAYS,
        ),
        commerce_admin=CommerceAdminService(session_factory, gateway),
        assessments=AssessmentService(
            session_factory,
            save_grace_seconds=settings.ATTEMPT_SAVE_GRACE_SECONDS,
            practice_seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            practice_correct_marks=settings.PRACTICE_CORRECT_MARKS,
            practice_negative_marks=settings.PRACTICE_NEGATIVE_MARKS,
            media_url=media_url,
            content_cache=attempt_content,
        ),
        assessments_admin=AssessmentAdminService(session_factory),
        courses=CourseService(
            session_factory,
            sign_url=file_url,
            playback_ttl_seconds=settings.LECTURE_PLAYBACK_URL_TTL_SECONDS,
            download_ttl_seconds=settings.LECTURE_DOWNLOAD_URL_TTL_SECONDS,
            complete_threshold_pct=settings.LECTURE_COMPLETE_THRESHOLD_PCT,
        ),
        courses_admin=CourseAdminService(session_factory, storage),
        ai_policies=ai_policies,
        ai_quota=ai_quota,
        ai_explanations=ExplanationService(
            session_factory,
            bedrock=BedrockClient(settings),
            model_id=settings.LLM_MODEL_EXPLAIN,
            redis=redis,
            policies=ai_policies,
            quota=ai_quota,
            semaphore=DistributedSemaphore(
                redis, name="bedrock", limit=settings.BEDROCK_MAX_CONCURRENCY
            ),
        ),
        ai_tutor=TutorService(
            session_factory,
            bedrock=BedrockClient(settings),
            model_id=settings.LLM_MODEL_TUTOR,
            semaphore=DistributedSemaphore(
                redis, name="bedrock", limit=settings.BEDROCK_MAX_CONCURRENCY
            ),
            policies=ai_policies,
            quota=ai_quota,
        ),
        ai_insights=InsightService(
            session_factory,
            bedrock=BedrockClient(settings),
            model_id=settings.LLM_MODEL_INSIGHT,
            redis=redis,
            semaphore=DistributedSemaphore(
                redis, name="bedrock", limit=settings.BEDROCK_MAX_CONCURRENCY
            ),
        ),
        analytics=AnalyticsService(
            session_factory,
            MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
        ),
        mistake_practice=MistakePracticeService(
            session_factory,
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=settings.PRACTICE_CORRECT_MARKS,
            negative_marks=settings.PRACTICE_NEGATIVE_MARKS,
        ),
        adaptive_practice=AdaptivePracticeService(
            session_factory,
            policies=ai_policies,
            quota=ai_quota,
            mastery_params=MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=settings.PRACTICE_CORRECT_MARKS,
            negative_marks=settings.PRACTICE_NEGATIVE_MARKS,
        ),
        prerequisites=PrerequisiteService(session_factory),
        exam_events=ExamEventService(session_factory),
        notifications=NotificationService(
            session_factory,
            quiet_start=settings.PUSH_QUIET_START_HOUR,
            quiet_end=settings.PUSH_QUIET_END_HOUR,
            daily_cap=settings.PUSH_DAILY_CAP,
            max_devices=settings.PUSH_MAX_DEVICES_PER_USER,
        ),
        inbox=InboxService(session_factory),
        engagement=EngagementService(session_factory),
        daily_quiz=DailyQuizService(session_factory),
        announcements=AnnouncementService(session_factory),
        current_affairs=CurrentAffairsService(session_factory),
        staff_users=StaffUsersService(session_factory),
        action_log=ActionLogService(session_factory),
        dashboard=DashboardService(session_factory),
        study_plans=StudyPlanService(
            session_factory,
            MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
        ),
        readiness=ReadinessService(
            session_factory,
            MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
        ),
        recommendations=RecommendationService(
            session_factory,
            MasteryParams(
                half_life_days=settings.ANALYTICS_MASTERY_HALF_LIFE_DAYS,
                prior_right=settings.ANALYTICS_MASTERY_PRIOR_RIGHT,
                prior_wrong=settings.ANALYTICS_MASTERY_PRIOR_WRONG,
                confidence_k=settings.ANALYTICS_MASTERY_CONFIDENCE_K,
                ai_weight=settings.ANALYTICS_MASTERY_AI_WEIGHT,
            ),
            purchase_prompts=settings.RECOMMENDATION_PURCHASE_PROMPTS,
            cache=RecommendationCache(redis, ttl_seconds=settings.RECOMMENDATION_CACHE_TTL_SECONDS),
            dismiss_days=settings.RECOMMENDATION_DISMISS_DAYS,
        ),
        ai_from_source=FromSourceService(
            session_factory,
            policies=ai_policies,
            quota=ai_quota,
            storage=storage,
            scanner=(
                ClamAvScanner(settings.CLAMAV_HOST, settings.CLAMAV_PORT)
                if settings.CLAMAV_HOST
                else None
            ),
            scan_required=settings.UPLOAD_SCAN_REQUIRED,
            limits=SourceLimits(
                pdf_max_bytes=settings.SOURCE_PDF_MAX_BYTES,
                pdf_max_pages=settings.SOURCE_PDF_MAX_PAGES,
                text_min_chars=settings.SOURCE_TEXT_MIN_CHARS,
                text_max_chars=settings.SOURCE_TEXT_MAX_CHARS,
            ),
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=settings.PRACTICE_CORRECT_MARKS,
            negative_marks=settings.PRACTICE_NEGATIVE_MARKS,
        ),
        ai_practice=PracticeService(
            session_factory,
            policies=ai_policies,
            quota=ai_quota,
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=settings.PRACTICE_CORRECT_MARKS,
            negative_marks=settings.PRACTICE_NEGATIVE_MARKS,
        ),
    )
