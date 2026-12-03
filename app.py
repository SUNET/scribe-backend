# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import fcntl
import os
import httpx
import tempfile

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from apscheduler.schedulers.background import BackgroundScheduler
from authlib.integrations.base_client import OAuthError
from apscheduler.triggers.cron import CronTrigger
from fastapi_utils.tasks import repeat_every
from starlette.formparsers import MultiPartParser
from starlette.middleware.sessions import SessionMiddleware

from auth.oidc import RefreshToken, oauth, verify_token, verify_user
from db.analytics import log_page_view
from db.auth_handoff import handoff_cleanup, handoff_create, handoff_redeem
from db.drive import drive_take_expired
from db.onboarding_attributes import seed_default_attributes
from db.job import job_cleanup
from utils.recordings import recordings
from db.attribute_rules import apply_rule_actions, evaluate_rules
from db.user import (
    notify_new_user_created,
    user_create,
    user_exists,
    user_get_private_key,
    user_get_public_key,
    user_update,
    user_get,
)
from db.customer import check_quota_alerts, send_weekly_usage_reports
from db.group import check_group_quota_alerts

from fastapi.openapi.utils import get_openapi
from routers.admin import router as admin_router
from routers.analytics import router as analytics_router
from routers.announcements import router as announcements_router
from routers.customers import router as customers_router
from routers.external import router as external_router
from routers.healthcheck import router as healthcheck_router
from routers.job import router as job_router
from routers.recording import router as recording_router
from routers.drive import router as drive_router
from utils import drive as drive_client
from routers.rules import router as rules_router
from routers.transcriber import router as transcriber_router
from routers.user import router as user_router
from routers.videostream import router as videostream_router

from utils.crypto import is_legacy_private_key_pem, load_private_key
from utils.log import get_logger
from utils.validators import AuthExchangeRequest
from utils.settings import get_settings

# In-memory spool threshold for multipart bodies. Above this, Starlette
# spills the upload to a temp file on disk. Higher = faster (no disk hop)
# but more RAM per concurrent upload. Worst-case RAM = workers × this value.
MultiPartParser.spool_max_size = 1024 * 1024 * 1024

settings = get_settings()
log = get_logger()

scheduler = None
scheduler_worker = False
scheduler_lock = None

log.info(f"Starting API: {settings.API_TITLE} {settings.API_VERSION}")

app = FastAPI(
    title=settings.API_TITLE,
    description=settings.API_DESCRIPTION,
    version=settings.API_VERSION,
    secret_key=settings.API_SECRET_KEY,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    openapi_tags=[
        {
            "name": "transcriber",
            "description": "Transcription operations",
        },
        {
            "name": "job",
            "description": "Job management operations",
        },
        {
            "name": "user",
            "description": "User management operations",
        },
        {
            "name": "external",
            "description": "External service operations",
        },
        {
            "name": "healthcheck",
            "description": "Healthcheck operations",
        },
        {
            "name": "admin",
            "description": "Administrative operations",
        },
    ],
)

