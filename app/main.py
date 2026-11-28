"""Dashboard and FastAPI API.

DEPLOY_MODE=local (default): a single trusted user on localhost.
DEPLOY_MODE=public: open to anyone (for example on Vercel); see app/public.py for the safeguards.
"""

import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.account_recovery import (
    ForgotPassword,
    ResetPassword,
    finish_password_reset,
    google_authorize_url,
    google_identity,
    google_user,
    reset_token_valid,
    start_password_reset,
)
from app.agents.ingestion import IngestionBusy, IngestionError, ingest_repository
from app.agents.question_answering import ask_codebase
from app.auth import (
    DEMO_ACCOUNTS,
    SESSION_COOKIE,
    AuthError,
    Credentials,
    DeleteAccount,
    SignUp,
    authenticate,
    clear_session_cookie,
    create_session,
    delete_account,
    end_session,
    ensure_demo_user,
    public_user,
    register,
    session_user,
    set_session_cookie,
)
from app.db import VISIBLE, Database, DatabaseError
from app.github_import import (
    GitHubImportError,
    GitHubImportRequest,
    commit_snapshot,
    default_name,
    estimate_seconds,
    fetch_snapshot,
    install_snapshot,
    parse_github_url,
    repository_lock,
    rollback_snapshot,
    snapshot_base,
)
from app.insights import InsightsNotFound, public, repository_insights, snapshot_source, unit_xray
from app.languages import language_catalog
from app.legal import privacy_html, terms_html
from app.llm import OFFLINE_NOTICE, AnnotationProvider, ProviderError, build_provider
from app.mailer import build_mailer, password_reset_message, send_quietly
from app.models import AskRequest, AskResponse, IngestionSummary
from app.parsing import ParseError
from app.public import (
    RateLimited,
    check_function_cap,
    check_rate,
    provider_for,
    prune_repositories,
    uses_own_key,
)
from app.retrieval import ProfileMismatch, RepositoryNotFound
from app.security import LocalAPIMiddleware
from app.settings import PROJECT_ROOT, ConfigurationError, Settings
from app.simulation import simulate, simulation_markdown
from app.uploads import DirectoryUpload, UploadBodyLimitMiddleware, ingest_upload

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPO_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$"


class IngestRequest(BaseModel):
    folder: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    force: bool = False


class ReindexRequest(BaseModel):
    repository: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class SimulateRequest(BaseModel):
    model_config = {"extra": "forbid"}
    target: str = Field(min_length=3, max_length=200, description="Map node id: res:<id>, table:<name> or a function id")
    scenario: Literal["outage", "latency", "schema_change", "bad_data"] = "outage"
    max_depth: int = Field(default=6, ge=1, le=10)


class DemoLogin(BaseModel):
    model_config = {"extra": "forbid"}
    account: Literal["demo", "reviewer"] = "demo"


# Routes reachable without an account when sign-in is required (the sign-in page itself and its assets).
OPEN_PATHS = {"/api/health", "/api/auth/session", "/api/auth/login", "/api/auth/signup", "/api/auth/demo",
              "/api/auth/logout", "/api/auth/forgot", "/api/auth/reset", "/api/auth/reset/check"}


