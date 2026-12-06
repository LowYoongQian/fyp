import asyncio
import hashlib
import logging
import os
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import false, select, text
from sqlalchemy.exc import DBAPIError
from starlette.middleware.base import BaseHTTPMiddleware

from db.database import SessionLocal, engine
from db.models import Alert, FaceEmbedding, FaceEnrolmentRequest, FacePhotoCleanup, User, AuthSession, AuthFactor, AuthLoginChallenge, AuthAttempt, PushDevice, PushDelivery, AcademicSemester, SemesterGroup, Course, ClassMeeting, StudentFeedback, RiskScore, RiskUpdate, TeachingPlan, TeachingRuleVersion
from domain.account_security import validate_session
from integrations.mobile_push import push_loop
from utils.security import decode_token
from domain.announcements import announcement_dict
from domain.audit import reset_audit_client_ip, set_audit_client_ip
from domain.security_settings import is_enabled
from domain.session_sync import sync_class_sessions
from domain.live_updates import listen_for_commits
from integrations.network_verify import client_ip_source, get_client_ip, get_server_local_ip, trusted_proxy_ranges
from routers import (
    admin_academic,
    admin_lookup,
    admin_records,
    academic_calendar,
    admin_attendance,
    admin_audit,
    admin_config,
    admin_reports,
    admin_staff,
    admin_students,
    analytics,
    attendance_features,
    auth,
    account_security,
    lecturers,
    llm,
    medical_leave,
    live_updates,
    programme_groups,
    sessions,
    student_self,
    students,
    face_enrolment,
)

# Schema is owned by Alembic (`alembic upgrade head`, which the Procfile/Dockerfile run
# before uvicorn starts). Data seeds live in seed.py. Nothing here touches the database
# at import time: the old create_all + hand-written ALTER TABLE block could half-apply
# and only print a warning, so the app would start against a schema it assumed was
# migrated. A failed migration now stops the deploy instead.


# Attendance state changes the moment a lecturer opens or closes a session, and both
# clients poll these endpoints to decide whether check-in is available. A 30 second
# cache there means a student cannot see a class that just opened, and still sees the
# entry for one that just closed. Correctness beats the saved round trip on these.
NO_STORE_PREFIXES = (
    "/auth/server-time",
    "/academic-calendar",
    "/admin/semesters",
    "/auth/",
    "/students/me/feedback",
    "/admin/reports/feedback",
    "/admin/reports/mc",
    "/sessions/",              # open / active / per-session register
    "/students/me/active-sessions",
    "/students/me/attendance",
    "/students/me/courses",       # timetable edits must reach mobile immediately
    "/lecturers/me/timetable",
    "/lecturers/me/alerts",
    "/analytics/risk-scores",
    "/analytics/overview",
    "/admin/timetable",
    "/timetable/week-changes",
    "/admin/sessions",
    "/students/me/attendance-overview",
    "/students/me/attendance-requests",
    "/students/me/medical-leave",
    "/lecturers/me/attendance-requests",
    "/notifications",
    "/students/me/face",
    "/admin/students",
)


def _is_realtime(path: str) -> bool:
    return path == "/sessions" or path.startswith(NO_STORE_PREFIXES)


_SERVER_CACHE_TTL = 20
_SERVER_CACHE_LIMIT = 256
_server_response_cache = OrderedDict()


def _response_cache_key(request) -> str:
    # Authenticated responses are isolated by a non-reversible token digest.
    auth = request.headers.get("authorization", "public")
    scope = hashlib.sha256(auth.encode()).hexdigest()[:20]
    return f"{scope}:{request.url.path}?{request.url.query}"


def _clear_server_response_cache():
    _server_response_cache.clear()


def _validate_cache_session(authorization):
    if authorization.lower().startswith('bearer '):
        with SessionLocal() as db:
            validate_session(db, decode_token(authorization[7:]))


class ETagMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.method not in ("GET", "HEAD"):
            response = await call_next(request)
            if request.url.path.startswith('/auth/'):
                response.headers['Cache-Control'] = 'no-store'
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and response.status_code < 400:
                _clear_server_response_cache()
            return response

        cache_key = _response_cache_key(request)
        if not _is_realtime(request.url.path):
            cached = _server_response_cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < _SERVER_CACHE_TTL:
                try:
                    await asyncio.to_thread(_validate_cache_session, request.headers.get('authorization', ''))
                except HTTPException as error:
                    return JSONResponse({'detail': error.detail}, status_code=error.status_code)
                except DBAPIError:
                    return JSONResponse({'detail': 'Account verification is temporarily unavailable.'}, status_code=503)
                # A write that finished while the session was checked cleared the cache, so this copy may be stale: answer fresh instead.
                if _server_response_cache.get(cache_key) is cached:
                    _, body, status_code, headers, media_type = cached
                    _server_response_cache.move_to_end(cache_key)
                    if request.headers.get("if-none-match") == headers.get("ETag"):
                        return Response(status_code=304, headers={"ETag": headers["ETag"], "Cache-Control": headers["Cache-Control"]})
                    return Response(content=body, status_code=status_code, headers=headers, media_type=media_type)
            else:
                _server_response_cache.pop(cache_key, None)

        response = await call_next(request)

        if response.status_code != 200:
            return response

        if _is_realtime(request.url.path):
            response.headers["Cache-Control"] = "no-store"
            return response

        content_type = response.headers.get("content-type", "")
        if "application/json" not in content_type and "text/" not in content_type:
            return response
            
        response_body = b""
        async for chunk in response.body_iterator:
            response_body += chunk
            
        etag = f'W/"{hashlib.md5(response_body).hexdigest()}"'
        
        if_none_match = request.headers.get("if-none-match")
        # must-revalidate, not max-age=30: with a 30s freshness window the browser
        # answered its own cache after a PUT/POST, so an edit saved fine but the list
        # kept showing the old row. Revalidating always still costs only a 304.
        cache_control = "private, no-cache, must-revalidate"

        if if_none_match and if_none_match == etag:
            return Response(
                status_code=304,
                headers={"ETag": etag, "Cache-Control": cache_control}
            )

        headers = dict(response.headers)
        headers["ETag"] = etag
        headers["Cache-Control"] = cache_control
        headers["content-length"] = str(len(response_body))

        _server_response_cache[cache_key] = (
            time.monotonic(), response_body, response.status_code, headers, response.media_type
        )
        _server_response_cache.move_to_end(cache_key)
        while len(_server_response_cache) > _SERVER_CACHE_LIMIT:
            _server_response_cache.popitem(last=False)
        
        return Response(
            content=response_body,
            status_code=response.status_code,
            headers=headers,
            media_type=response.media_type
        )


class AuditClientIPMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        trust_proxy = await asyncio.to_thread(_trust_proxy_headers)

        client_ip = get_client_ip(request, trust_proxy_header=trust_proxy)
        if client_ip in ("127.0.0.1", "::1", "localhost", ""):
            client_ip = get_server_local_ip()

        token = set_audit_client_ip(client_ip)
        try:
            return await call_next(request)
        finally:
            reset_audit_client_ip(token)


_proxy_trust_cache = (0.0, False)


def _trust_proxy_headers() -> bool:
    global _proxy_trust_cache
    env_value = os.getenv("TRUST_PROXY_HEADERS", "").strip().lower()
    if env_value in ("1", "true", "yes", "on"):
        return True

    cached_at, cached_value = _proxy_trust_cache
    if time.monotonic() - cached_at < 30:
        return cached_value

    db = SessionLocal()
    try:
        value = is_enabled(db, "trust_proxy_header")
        _proxy_trust_cache = (time.monotonic(), value)
        return value
    except Exception:
        return False
    finally:
        db.close()

logger = logging.getLogger(__name__)

# Opening a fresh connection to the remote database measures ~1.9s (TLS + auth), while a
# pooled one costs ~0.2s. Supabase drops idle connections, so after a quiet spell the next
# page load paid that 1.9s on every connection it needed at once. Touching the pool on a
# timer keeps the connections alive so no user request ever pays for the handshake.
_KEEPALIVE_SECONDS = 240
_KEEPALIVE_CONNECTIONS = 6


async def _keep_pool_warm():
    while True:
        await asyncio.sleep(_KEEPALIVE_SECONDS)
        try:
            await asyncio.to_thread(_ping_pool)
        except Exception as exc:
            # A failed ping is not fatal: the next real request opens a connection as
            # before. Log it rather than killing the task, which would silently stop
            # every future ping.
            logger.warning("DB keepalive ping failed: %s", exc)


async def _class_lifecycle_loop():
    from domain.academic_setup import freeze_started_semesters
    from domain.risk_service import process_risk_updates
    from routers.attendance_features import deliver_due_course_notices
    while True:
        # D-1: freeze readiness of semesters that have started before any class is read (also runs once at startup).
        try:
            await asyncio.to_thread(freeze_started_semesters)
        except Exception as error:
            logger.warning("Semester readiness freeze failed (%s); unfrozen semesters stay closed", type(error).__name__)
        sync_class_sessions(force=True)
        try:
            await asyncio.to_thread(process_risk_updates)
        except Exception as error:
            logger.warning("At-Risk update worker could not read its queue (%s)", type(error).__name__)
        # K-02: a scheduled Course Notice reaches its students when due, without anyone opening the Inbox.
        try:
            await asyncio.to_thread(deliver_due_course_notices)
        except Exception as error:
            logger.warning("Scheduled course notice delivery failed (%s); the inbox read path still delivers", type(error).__name__)
        await asyncio.sleep(60)