cors_origins = sorted(
    {
        origin
        for origin in (
            settings.OIDC_FRONTEND_URI,
            settings.BRANDING_FRONTEND_URL,
            settings.BRANDING_ADMIN_URL,
        )
        if origin
    }
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.add_middleware(
    SessionMiddleware,
    settings.API_SECRET_KEY,
    session_cookie="scribe_api_session",
    https_only=not settings.API_DEBUG,
    same_site="lax",
)


@app.on_event("startup")
def acquire_scheduler_lock() -> None:
    """
    Try to become the scheduler worker via a file lock (post-fork).
    """

    global scheduler_worker, scheduler_lock

    lock_path = os.path.join(tempfile.gettempdir(), "transcribe_scheduler.lock")

    try:
        scheduler_lock = open(lock_path, "w")
        fcntl.flock(scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scheduler_worker = True
        log.info("This worker acquired the scheduler lock.")
    except OSError:
        log.info("Another worker holds the scheduler lock.")


# Map (method, route_pattern) to action names for analytics.
# Only mutating/meaningful endpoints are tracked.
ANALYTICS_ROUTE_MAP = {
    ("POST", f"{settings.API_PREFIX}/transcriber"): "upload",
    ("DELETE", f"{settings.API_PREFIX}/transcriber/{{job_id}}"): "delete_job",
    ("PUT", f"{settings.API_PREFIX}/transcriber/{{job_id}}"): "transcription",
    (
        "GET",
        f"{settings.API_PREFIX}/transcriber/{{job_id}}/result/{{output_format}}",
    ): "export",
    ("PUT", f"{settings.API_PREFIX}/admin/{{username}}"): "modify_user",
    ("DELETE", f"{settings.API_PREFIX}/admin/{{username}}"): "remove_user",
    ("POST", f"{settings.API_PREFIX}/admin/groups"): "create_group",
    ("PUT", f"{settings.API_PREFIX}/admin/groups/{{group_id}}"): "edit_group",
    ("DELETE", f"{settings.API_PREFIX}/admin/groups/{{group_id}}"): "delete_group",
    (
        "POST",
        f"{settings.API_PREFIX}/admin/groups/{{group_id}}/users/{{username}}",
    ): "add_group_user",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/groups/{{group_id}}/users/{{username}}",
    ): "remove_group_user",
    ("POST", f"{settings.API_PREFIX}/admin/rules"): "create_rule",
    ("PUT", f"{settings.API_PREFIX}/admin/rules/{{rule_id}}"): "edit_rule",
    ("DELETE", f"{settings.API_PREFIX}/admin/rules/{{rule_id}}"): "delete_rule",
    ("POST", f"{settings.API_PREFIX}/admin/attributes"): "create_attribute",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/attributes/{{attribute_id}}",
    ): "delete_attribute",
    ("POST", f"{settings.API_PREFIX}/admin/customers"): "create_customer",
    ("PUT", f"{settings.API_PREFIX}/admin/customers/{{customer_id}}"): "edit_customer",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/customers/{{customer_id}}",
    ): "delete_customer",
    ("POST", f"{settings.API_PREFIX}/admin/announcements"): "create_announcement",
    (
        "PUT",
        f"{settings.API_PREFIX}/admin/announcements/{{announcement_id}}",
    ): "edit_announcement",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/announcements/{{announcement_id}}",
    ): "delete_announcement",
}


@app.middleware("http")
async def analytics_middleware(request: Request, call_next):
    """
    Middleware to log page views for analytics on mutating/meaningful endpoints.
    """

    response = await call_next(request)

    if response.status_code < 200 or response.status_code >= 300:
        return response

    route = request.scope.get("route")

    if route is None:
        return response

    action = ANALYTICS_ROUTE_MAP.get((request.method, route.path))
    if action:
        try:
            await log_page_view(f"/action/{action}")
        except Exception:
            pass

    return response