def create_app(
    settings: Settings | None = None,
    database: Database | None = None,
    provider: AnnotationProvider | None = None,
) -> FastAPI:
    config = settings or Settings()
    db = database or Database(config)
    owns_provider = provider is None

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        db.initialize()
        configured_provider = provider if provider is not None else build_provider(config)
        application.state.provider = configured_provider
        application.state.mailer = build_mailer(config)  # None until email is configured
        try:
            yield
        finally:
            if owns_provider:
                configured_provider.close()

    application = FastAPI(
        title="CodePrism", version="0.4.0",
        description="Multi-perspective vector annotations for intent-routed code search and impact analysis.",
        lifespan=lifespan,
    )
    application.add_middleware(
        UploadBodyLimitMiddleware, max_bytes=config.max_upload_bytes + 65_536,
    )
    application.add_middleware(LocalAPIMiddleware, trust_forwarded_proto=config.public)
    application.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver", *config.public_hosts],
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        # Sign-in gate: with accounts on, every API call except the auth endpoints needs a valid session.
        if config.login_required and request.url.path.startswith("/api/") and request.url.path not in OPEN_PATHS:
            user = session_user(db, request)
            if user is None:
                return JSONResponse(status_code=401, content={"detail": "Sign in to continue.", "auth": True},
                                    headers={"Cache-Control": "no-store"})
            request.state.user = user
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path in {"/", "/privacy", "/terms"} or request.url.path.startswith("/static/"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            )
        return response

    @application.exception_handler(DatabaseError)
    @application.exception_handler(ConfigurationError)
    def configuration_error(request: Request, exc: Exception):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @application.exception_handler(psycopg.Error)
    def postgres_error(request: Request, exc: Exception):
        return JSONResponse(status_code=503, content={"detail": "PostgreSQL operation failed; check the server/schema."})

    @application.exception_handler(ParseError)
    def parse_error(request: Request, exc: Exception):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(ProviderError)
    def provider_error(request: Request, exc: Exception):
        if getattr(exc, "quota", False):
            # Quota/rate limit: a friendly, actionable message (the UI offers the optional API key box).
            own = uses_own_key(request)
            return JSONResponse(status_code=429, content={"detail": (
                "Your Gemini key has hit its rate limit or daily quota. Wait a minute and try again."
                if own else
                "The shared Gemini key has hit its free-tier limit. Wait a minute and try again, or paste "
                "your own free Gemini key in Settings → API key (get one at aistudio.google.com/apikey)."
            ), "quota": True, "own_key": own})
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @application.exception_handler(IngestionError)
    @application.exception_handler(IngestionBusy)
    @application.exception_handler(ProfileMismatch)
    def conflict(request: Request, exc: Exception):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(RepositoryNotFound)
    @application.exception_handler(InsightsNotFound)
    def not_found(request: Request, exc: Exception):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @application.exception_handler(GitHubImportError)
    def github_error(request: Request, exc: Exception):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.get("/privacy", include_in_schema=False)
    def privacy_page():
        return HTMLResponse(privacy_html(config), headers={"Cache-Control": "no-cache"})

    @application.get("/terms", include_in_schema=False)
    def terms_page():
        return HTMLResponse(terms_html(config), headers={"Cache-Control": "no-cache"})

    @application.get("/", include_in_schema=False)
    def dashboard():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    # ---- Accounts --------------------------------------------------------------------------------------
    def viewer(request: Request):
        """The signed-in account id that scopes every project lookup, or None when accounts are off."""
        user = getattr(request.state, "user", None)
        return user["id"] if user is not None else None

    def secure_cookies(request: Request) -> bool:
        return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

    def signed_in(request: Request, user: dict) -> JSONResponse:
        response = JSONResponse({"user": public_user(user)})
        set_session_cookie(response, create_session(db, user["id"]), secure_cookies(request))
        return response

    @application.get("/api/auth/session")
    def auth_session(request: Request):
        user = session_user(db, request) if config.login_required else None
        return {"required": config.login_required, "user": public_user(user) if user else None,
                "demo_accounts": [{"id": key.split("@")[0], "email": key, "name": name, "password": password}
                                  for key, (name, password) in DEMO_ACCOUNTS.items()] if config.login_required else [],
                "google": config.login_required and config.google_enabled,
                "password_reset": config.login_required and config.email_backend is not None}

    @application.post("/api/auth/signup")
    def auth_signup(body: SignUp, request: Request):
        if not config.login_required:
            raise HTTPException(status_code=404, detail="Accounts are not enabled on this installation.")
        check_rate(db, request, config, "auth")
        return signed_in(request, register(db, body))

    @application.post("/api/auth/login")
    def auth_login(body: Credentials, request: Request):
        if not config.login_required:
            raise HTTPException(status_code=404, detail="Accounts are not enabled on this installation.")
        check_rate(db, request, config, "auth")
        return signed_in(request, authenticate(db, body))

    @application.post("/api/auth/demo")
    def auth_demo(body: DemoLogin, request: Request):
        if not config.login_required:
            raise HTTPException(status_code=404, detail="Accounts are not enabled on this installation.")
        email = next(key for key in DEMO_ACCOUNTS if key.startswith(body.account + "@"))
        return signed_in(request, ensure_demo_user(db, email))

    @application.post("/api/auth/logout")
    def auth_logout(request: Request):
        end_session(db, request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"ok": True})
        clear_session_cookie(response, secure_cookies(request))
        return response

    # ---- Forgot password (active once an email backend is configured) -------------------------------------
    def site_url(request: Request) -> str:
        """Base URL for links in emails and the Google redirect. PUBLIC_BASE_URL wins; otherwise the address the
        visitor is using (the Host header is already restricted by TrustedHostMiddleware)."""
        if config.public_base_url.strip():
            return config.public_base_url.strip().rstrip("/")
        scheme = request.url.scheme
        if config.public and request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https":
            scheme = "https"
        return f"{scheme}://{request.headers.get('host', request.url.netloc)}"

    def require_email():
        if not config.login_required or config.email_backend is None:
            raise HTTPException(status_code=404, detail="Password reset by email is not set up on this site yet.")

    @application.post("/api/auth/forgot")
    def auth_forgot(body: ForgotPassword, request: Request, background: BackgroundTasks):
        """Email a reset link. Always the same reply, so it never reveals whether an address has an account."""
        require_email()
        check_rate(db, request, config, "auth")
        started = start_password_reset(db, config, body.email)
        if started is not None:
            user, token = started
            link = f"{site_url(request)}/?reset={token}"
            background.add_task(send_quietly, request.app.state.mailer,
                                password_reset_message(user["email"], user["display_name"], link,
                                                       config.password_reset_minutes))
        return {"ok": True, "detail": "If an account uses that email, a reset link is on its way. "
                                      f"It works once and expires in {config.password_reset_minutes} minutes."}

    @application.get("/api/auth/reset/check")
    def auth_reset_check(token: str = Query(min_length=20, max_length=100)):
        require_email()
        return {"valid": reset_token_valid(db, token)}

    @application.post("/api/auth/reset")
    def auth_reset(body: ResetPassword, request: Request):
        """Set a new password from an emailed link, sign out every other session, and sign in here."""
        require_email()
        check_rate(db, request, config, "auth")
        return signed_in(request, finish_password_reset(db, body))

    # ---- Google sign-in (active once GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set) ---------------------
    # These live outside /api/ on purpose: Google sends the browser back with a cross-site navigation, which the
    # /api/ same-origin guard would (correctly) refuse. They only ever redirect; they never return data.
    def google_redirect_uri(request: Request) -> str:
        return f"{site_url(request)}/auth/google/callback"

    @application.get("/auth/google/start", include_in_schema=False)
    def google_start(request: Request):
        if not (config.login_required and config.google_enabled):
            return RedirectResponse("/?auth_error=google_off", status_code=303)
        return RedirectResponse(google_authorize_url(db, config, google_redirect_uri(request)), status_code=303)

    @application.get("/auth/google/callback", include_in_schema=False)
    def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        if not (config.login_required and config.google_enabled):
            return RedirectResponse("/?auth_error=google_off", status_code=303)
        if error or not code or not state:
            return RedirectResponse("/?auth_error=google_cancelled", status_code=303)
        try:
            check_rate(db, request, config, "auth")
            identity = google_identity(db, config, code, state, google_redirect_uri(request))
            user = google_user(db, identity)
        except (AuthError, RateLimited) as exc:
            reason = "google_reserved" if getattr(exc, "status_code", 0) == 409 else "google_failed"
            return RedirectResponse(f"/?auth_error={reason}", status_code=303)
        response = RedirectResponse("/", status_code=303)
        set_session_cookie(response, create_session(db, user["id"]), secure_cookies(request))
        return response

    def user_folders(user_id) -> list[Path]:
        """Per-account snapshot folders (uploads and GitHub imports) that belong only to ``user_id``."""
        uploads = config.data_dir / "uploads"
        return [uploads / "users" / str(user_id), uploads / "github" / "users" / str(user_id)]

    @application.delete("/api/auth/account")
    def auth_delete_account(body: DeleteAccount, request: Request):
        """Delete the signed-in account and everything private to it. Shared projects are kept."""
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        check_rate(db, request, config, "auth")
        deleted = delete_account(db, user, body)
        for folder in user_folders(user["id"]):
            shutil.rmtree(folder, ignore_errors=True)
        response = JSONResponse({"ok": True, "deleted_projects": deleted})
        clear_session_cookie(response, secure_cookies(request))
        return response

    @application.delete("/api/repos/{repo}")
    def delete_project(repo: str, request: Request):
        """Delete one of the caller's own projects. Shared projects cannot be deleted from the web app."""
        owner = viewer(request)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT id, root_path FROM assistant.repositories WHERE name = %s AND owner_id IS NOT DISTINCT FROM %s",
                (repo, owner)).fetchone() if owner else None
            if row is None:
                shared = conn.execute("SELECT 1 FROM assistant.repositories r WHERE r.name = %(name)s AND "
                                      f"{VISIBLE}", {"name": repo, "viewer": owner}).fetchone()
                if shared:
                    raise HTTPException(status_code=403, detail=(
                        "Shared projects are available to everyone and cannot be deleted."))
                raise RepositoryNotFound("Repository was not found.")
            conn.execute("DELETE FROM assistant.repositories WHERE id = %s", (row["id"],))
        root = Path(row["root_path"]).resolve()
        if any(folder.resolve() in root.parents for folder in user_folders(owner)):
            shutil.rmtree(root.parent if root.name == "current" else root, ignore_errors=True)
        return {"ok": True, "deleted": repo}

    @application.exception_handler(AuthError)
    def auth_error(request: Request, exc: AuthError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @application.get("/api/health")
    def health(request: Request):
        active_provider = request.app.state.provider
        with db.connect() as conn:
            return {
                "ready": True, **db.server_info(conn), "configured_provider": active_provider.profile.provider,
                "annotation_model": active_provider.profile.annotation_model,
                "embedding_model": active_provider.profile.embedding_model,
                "dimensions": active_provider.profile.dimensions, "profile_id": active_provider.profile.id,
                "max_upload_bytes": config.max_upload_bytes,
                "github_import": config.github_import_enabled,
                "deploy_mode": config.deploy_mode,
                "local_folders": not config.public,
                "max_functions": config.public_max_functions if config.public else None,
                "languages": language_catalog(),
                "notice": OFFLINE_NOTICE if active_provider.profile.provider == "offline" else f"{active_provider.profile.provider.title()} configured; no API call is made by this health check.",
            }

    def allowed_local_folder(folder: str | Path) -> Path:
        path = Path(folder).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        resolved = path.resolve()
        if not (resolved.is_relative_to(config.ingest_root) or resolved.is_relative_to(config.data_dir / "uploads")):
            raise HTTPException(status_code=403, detail="Folder is outside INGEST_ROOT.")
        return path

    @application.post("/api/ingest", response_model=IngestionSummary)
    def ingest(body: IngestRequest, request: Request):
        if config.public:
            raise HTTPException(status_code=403, detail=(
                "Indexing a server folder is disabled on the public site. Use Add code → GitHub URL or Upload a folder."))
        if re.match(r"\s*(https?://)?(www\.)?github\.com/|\s*git@github\.com:", body.folder, re.I):
            raise HTTPException(status_code=400, detail=(
                "That is a GitHub URL, not a local folder. Use Add code → GitHub URL, "
                "or POST it to /api/ingest-github."))
        return ingest_repository(
            allowed_local_folder(body.folder), db, request.app.state.provider,
            name=body.name, force=body.force, settings=config, owner_id=viewer(request),
        )

    @application.post("/api/ingest-upload", response_model=IngestionSummary)
    def upload(body: DirectoryUpload, request: Request):
        check_rate(db, request, config, "import")
        try:
            owner = viewer(request)
            summary = ingest_upload(body, db, provider_for(request, config), config, owner_id=owner)
            prune_repositories(db, config, owner)
            return summary
        except ValueError as exc:
            if isinstance(exc, ParseError):
                raise
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/ingest-github")
    def ingest_github(body: GitHubImportRequest, request: Request):
        """Import a public GitHub repository (or /tree/<ref>/<folder>) by URL.

        ``dry_run`` downloads and counts without annotating, so the browser can show the
        function count and estimated time before any source is sent to the AI provider.
        """
        if not config.github_import_enabled:
            raise HTTPException(status_code=403, detail="GitHub import is disabled (GITHUB_IMPORT_ENABLED=false).")
        provider = provider_for(request, config)
        owner = viewer(request)
        if not body.dry_run:
            check_rate(db, request, config, "import")
        target = parse_github_url(body.url)
        name = body.name or default_name(target)
        lock = repository_lock(f"{owner or 'shared'}:{name}")
        if not lock.acquire(blocking=False):
            raise IngestionBusy(f"'{name}' is already being imported. Retry when it finishes.")
        try:
            with db.connect() as conn:
                # Only this account's own copy counts as "already indexed"; a shared project of the same name
                # (or someone else's private copy) is never written to.
                existing = conn.execute(
                    "SELECT root_path FROM assistant.repositories WHERE name = %(name)s AND "
                    + ("owner_id = %(owner)s" if owner else "owner_id IS NULL"),
                    {"name": name, "owner": owner},
                ).fetchone()
            expected_root = (snapshot_base(config, name, owner) / "current").resolve()
            if existing and Path(existing["root_path"]).resolve() != expected_root:
                raise IngestionError(f"Project name '{name}' is already used by another folder. Choose another name.")
            snapshot = fetch_snapshot(body.model_copy(update={"name": name}), config, owner_id=owner)
            report = {key: value for key, value in snapshot["report"].items() if key != "skipped_unparsable"}
            report["skipped_unparsable"] = snapshot["report"]["skipped_unparsable"][:25]
            report["skipped_unparsable_count"] = len(snapshot["report"]["skipped_unparsable"])
            preview = {
                "repository_name": name, "source": snapshot["source"], "report": report,
                "provider": provider.profile.provider, "already_indexed": existing is not None,
                "estimated_seconds": estimate_seconds(report["functions"], provider.profile.provider, config),
                "max_functions": config.public_max_functions if config.public else None,
            }
            if body.dry_run:
                shutil.rmtree(snapshot["staging"], ignore_errors=True)
                return {"dry_run": True, **preview}
            try:
                check_function_cap(report["functions"], config)
            except HTTPException:
                shutil.rmtree(snapshot["staging"], ignore_errors=True)
                raise
            current, backup = install_snapshot(snapshot)
            try:
                summary = ingest_repository(current, db, provider, name=name, settings=config, owner_id=owner)
            except BaseException:
                rollback_snapshot(current, backup)
                raise
            commit_snapshot(current, backup)
            prune_repositories(db, config, owner)
            return {"dry_run": False, **preview, **summary.model_dump(mode="json")}
        finally:
            lock.release()

    @application.post("/api/reindex", response_model=IngestionSummary)
    def reindex(body: ReindexRequest, request: Request):
        if config.public:
            raise HTTPException(status_code=403, detail=(
                "Re-indexing is not available on the public site. Import the repository again from its GitHub URL."))
        with db.connect() as conn:
            repo_id = db.resolve_repository_id(conn, body.repository, viewer(request))
            repo = conn.execute(
                "SELECT root_path, owner_id FROM assistant.repositories WHERE id = %s", (repo_id,),
            ).fetchone() if repo_id else None
        if repo is None:
            raise RepositoryNotFound("Repository was not found.")
        # Re-indexing keeps the project's owner: a shared project stays shared, a private one stays private.
        return ingest_repository(
            allowed_local_folder(repo["root_path"]), db, request.app.state.provider,
            name=body.repository, settings=config, owner_id=repo["owner_id"],
        )

    @application.post("/api/ask", response_model=AskResponse)
    def ask(body: AskRequest, request: Request):
        check_rate(db, request, config, "ask")
        return ask_codebase(body, db, provider_for(request, config), viewer(request))

    @application.get("/api/stats")
    def stats(request: Request):
        data = db.stats(viewer(request))
        for repository in data["repositories"]:
            repository["source"] = snapshot_source(repository.pop("root_path"), config.data_dir)
        return {
            "configured_provider": request.app.state.provider.profile.provider,
            "configured_profile_id": request.app.state.provider.profile.id, **data,
        }

    @application.get("/api/code-units")
    def list_units(
        request: Request,
        repo: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        return {"items": db.list_units(repo, limit, offset, viewer(request)), "limit": limit, "offset": offset}

    @application.get("/api/code-units/{unit_id}")
    def get_unit(unit_id: UUID, request: Request, include_vectors: bool = False):
        unit = db.get_unit(unit_id, include_vectors, viewer(request))
        if unit is None:
            raise HTTPException(status_code=404, detail="Code unit not found.")
        return unit

    @application.get("/api/code-units/{unit_id}/xray")
    def get_xray(unit_id: UUID, request: Request):
        """Static X-ray, perspective diff and annotation grounding for one function."""
        unit = db.get_unit(unit_id, viewer=viewer(request))
        if unit is None:
            raise HTTPException(status_code=404, detail="Code unit not found.")
        try:
            return unit_xray(db, unit, viewer(request))
        except (SyntaxError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="This function could not be statically analysed.") from exc

    @application.get("/api/resolve-unit")
    def resolve_unit(
        request: Request,
        repo: str = Query(pattern=REPO_NAME),
        qualname: str = Query(min_length=1, max_length=500),
        file: str = Query(default="", max_length=500),
    ):
        """Find a function by repository/file/qualname, the stable key used in share links."""
        matches = db.find_units(repo, file, qualname, viewer(request))
        if not matches:
            raise HTTPException(status_code=404, detail="That function is not in the current index of this project.")
        return {"items": matches}

    def insights(repo: str, request: Request) -> dict:
        return repository_insights(db, repo, viewer(request))

    @application.get("/api/repos/{repo}/graph")
    def graph(request: Request, repo: str = PathParam(pattern=REPO_NAME)):
        return public(insights(repo, request), "graph")

    @application.get("/api/repos/{repo}/summary")
    def summary(request: Request, repo: str = PathParam(pattern=REPO_NAME)):
        return public(insights(repo, request), "summary")

    @application.get("/api/repos/{repo}/playbooks")
    def playbooks(request: Request, repo: str = PathParam(pattern=REPO_NAME)):
        return public(insights(repo, request), "playbooks")

    @application.post("/api/repos/{repo}/simulate")
    def simulate_change(body: SimulateRequest, request: Request, repo: str = PathParam(pattern=REPO_NAME)):
        """Simulate an outage/slowdown/contract change of a service, table or function.

        Static and instant (no model call): traverses every function whose architecture annotation
        or raw source references the target, follows callers through the call graph, and returns the
        cascading error chain, each step's stored errors/behavior annotations and a scored risk.
        """
        result = insights(repo, request)
        try:
            return {"repository": repo, "fingerprint": result["fingerprint"],
                    **simulate(result["_context"], body.target, body.scenario, body.max_depth)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="That service, table or function is not on this project's map.") from exc

    @application.post("/api/repos/{repo}/simulate.md", response_class=PlainTextResponse)
    def simulate_markdown(body: SimulateRequest, request: Request, repo: str = PathParam(pattern=REPO_NAME)):
        result = insights(repo, request)
        try:
            data = simulate(result["_context"], body.target, body.scenario, body.max_depth)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="That service, table or function is not on this project's map.") from exc
        return PlainTextResponse(simulation_markdown(data, repo), media_type="text/markdown")

    @application.get("/api/repos/{repo}/playbooks.md", response_class=PlainTextResponse)
    def playbooks_markdown(request: Request, repo: str = PathParam(pattern=REPO_NAME),
                           playbook: str | None = Query(default=None, max_length=200)):
        result = insights(repo, request)
        books = [book for book in result["playbooks"] if playbook in (None, book["id"])]
        if not books:
            raise HTTPException(status_code=404, detail="Playbook not found.")
        header = f"# Failure and incident playbooks: {repo}\n\n" if playbook is None else ""
        return PlainTextResponse(header + "\n".join(book["markdown"] for book in books), media_type="text/markdown")

    application.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")
    return application


app = create_app()