async def _face_enrolment_expiry_loop():
    while True:
        try:
            await asyncio.to_thread(face_enrolment.expire_requests)
        except Exception as error:
            logger.warning("Face enrolment expiry cleanup failed (%s)", type(error).__name__)
        try:
            await asyncio.to_thread(face_enrolment.retry_photo_cleanups)
        except Exception as error:
            logger.warning("Face photo cleanup retry failed (%s)", type(error).__name__)
        await asyncio.sleep(60)


async def _ai_chat_retention_loop():
    """Saved AI chats are kept for their semester only (BR-08.3): delete the ended ones hourly."""
    from routers.llm import purge_expired_chats

    def purge():
        with SessionLocal() as db:
            return purge_expired_chats(db)

    while True:
        try:
            deleted = await asyncio.to_thread(purge)
            if deleted:
                logger.info("Deleted %d AI chats whose semester has ended", deleted)
        except Exception as error:
            logger.warning("AI chat retention cleanup failed (%s)", type(error).__name__)
        await asyncio.sleep(3600)


def _ping_pool():
    # Held open at the same time on purpose: one connection at a time would only ever
    # refresh the same pooled connection, leaving the rest to go stale. The admin pages
    # fan out ~6 parallel requests, so that many are kept live.
    conns = [engine.connect() for _ in range(_KEEPALIVE_CONNECTIONS)]
    try:
        for conn in conns:
            conn.execute(text("SELECT 1"))
    finally:
        for conn in conns:
            conn.close()


def _check_face_enrolment_schema():
    with engine.connect() as connection:
        try:
            # Validate every required column and backend read access without reading biometrics.
            connection.execute(select(FaceEnrolmentRequest).where(false()))
        except DBAPIError as error:
            raise RuntimeError(
                "Face enrolment database schema/access is not ready. From fyp-backend run "
                "venv\\Scripts\\python.exe -m alembic upgrade head, check the backend database "
                "role permissions, then restart using run_backend.bat."
            ) from error