app.include_router(transcriber_router, prefix=settings.API_PREFIX, tags=["transcriber"])
app.include_router(job_router, prefix=settings.API_PREFIX, tags=["job"])
app.include_router(recording_router, prefix=settings.API_PREFIX, tags=["recording"])
app.include_router(drive_router, prefix=settings.API_PREFIX, tags=["drive"])
app.include_router(user_router, prefix=settings.API_PREFIX, tags=["user"])
app.include_router(videostream_router, prefix=settings.API_PREFIX, tags=["video"])
app.include_router(external_router, prefix=settings.API_PREFIX, tags=["external"])
app.include_router(healthcheck_router, prefix=settings.API_PREFIX, tags=["healthcheck"])
app.include_router(admin_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(analytics_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(announcements_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(customers_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(rules_router, prefix=settings.API_PREFIX, tags=["admin"])


def custom_openapi():
    """
    Custom OpenAPI schema with JWT Bearer authentication.

    Returns:
        dict: The OpenAPI schema.
    """

    if app.openapi_schema:
        return app.openapi_schema

    openapi_schema = get_openapi(
        title=settings.API_TITLE,
        version=settings.API_VERSION,
        description="JWT Authentication and Authorization",
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    }
    openapi_schema["security"] = [{"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


@app.on_event("startup")
async def create_api_user() -> None:
    """
    Create the API user with RSA keypair on startup if it does not exist.

    Returns:
        None
    """

    if not await user_exists("api_user"):
        await user_create("api_user", realm="none", user_id="api_user")

    user = await user_get(username="api_user")

    private_key = await user_get_private_key(user["user_id"])
    public_key = await user_get_public_key(user["user_id"])

    if private_key is None or public_key is None:
        await user_update(
            user["user_id"],
            encryption_password=settings.API_PRIVATE_KEY_PASSWORD,
            encryption_settings=True,
        )
    elif is_legacy_private_key_pem(private_key):
        # The password is known here, unlike a user's, so the key is brought
        # to the current format now. Every worker runs this at startup; the
        # update only lands if the key is still the one read, so one wins.
        try:
            await load_private_key(
                private_key,
                settings.API_PRIVATE_KEY_PASSWORD,
                user_id=user["user_id"],
            )
        except Exception as e:
            log.warning(f"Could not upgrade the api_user private key: {e}")


@app.get("/api/auth")
async def auth(request: Request):
    """
    OIDC authentication endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the frontend with tokens.
    """

    # A callback that fails here is almost always a reader's browser, not a
    # fault: the state cookie from /api/login is gone or belongs to another
    # attempt (back button, a bookmarked or reloaded callback URL, a second
    # tab, a login left open past the cookie's life), or the provider sent
    # an error instead of a code. Nothing about this request can be trusted,
    # so it is refused -- but with a way back to the sign-in page rather
    # than a 500. Only the error code is logged; the query string carries
    # the authorization code and state.
    try:
        token = await oauth.auth0.authorize_access_token(request)
    except OAuthError as e:
        log.warning("OIDC callback rejected: %s", e.error)
        return RedirectResponse(url=f"{settings.OIDC_FRONTEND_URI}/?error=login_failed")

    userinfo = token.get("userinfo")
    if not userinfo:
        log.error("OIDC callback returned no userinfo, sending the user back.")
        return RedirectResponse(url=f"{settings.OIDC_FRONTEND_URI}/?error=login_failed")

    # Evaluate attribute-based onboarding rules at login time
    try:
        decoded_jwt = await verify_token(id_token=token["access_token"])
        # Values only for the non-PII allowlist, never the rest of the claims.
        _safe_claims = ("company",)
        log.info(
            "Login claims for %s: access_token=%s userinfo=%s",
            decoded_jwt.get("sub"),
            {k: decoded_jwt[k] for k in _safe_claims if k in decoded_jwt},
            {k: userinfo[k] for k in _safe_claims if k in userinfo},
        )
        username = decoded_jwt.get("preferred_username", "")
        realm = decoded_jwt.get(
            "realm", username.split("@")[-1] if "@" in username else ""
        )
        user = await user_create(
            username=username,
            realm=realm,
            user_id=decoded_jwt["sub"],
            email=decoded_jwt.get("email", ""),
            login=True,
        )
        log.info(f"About to evaluate rules for user {user.get('user_id', '')}.")
        actions = await evaluate_rules(decoded_jwt, user)
        log.info(
            f"Rule evaluation result for user {user.get('user_id', '')}: {actions}"
        )
        if actions:
            await apply_rule_actions(actions, user)

        # Notify admins if a new user was created without being activated by
        # any rules. Should not send notifications for existing users or users
        # that were activated by rules, to avoid spamming admins with
        # notifications for every login.
        if user.get("created") and not actions.get("activate"):
            await notify_new_user_created(user)
    except Exception as e:
        log.warning(f"Rule evaluation at login failed: {e}", exc_info=True)

    # The tokens go into a row and a single-use code comes back. Putting
    # them in the query string instead, as this did, left a working set of
    # credentials in the browser's history, in the referrer of whatever the
    # landing page loaded next, and in the access log of every proxy on the
    # way. The frontend's server collects them from /api/auth/exchange over
    # a connection of its own; the browser never sees them.
    code = await handoff_create(token["id_token"], token.get("refresh_token"))

    if not code:
        # No falling back to the query string: a login that cannot be
        # completed safely does not get completed.
        log.error("Could not store the login handoff, sending the user back.")
        return RedirectResponse(url=f"{settings.OIDC_FRONTEND_URI}/?error=login_failed")

    return RedirectResponse(url=f"{settings.OIDC_FRONTEND_URI}/?code={code}")


@app.post("/api/auth/exchange")
async def auth_exchange(request: Request, exchange: AuthExchangeRequest):
    """
    Exchange the one-time code from the login redirect for that login's
    tokens. Called by the frontend's server, not by a browser.

    Deliberately unauthenticated: the code is the credential, which is why
    it is single-use, expires in AUTH_HANDOFF_TTL_SECONDS and is 256 bits
    of randomness. Unknown, spent and expired all answer the same 400, so
    the endpoint tells a prober nothing about which it was.

    Parameters:
        request (Request): The incoming HTTP request.
        exchange (AuthExchangeRequest): The one-time code.

    Returns:
        JSONResponse: The login's tokens, or an error.
    """

    tokens = await handoff_redeem(exchange.code)

    if not tokens:
        return JSONResponse({"error": "Invalid or expired code"}, status_code=400)

    return JSONResponse(tokens)


@app.get("/api/login")
async def login(request: Request):
    """
    OIDC login endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the OIDC provider for authentication.
    """

    return await oauth.auth0.authorize_redirect(request, settings.OIDC_REDIRECT_URI)


@app.get("/api/logout")
async def logout(request: Request):
    """
    OIDC logout endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the frontend after logout.
    """

    return RedirectResponse(url=settings.OIDC_FRONTEND_URI)


@app.post("/api/refresh")
async def refresh(request: Request, refresh_token: RefreshToken):
    """
    OIDC token refresh endpoint.

    Parameters:
        request (Request): The incoming HTTP request.
        refresh_token (RefreshToken): The refresh token model.

    Returns:
        JSONResponse: The new access token.
    """

    data = {
        "client_id": settings.OIDC_CLIENT_ID,
        "client_secret": settings.OIDC_CLIENT_SECRET,
        "refresh_token": refresh_token.token,
        "grant_type": "refresh_token",
    }

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                settings.OIDC_REFRESH_URI,
                data=data,
            )
            response.raise_for_status()
    except Exception:
        return JSONResponse({"error": "Failed to refresh token"}, status_code=400)

    return JSONResponse({"access_token": response.json()["access_token"]})


@app.get("/api/docs")
async def docs(request: Request) -> RedirectResponse:
    """
    Redirect to the API documentation after verifying the user.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the API documentation.
    """

    await verify_user(request)

    return RedirectResponse(url="/docs")


@app.on_event("startup")
@repeat_every(seconds=60 * 60)
def remove_old_jobs() -> None:
    """
    Periodic task to remove old jobs from the database.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    job_cleanup()


@app.on_event("startup")
@repeat_every(seconds=60 * 60)
def remove_abandoned_recordings() -> None:
    """
    Periodic task to remove the parts of recordings nobody finished.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    removed = recordings.sweep(settings.RECORDING_ABANDON_HOURS * 3600)

    if removed:
        log.info(f"Removed {removed} abandoned recording(s).")


@app.on_event("startup")
@repeat_every(seconds=60 * 15)
async def remove_expired_auth_handoffs() -> None:
    """
    Periodic task to remove login handoff rows nobody came back for.

    Redeeming a code deletes its own row, so this only sweeps logins
    abandoned between the provider and the landing page.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    await handoff_cleanup()


@app.on_event("startup")
@repeat_every(seconds=60 * 5)
async def revoke_idle_drive_connections() -> None:
    """
    Periodic task to end Drive connections nobody has used for
    DRIVE_SESSION_IDLE_SECONDS: each app password is revoked on the Drive
    side, not only forgotten here, so Scribe never keeps standing access to
    anybody's Drive.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    for connection in await drive_take_expired():
        await drive_client.revoke(
            connection["instance"],
            connection["login_name"],
            connection["app_password"],
        )


@app.on_event("startup")
@repeat_every(seconds=60 * 60)
def check_quota_alerts_task() -> None:
    """
    Periodic task to check block quota consumption and alert admins at 95%+.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    check_quota_alerts()
    check_group_quota_alerts()


@app.on_event("startup")
async def seed_onboarding_attributes_on_startup() -> None:
    """
    Seed default onboarding attributes if the table is empty.
    """

    await seed_default_attributes()


@app.on_event("startup")
def start_scheduler() -> None:
    global scheduler

    if not scheduler_worker:
        return

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        send_weekly_usage_reports,
        CronTrigger(day_of_week="mon", hour=6, minute=0),
        id="send_weekly_usage_reports",
        replace_existing=True,
    )
    scheduler.start()


@app.on_event("shutdown")
def stop_scheduler() -> None:
    if scheduler:
        scheduler.shutdown(wait=False)
