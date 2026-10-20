"""/auth and /users/me routes. Paths and payloads match the existing frontend once its prefix
changes from /api/v1/g/auth to /api/v1/auth (plan D1, §20)."""

from fastapi import APIRouter, Depends, Response, status
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, client_ip, enforce_rate_limit, rate_limit
from app.modules.identity.dependencies import CurrentUserDep, IdentityDep
from app.modules.identity.schemas import (
    ChangePasswordIn,
    ConsentIn,
    ConsentStatusOut,
    EmailIn,
    ExamGoalIn,
    ExamGoalOut,
    GoogleIn,
    LoginIn,
    LogoutIn,
    MessageOut,
    OnboardingIn,
    OnboardingOut,
    ProfileUpdateIn,
    RefreshIn,
    RefreshOut,
    RegisterIn,
    ResetPasswordIn,
    SetPasswordIn,
    TokenOut,
    TourIn,
    UserOut,
)
from app.modules.identity.service import IssuedTokens, RequestMeta

# Limits (plan §10): IP limits stay generous because a campus or mobile carrier can put many
# students behind one address; the per-email limits do the real work against guessing.
_PER_IP_SIGNUP = RateLimitRule(limit=30, period_seconds=3600)
_PER_EMAIL_SIGNUP = RateLimitRule(limit=5, period_seconds=3600)
_PER_IP_LOGIN = RateLimitRule(limit=200, period_seconds=900)
_PER_EMAIL_LOGIN = RateLimitRule(limit=10, period_seconds=900)
_PER_IP_TOKEN_FORMS = RateLimitRule(limit=60, period_seconds=3600)
_PER_IP_GOOGLE = RateLimitRule(limit=120, period_seconds=900)

ACCEPTED = MessageOut(
    message="If this email can receive messages from us, we've sent a link. Check your inbox."
)


def _meta(request: Request) -> RequestMeta:
    return RequestMeta(ip=client_ip(request), user_agent=request.headers.get("user-agent"))


def _token_out(issued: IssuedTokens) -> TokenOut:
    return TokenOut(
        access_token=issued.access_token,
        refresh_token=issued.refresh_token,
        expires_in=issued.expires_in,
        user=issued.user,
    )


auth_router = APIRouter(prefix="/auth", tags=["auth"])


@auth_router.post(
    "/register",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("auth.register.ip", _PER_IP_SIGNUP))],
)
async def register(data: RegisterIn, request: Request, identity: IdentityDep) -> MessageOut:
    await enforce_rate_limit(request, "auth.register.email", data.email, _PER_EMAIL_SIGNUP)
    await identity.register(data, _meta(request))
    return ACCEPTED


@auth_router.post(
    "/resend-verification",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("auth.resend.ip", _PER_IP_SIGNUP))],
)
async def resend_verification(data: EmailIn, request: Request, identity: IdentityDep) -> MessageOut:
    await enforce_rate_limit(request, "auth.resend.email", data.email, _PER_EMAIL_SIGNUP)
    await identity.resend_verification(data.email)
    return ACCEPTED


@auth_router.post(
    "/set-password", dependencies=[Depends(rate_limit("auth.set_password.ip", _PER_IP_TOKEN_FORMS))]
)
async def set_password(data: SetPasswordIn, request: Request, identity: IdentityDep) -> TokenOut:
    return _token_out(await identity.set_password(data.token, data.password, _meta(request)))


@auth_router.post("/login", dependencies=[Depends(rate_limit("auth.login.ip", _PER_IP_LOGIN))])
async def login(data: LoginIn, request: Request, identity: IdentityDep) -> TokenOut:
    await enforce_rate_limit(request, "auth.login.email", data.email, _PER_EMAIL_LOGIN)
    return _token_out(await identity.login(data.email, data.password, _meta(request)))


@auth_router.post("/google", dependencies=[Depends(rate_limit("auth.google.ip", _PER_IP_GOOGLE))])
async def google(data: GoogleIn, request: Request, identity: IdentityDep) -> TokenOut:
    return _token_out(
        await identity.google_sign_in(data.id_token, data.accept_terms, _meta(request))
    )