def _check_face_photo_schema(bind=None):
    # Face check-in, registration and the student details page all select face_embeddings.photo_key.
    try:
        with (bind or engine).connect() as connection:
            connection.execute(select(FaceEmbedding.photo_key).where(false()))
            connection.execute(select(FacePhotoCleanup.__table__).where(false()))
    except DBAPIError as error:
        raise RuntimeError('Face photo database schema/access is not ready (migration f1a7c3d9e520); run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


def _check_alert_delivery_schema(bind=None):
    # Lecturer warning emails record their real delivery state in these columns (migration f2b8d4e6a731).
    try:
        with (bind or engine).connect() as connection:
            connection.execute(select(Alert.delivery_status, Alert.provider_message_id, Alert.failure_code, Alert.attempted_at).where(false()))
    except DBAPIError as error:
        raise RuntimeError('Alert delivery database schema is not ready (migration f2b8d4e6a731); run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


def _check_account_security_schema():
    try:
        with engine.connect() as connection:
            for model in (User, AuthSession, AuthFactor, AuthLoginChallenge, AuthAttempt, PushDevice, PushDelivery):
                connection.execute(select(model.__table__).where(false()))
    except DBAPIError as error:
        raise RuntimeError('Account security database schema/access is not ready; run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


def _check_semester_schema():
    try:
        with engine.connect() as connection:
            connection.execute(select(AcademicSemester.__table__).where(false()))
            connection.execute(select(Course.semester_id).where(false()))
            connection.execute(select(SemesterGroup.__table__).where(false()))   # Academic Model V2 (migration a3d5f7b9c1e2)
    except DBAPIError as error:
        raise RuntimeError('Semester database schema/access is not ready; run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


def _check_class_meeting_schema():
    try:
        with engine.connect() as connection:
            for table in (ClassMeeting, Course, TeachingRuleVersion, TeachingPlan, RiskScore, RiskUpdate):
                connection.execute(select(table.__table__).where(false()))
    except DBAPIError as error:
        raise RuntimeError('Timetable and At-Risk schema is not ready (migration e65f4d09a321); run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


def _check_feedback_severity_schema():
    # Admin-owned feedback severity reads student_feedback.priority_set_at (migration d8e3b5a1f7c2).
    try:
        with engine.connect() as connection:
            connection.execute(select(StudentFeedback.priority_set_at).where(false()))
    except DBAPIError as error:
        raise RuntimeError('Feedback database schema is not ready (migration d8e3b5a1f7c2); run venv\\Scripts\\python.exe -m alembic upgrade head before starting the backend.') from error


@asynccontextmanager
async def lifespan(app: FastAPI):
    trusted_proxy_ranges()  # Fail startup on unsafe proxy wildcard configuration.
    client_ip_source()  # Fail startup on an unknown CLIENT_IP_SOURCE instead of guessing how to read the address.
    # Password reset emails link to WEB_APP_URL; on Azure (WEBSITE_SITE_NAME is set there) a missing or localhost value would mail dead links.
    if os.getenv("WEBSITE_SITE_NAME") and "localhost" in (os.getenv("WEB_APP_URL") or "localhost"):
        logger.warning("WEB_APP_URL is not set to the public web address; password reset links will not open for students")
    await asyncio.to_thread(_check_face_enrolment_schema)
    await asyncio.to_thread(_check_face_photo_schema)
    await asyncio.to_thread(_check_alert_delivery_schema)
    await asyncio.to_thread(_check_account_security_schema)
    await asyncio.to_thread(_check_semester_schema)
    await asyncio.to_thread(_check_class_meeting_schema)
    await asyncio.to_thread(_check_feedback_severity_schema)
    tasks = [
        asyncio.create_task(_keep_pool_warm()),
        asyncio.create_task(_class_lifecycle_loop()),
        asyncio.create_task(_face_enrolment_expiry_loop()),
        asyncio.create_task(_ai_chat_retention_loop()),
        asyncio.create_task(listen_for_commits(_clear_server_response_cache)),
        asyncio.create_task(push_loop()),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="Smart Attendance API",
    version="1.0.0",
    description="Backend API for Smart Attendance System",
    lifespan=lifespan,
)

# CORS middleware configuration
allowed_origins_env = os.getenv("ALLOWED_ORIGINS")
if allowed_origins_env:
    allow_origins = [origin.strip() for origin in allowed_origins_env.split(",") if origin.strip()]
else:
    allow_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:5175",
        "http://127.0.0.1:5175",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
        "https://smartsystem.live",
    ]

origin_regex = r"https?://((localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?|.*\.up\.railway\.app)"
app.state.live_origins = allow_origins
app.state.live_origin_regex = origin_regex

app.add_middleware(ETagMiddleware)
app.add_middleware(AuditClientIPMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_origin_regex=origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # The AI Assistant's correlation id, so the web client can show it with an error.
    expose_headers=["X-Request-ID"],
)

# Register routers
app.include_router(auth.router)
app.include_router(account_security.router)
app.include_router(llm.router)
app.include_router(sessions.router)
app.include_router(students.router)
app.include_router(face_enrolment.router)
app.include_router(admin_students.router)
app.include_router(admin_staff.router)
app.include_router(admin_academic.router)
app.include_router(admin_lookup.router)
app.include_router(admin_records.router)
app.include_router(academic_calendar.router)
app.include_router(programme_groups.router)
app.include_router(admin_attendance.router)
app.include_router(admin_config.router)
app.include_router(student_self.router)
app.include_router(analytics.router)
app.include_router(lecturers.router)
app.include_router(admin_reports.router)
app.include_router(admin_reports.student_router)
app.include_router(admin_audit.router)
app.include_router(attendance_features.router)
app.include_router(medical_leave.router)
app.include_router(live_updates.router)

# Public announcements endpoint for home screen
@app.get("/public/logo")
def get_public_logo():
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT value FROM security_settings WHERE key = 'system_logo_base64'")).first()
        if row and row[0]:
            return {"logo_url": row[0]}
        url_row = db.execute(text("SELECT value FROM security_settings WHERE key = 'system_logo_url'")).first()
        if url_row and url_row[0] and "/storage/v1/object/public/assets/" not in url_row[0]:
            return {"logo_url": url_row[0]}
        # Nothing configured: the apps show their bundled emblem. The stock storage file (saslogo.png) is the previous logo.
        return {"logo_url": None}
    finally:
        db.close()

@app.get("/public/announcements", response_model=list)
def get_public_announcements():
    db = SessionLocal()
    try:
        from db.models import Announcement
        announcements = (
            db.query(Announcement).filter(Announcement.is_draft == False)  # noqa: E712
            .order_by(Announcement.created_at.desc()).all()
        )
        # Same serialiser as the authenticated views. This copy omitted faculty and
        # department, so the mobile login screen read them as null.
        return [announcement_dict(a) for a in announcements]
    finally:
        db.close()

# System languages endpoint reading single master languages.json
@app.get("/api/v1/system/languages")
def get_system_languages():
    import json
    local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "languages.json")
    root_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "languages.json")
    
    target_path = local_path if os.path.exists(local_path) else root_path
    if os.path.exists(target_path):
        with open(target_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"supportedLanguages": [], "translations": {}}

# Basic health check endpoint
@app.get("/")
def root():
    return {"status": "online", "message": "Smart Attendance API is running"}

@app.get("/health")
def health():
    """Health check endpoint for Azure App Service"""
    return {"status": "healthy"}

if __name__ == "__main__":
    import os

    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, proxy_headers=False)
