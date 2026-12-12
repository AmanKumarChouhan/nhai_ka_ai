"""Local browser workflows and API for DPR audits."""

from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import auth
from app.audit import Source, audit_package
from app.package_routes import package_router
from app.regulations import Corpus
from app.pilot_storage import data_dir, retention_days
from app.review import DECISION_LABELS, ReviewDecision, initialize, record_review, review_history

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
SOURCE_LABELS = {"schedule": "Technical schedule", "drawing": "Design drawing"}


def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Submit this form from the app's own pages.")


def local_path(target: str) -> str:
    """Only follow a sign-in redirect to a path on this site."""
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


def create_app(
    fixture_dir: Path = ROOT / "tests" / "fixtures",
    db_path: Path = ROOT / "data" / "reviews.sqlite3",
    require_login: bool = False,
    pilot: bool = False,
    demo_corpus: Corpus | None = None,
) -> FastAPI:
    """Build the app. With require_login, every page needs an account from `python -m app.auth`."""
    if pilot and (not require_login or demo_corpus is not None or not retention_days()
                  or not os.environ.get("DPR_DATA_DIR")
                  or os.environ.get("DPR_ENCRYPTED_VOLUME") != "1"):
        raise RuntimeError("Pilot mode requires authentication, document retention, and an explicitly configured encrypted volume.")
    if pilot and os.environ.get("DPR_CORPUS_PATH"):
        from app.verified_corpus import load_verified
        load_verified(Path(os.environ["DPR_CORPUS_PATH"]))
    users_db = db_path.with_name(f"{db_path.stem}-users.sqlite3")
    throttle = auth.Throttle()
    hosts = [host.strip() for host in os.environ.get("DPR_ALLOWED_HOSTS", "").split(",") if host.strip()]

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        sources: dict[Source, bytes] = {
            "schedule": (fixture_dir / "schedule.pdf").read_bytes(),
            "drawing": (fixture_dir / "drawing.pdf").read_bytes(),
        }
        application.state.sources = sources
        application.state.audit, application.state.previews = audit_package(sources)
        initialize(db_path)
        yield

    application = FastAPI(title="MargDrishti AI", lifespan=lifespan)
    application.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=APP_DIR / "templates")

    def notice(request: Request, status_code: int, title: str, message: str):
        return templates.TemplateResponse(request=request, name="notice.html", status_code=status_code,
                                          context={"title": title, "message": message})

    @application.middleware("http")
    async def account(request: Request, call_next):
        """Resolve the signed-in account and refuse requests its roles do not cover."""
        path = request.url.path
        request.state.user = None
        request.state.login = require_login
        request.state.pilot = pilot
        if pilot and request.url.scheme != "https":
            return JSONResponse({"detail": "HTTPS required."}, 400)
        request.state.can = lambda role: True
        if not require_login or path == "/login" or path.startswith("/static/"):
            return await call_next(request)
        api = path.startswith("/api/")
        user = await run_in_threadpool(auth.session_user, users_db, request.cookies.get(auth.COOKIE))
        if user is None:
            if api:
                return JSONResponse({"detail": "Sign in first."}, 401)
            target = f"?next={quote(path, safe='/')}" if request.method == "GET" and path != "/" else ""
            return RedirectResponse(f"/login{target}", status_code=303)
        role = auth.required_role(request.method, path)
        if role and not user.can(role):
            message = f"This needs the {role} role. Your account has: {', '.join(sorted(user.roles))}."
            if api:
                return JSONResponse({"detail": message}, 403)
            return notice(request, 403, "Your account cannot do this", message)
        request.state.user = user
        request.state.can = user.can
        response = await call_next(request)
        # Audit pages and downloads must not be served again from a cache after sign-out.
        response.headers["Cache-Control"] = "no-store"
        return response

    # Added last so the host check runs before anything else.
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts or ["127.0.0.1", "localhost"])

    def login_form(request: Request, target: str, error: str | None = None, status_code: int = 200):
        return templates.TemplateResponse(
            request=request, name="login.html", status_code=status_code,
            context={"next": local_path(target), "error": error,
                     "empty": not auth.list_users(users_db)})

    @application.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        if not require_login:
            return RedirectResponse("/", status_code=303)
        return login_form(request, next)

    @application.post("/login")
    def login(
        request: Request,
        username: Annotated[str, Form(max_length=40)],
        password: Annotated[str, Form(max_length=200)],
        next: Annotated[str, Form(max_length=300)] = "/",
    ):
        same_origin(request)
        if not require_login:
            return RedirectResponse("/", status_code=303)
        if throttle.blocked(username):
            return login_form(request, next, "Too many failed attempts. Wait five minutes and try again.", 429)
        user = auth.authenticate(users_db, username, password)
        throttle.record(username, user is not None)
        if user is None:
            return login_form(request, next, "That name and password do not match an active account.", 401)
        response = RedirectResponse(local_path(next), status_code=303)
        response.set_cookie(auth.COOKIE, auth.start_session(users_db, user), path="/",
                            max_age=auth.SESSION_HOURS * 3600, httponly=True, samesite="strict",
                            secure=pilot or request.url.scheme == "https")
        return response

    @application.post("/logout")
    def logout(request: Request):
        same_origin(request)
        auth.end_session(users_db, request.cookies.get(auth.COOKIE))
        response = RedirectResponse("/login" if require_login else "/", status_code=303)
        response.delete_cookie(auth.COOKIE, path="/")
        return response

    @application.get("/", response_class=HTMLResponse)
    def index(request: Request):
        if pilot:
            return RedirectResponse('/package-audit', status_code=303)
        audit = request.app.state.audit
        return templates.TemplateResponse(
            request=request,
            name="audit.html",
            context={
                "audit": audit,
                "history": review_history(db_path, audit.id),
                "labels": SOURCE_LABELS,
                "decisions": DECISION_LABELS,
            },
        )

    @application.get("/sources/{source}/highlight.png")
    def highlight(request: Request, source: Source):
        if pilot:
            raise HTTPException(404)
        preview = request.app.state.previews.get(source)
        if preview is None:
            raise HTTPException(404, "No unambiguous source highlight.")
        return Response(preview, media_type="image/png")

    @application.get("/sources/{source}/original.pdf")
    def original(request: Request, source: Source):
        if pilot:
            raise HTTPException(404)
        return Response(request.app.state.sources[source], media_type="application/pdf")

    @application.post("/audits/{audit_id}/review")
    def submit_review(
        request: Request, audit_id: str, review: Annotated[ReviewDecision, Form()]
    ):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Review submissions must come from the audit page.")
        audit = request.app.state.audit
        if pilot or audit_id != audit.id or audit.status != "fail":
            raise HTTPException(404, "No reviewable discrepancy for this audit.")
        record_review(db_path, audit_id, auth.signed(request, review))
        return RedirectResponse("/#review", status_code=303)

    application.include_router(package_router(templates, db_path, pilot=pilot, demo_corpus=demo_corpus))
    return application


# The served app asks for a sign-in unless DPR_AUTH=off. Tests and scripts that call
# create_app() themselves choose.
app = create_app(db_path=data_dir() / "reviews.sqlite3",
                 require_login=os.environ.get("DPR_AUTH", "on").strip().lower() != "off",
                 pilot=os.environ.get("DPR_PILOT") == "1")