@auth_router.post("/refresh")
async def refresh(data: RefreshIn, request: Request, identity: IdentityDep) -> RefreshOut:
    issued = await identity.refresh(data.refresh_token, _meta(request))
    return RefreshOut(
        access_token=issued.access_token,
        refresh_token=issued.refresh_token,
        expires_in=issued.expires_in,
    )


@auth_router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    current: CurrentUserDep, identity: IdentityDep, data: LogoutIn | None = None
) -> Response:
    await identity.logout(current.id, current.session_id, data.refresh_token if data else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@auth_router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(current: CurrentUserDep, identity: IdentityDep) -> Response:
    await identity.logout_all(current.id, current.session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@auth_router.post(
    "/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("auth.forgot.ip", _PER_IP_SIGNUP))],
)
async def forgot_password(data: EmailIn, request: Request, identity: IdentityDep) -> MessageOut:
    await enforce_rate_limit(request, "auth.forgot.email", data.email, _PER_EMAIL_SIGNUP)
    await identity.forgot_password(data.email)
    return ACCEPTED


@auth_router.post(
    "/reset-password", dependencies=[Depends(rate_limit("auth.reset.ip", _PER_IP_TOKEN_FORMS))]
)
async def reset_password(data: ResetPasswordIn, identity: IdentityDep) -> MessageOut:
    await identity.reset_password(data.token, data.new_password)
    return MessageOut(message="Your password has been reset. Sign in with your new password.")


# Compatibility aliases: the current frontend calls GET/PATCH /auth/me.
@auth_router.get("/me")
async def auth_me(current: CurrentUserDep, identity: IdentityDep) -> UserOut:
    return await identity.get_profile(current.id)


@auth_router.patch("/me")
async def auth_update_me(
    data: ProfileUpdateIn, current: CurrentUserDep, identity: IdentityDep
) -> UserOut:
    return await identity.update_profile(current.id, data)


users_router = APIRouter(prefix="/users/me", tags=["users"])


@users_router.get("")
async def get_me(current: CurrentUserDep, identity: IdentityDep) -> UserOut:
    return await identity.get_profile(current.id)


@users_router.patch("")
async def update_me(
    data: ProfileUpdateIn, current: CurrentUserDep, identity: IdentityDep
) -> UserOut:
    return await identity.update_profile(current.id, data)


@users_router.get("/consents")
async def get_consents(current: CurrentUserDep, identity: IdentityDep) -> ConsentStatusOut:
    """Which version of the terms and privacy notice this person has accepted."""
    return await identity.consent_status(current.id)


@users_router.post("/consents")
async def accept_consents(
    data: ConsentIn, request: Request, current: CurrentUserDep, identity: IdentityDep
) -> ConsentStatusOut:
    """Accept the current terms and privacy notice (for a sign-in that skipped the checkbox)."""
    return await identity.record_consent(current.id, client_ip(request))


@users_router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    data: ChangePasswordIn, current: CurrentUserDep, identity: IdentityDep
) -> Response:
    await identity.change_password(
        current.id, current.session_id, data.current_password, data.new_password
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@users_router.put("/onboarding")
async def complete_onboarding(
    data: OnboardingIn, current: CurrentUserDep, identity: IdentityDep
) -> OnboardingOut:
    user, goals = await identity.complete_onboarding(current.id, data)
    return OnboardingOut(user=user, exam_goals=goals)


@users_router.put("/tour")
async def set_tour(data: TourIn, current: CurrentUserDep, identity: IdentityDep) -> UserOut:
    """Remember that this student has seen (or wants to replay) the guided tour."""
    return await identity.set_tour_completed(current.id, data.completed)


@users_router.get("/exam-goals")
async def list_exam_goals(current: CurrentUserDep, identity: IdentityDep) -> list[ExamGoalOut]:
    return await identity.list_goals(current.id)


@users_router.put("/exam-goals/{exam_slug}")
async def upsert_exam_goal(
    exam_slug: str, data: ExamGoalIn, current: CurrentUserDep, identity: IdentityDep
) -> list[ExamGoalOut]:
    return await identity.upsert_goal(current.id, exam_slug, data)


@users_router.delete("/exam-goals/{exam_slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_exam_goal(
    exam_slug: str, current: CurrentUserDep, identity: IdentityDep
) -> Response:
    await identity.delete_goal(current.id, exam_slug)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
