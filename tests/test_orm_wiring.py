"""Impact analysis on ORM / dependency-injection / task-queue code (the patterns of a typical FastAPI service).

Built from the failures found when evaluating on shiningflash/fastapi-backend-starter-kit
(docs/evaluation/fastapi-backend-starter-kit/): SQLAlchemy models as tables, `Depends(...)` wiring, Celery `.delay()`
enqueues with a Redis broker, fastapi_mail as SMTP, startup DDL, and "docs say it is used but no code was
recognised" being reported as unknown instead of low.
"""

import textwrap
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.insights import build_insights
from app.llm import OfflineProvider
from app.orm import crud_models, injected_dependencies, orm_table_uses, orm_tables, task_broker
from app.parsing import parse_repository
from app.simulation import simulate

FILES = {
    "README.md": "# Shop\n\nUses PostgreSQL, Redis (Celery broker), SMTP mail server and Elasticsearch for search.\n",
    "main.py": """
        from contextlib import asynccontextmanager
        from fastapi import FastAPI
        from app.db import engine
        from app.models import Base

        @asynccontextmanager
        async def lifespan(app):
            Base.metadata.create_all(bind=engine)
            yield

        app = FastAPI(lifespan=lifespan)
    """,
    "app/__init__.py": "",
    "app/db.py": """
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        engine = create_engine("postgresql://app@db/shop")
        SessionLocal = sessionmaker(bind=engine)

        def get_db():
            db = SessionLocal()
            try:
                yield db
            finally:
                db.close()
    """,
    "app/models.py": """
        from sqlalchemy import Column, Integer, String
        from sqlalchemy.orm import declarative_base

        Base = declarative_base()

        class User(Base):
            __tablename__ = "users"
            id = Column(Integer, primary_key=True)
            email = Column(String)

        class Invitation(Base):
            __tablename__ = "invitations"
            id = Column(Integer, primary_key=True)
            email = Column(String)
    """,
    "app/crud.py": """
        from sqlalchemy.orm import Session
        from app.models import Invitation, User

        class CRUDBase:
            def __init__(self, model):
                self.model = model

            def create(self, db: Session, obj_in):
                obj = self.model(**obj_in)
                db.add(obj)
                db.commit()
                return obj

        user_crud = CRUDBase(User)
        invitation_crud = CRUDBase(Invitation)
    """,
    "app/mail.py": """
        from fastapi_mail import FastMail, MessageSchema, ConnectionConfig

        conf = ConnectionConfig(MAIL_SERVER="smtp.example.com")

        async def send_email_async(subject, email_to):
            try:
                await FastMail(conf).send_message(MessageSchema(subject=subject, recipients=[email_to]))
            except Exception:
                raise Exception("Email Service Down")
    """,
    "app/worker.py": """
        import asyncio
        from celery import Celery
        from app.mail import send_email_async

        celery = Celery(__name__)
        celery.conf.broker_url = "redis://localhost:6379"

        @celery.task
        def send_email_task(subject, email_to):
            asyncio.run(send_email_async(subject, email_to))

        @celery.task(autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
        def send_digest_task(email_to):
            asyncio.run(send_email_async("Digest", email_to))
    """,
    "app/auth.py": """
        from fastapi import Depends
        from sqlalchemy.orm import Session
        from app.db import get_db
        from app.models import User

        def get_current_user(db: Session = Depends(get_db)):
            return db.query(User).first()

        def grant_role(email, role, db: Session = Depends(get_db)):
            pass  # placeholder: never touches db
    """,
    "app/api.py": """
        from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
        from sqlalchemy.orm import Session
        from app.auth import get_current_user, grant_role
        from app.crud import invitation_crud
        from app.db import get_db
        from app.mail import send_email_async
        from app.worker import send_digest_task, send_email_task

        router = APIRouter()

        @router.post("/invite")
        def invite(email: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
            invitation_crud.create(db=db, obj_in={"email": email})
            try:
                send_email_task.delay(
                    subject="Invitation to Join",
                    email_to=email,
                )
            except Exception:
                raise HTTPException(status_code=500, detail="Failed to send email")
            return {"ok": True}

        @router.get("/health")
        def health():
            return {"status": "ok"}

        @router.post("/digest")
        def digest(email: str):
            send_digest_task.delay(email)
            return {"queued": True}

        @router.post("/notify")
        def notify(email: str, background_tasks: BackgroundTasks):
            background_tasks.add_task(send_email_async, "Hello", email)
            return {"ok": True}

        def queue_welcome(background_tasks, email):
            background_tasks.add_task(send_email_async, "Welcome", email)

        @router.post("/welcome")
        def welcome(email: str, background_tasks: BackgroundTasks):
            queue_welcome(background_tasks, email)
            return "Success"

        @router.post("/blog")
        def create_post(title: str, user=Depends(get_current_user)):
            return {"title": title}

        @router.post("/roles")
        def add_role(email: str, db: Session = Depends(get_db)):
            grant_role(email, "admin", db)
            return {"ok": True}
    """,
}


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("ormapp")
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip())
    return root


@pytest.fixture(scope="module")
def ctx(project):
    parsed = parse_repository(project)
    provider = OfflineProvider()
    units = []
    for unit in parsed.units:
        notes = provider.generate_perspectives(unit)
        units.append({
            "id": uuid.uuid4(), "file_path": unit.file_path, "qualname": unit.qualname, "language": unit.language,
            "start_line": unit.start_line, "end_line": unit.end_line, "source_code": unit.source_code,
            "source_sha256": unit.source_sha256, "context_text": unit.context_text, "context_sha256": unit.context_sha256,
            "architecture_text": notes.architecture, "errors_text": notes.errors, "behavior_text": notes.behavior,
        })
    repository = {"id": uuid.uuid4(), "name": "orm", "root_path": str(project), "active_profile_id": "p",
                  "last_ingested_at": datetime.now(UTC), "provider": "offline", "annotation_model": "m"}
    return build_insights(repository, units, Path("/tmp/no-data"))["_context"]


def names(result):
    return {item["qualname"]: item for item in result["affected"]}


def fid(ctx, qualname):
    return next(node_id for node_id, node in ctx["nodes"].items() if node.get("qualname") == qualname)


def test_orm_helpers():
    assert orm_table_uses('db.query(User).filter(User.email == "Invitation to Join")\n', 10, {"User": "users", "Invitation": "invitations"}) \
        == {"users": {"lines": [10], "ops": ["SELECT"]}}  # model words inside strings are not uses
    assert crud_models("Module bindings (static, not executed):\nuser_crud = CRUDBase(User)\n") == {"user_crud": "User"}
    assert [name for name, _ in injected_dependencies("def f(db=Depends(get_db), u=Security(auth.current)):\n")] \
        == ["get_db", "auth.current"]
    assert task_broker("Module bindings (static, not executed):\ncelery.conf.broker_url = 'redis://x'\n") == "redis"


def test_orm_models_become_tables(project, ctx):
    assert orm_tables(str(project)) == {"User": "users", "Invitation": "invitations"}
    assert {"table:users", "table:invitations"} <= set(ctx["nodes"])
    assert ctx["nodes"]["res:database"]["label"].endswith("(via ORM)")


def test_database_outage_follows_orm_depends_and_startup(ctx):
    result = simulate(ctx, "res:database", "outage")
    affected = names(result)
    # Session work, CRUD helpers, and the route that only gets its session through Depends(get_db).
    assert {"get_db", "CRUDBase.create", "get_current_user", "invite", "lifespan"} <= set(affected)
    assert "health" not in affected
    assert any("will not start" in line for line in result["user_impact"])


def test_config_named_engine_and_orm_node_are_the_same_server(ctx):
    assert ctx["nodes"]["res:database"]["engine"] == "postgresql"
    assert "res:postgresql" in ctx["nodes"]  # named by the README and the connection URL
    via_orm = set(names(simulate(ctx, "res:database", "outage")))
    via_config = simulate(ctx, "res:postgresql", "outage")
    assert via_config["risk"]["level"] != "unknown"
    assert via_orm <= set(names(via_config))


def test_docs_are_not_counted_as_users_and_one_database_playbook(project, ctx):
    from app.insights import build_insights as rebuild  # summary/playbooks come from the same build
    nodes = ctx["nodes"]
    assert nodes["res:postgresql"]["direct_functions"] == 0  # only the README names it directly
    assert nodes["res:postgresql"]["doc_references"] >= 1
    assert nodes["res:database"]["direct_functions"] >= 4
    full = rebuild({"id": uuid.uuid4(), "name": "orm", "root_path": str(project), "active_profile_id": "p",
                    "last_ingested_at": datetime.now(UTC), "provider": "offline", "annotation_model": "m"},
                   ctx["units"], Path("/tmp/no-data"))
    titles = [book["title"] for book in full["playbooks"] if book["kind"] == "incident"]
    assert sum("PostgreSQL" in title or "Database" in title for title in titles) == 1, titles
    labels = [dep["label"] for dep in full["summary"]["dependencies"]]
    assert "PostgreSQL" not in labels and "PostgreSQL (via ORM)" in labels
    assert "Elasticsearch" not in full["summary"]["headline"]  # named only in docs: not "talks to"


def test_crud_instance_calls_hit_the_bound_models_table(ctx):
    result = simulate(ctx, "table:invitations", "schema_change")
    assert "invite" in names(result)  # via invitation_crud = CRUDBase(Invitation)


def test_depends_wiring_reaches_routes(ctx):
    result = simulate(ctx, fid(ctx, "get_current_user"), "schema_change")
    assert "invite" in names(result)
    assert result["risk"]["level"] != "unknown"
    assert not any(spot["kind"] == "no_callers" for spot in result["blind_spots"])


def test_broker_outage_hits_the_enqueuing_caller_and_sees_its_handler(ctx):
    result = simulate(ctx, "res:redis", "outage")
    invite = names(result)["invite"]
    assert invite["outcome"]["verdict"] == "converts" and invite["outcome"]["status"] == 500
    assert invite["outcome"]["partial_write"] == ["invitations"]  # committed before .delay() failed


def test_mail_outage_is_silent_for_enqueuers(ctx):
    result = simulate(ctx, "res:smtp", "outage")
    affected = names(result)
    assert {"send_email_async", "send_email_task", "invite"} <= set(affected)
    assert affected["invite"]["outcome"]["verdict"] == "deferred"
    assert result["counts"]["deferred"] == 5  # invite, digest (queued); notify, queue_welcome, welcome (background)
    assert any(line.startswith("Silent failure") for line in result["user_impact"])
    assert any(chain["ends"] == "deferred" for chain in result["chains"])


def test_documented_but_unrecognised_dependency_is_unknown_not_low(ctx):
    # The README says Elasticsearch is used; no code that uses it is recognised.
    search = next((node_id for node_id, node in ctx["nodes"].items() if node.get("resource") == "elasticsearch"), None)
    if search is None:
        pytest.skip("elasticsearch not on the map (only docs mention it)")
    result = simulate(ctx, search, "outage")
    assert result["risk"]["level"] == "unknown"
    assert result["risk"]["confidence"]["level"] == "low"
    assert result["blind_spots"][0]["kind"] == "unseen_usage"


# --- The three gaps found on the real-repo evaluation -------------------------------------------

def test_retry_policy_is_read_and_reported_for_queued_work(ctx):
    result = simulate(ctx, "res:smtp", "outage")
    affected = names(result)
    digest, invite = affected["digest"]["outcome"], affected["invite"]["outcome"]
    assert digest["verdict"] == invite["verdict"] == "deferred"
    assert digest["retry"] == {"autoretry_for": "(Exception,)", "retry_backoff": "True", "max_retries": "5"}
    assert "retries automatically" in digest["text"]
    assert invite["retry"] is None and "No retry policy is visible" in invite["text"]
    assert any(line.startswith("Retries:") and "/digest" in line for line in result["user_impact"])


def test_background_tasks_run_after_the_response(ctx):
    result = simulate(ctx, "res:smtp", "outage")
    notify = names(result)["notify"]["outcome"]
    assert notify["verdict"] == "background"  # `background_tasks.add_task(send_email_async, ...)`
    assert "HTTP POST /notify" not in " ".join(line for line in result["user_impact"] if line.startswith("Unhandled"))
    assert any("/notify" in line for line in result["user_impact"] if line.startswith("Silent failure"))
    # A route that calls a helper which schedules the work (route -> helper -> add_task) is silent too.
    assert names(result)["welcome"]["outcome"]["verdict"] == "background"
    assert all("/welcome" not in line for line in result["user_impact"] if line.startswith("Unhandled"))


def test_injected_but_unused_dependency_is_a_gate_for_data_changes(ctx):
    # create_post declares `user=Depends(get_current_user)` but never reads `user`.
    data = names(simulate(ctx, fid(ctx, "get_current_user"), "schema_change"))
    assert data["create_post"]["outcome"]["verdict"] == "gate"
    # ...but an outage of the dependency still fails the handler (the framework runs it per request).
    outage = names(simulate(ctx, fid(ctx, "get_current_user"), "outage"))
    assert outage["create_post"]["outcome"]["verdict"] == "propagates"
    assert "without using the value" in outage["create_post"]["outcome"]["text"]


def test_depends_default_is_inert_when_called_directly(ctx):
    # grant_role(email, role, db=Depends(get_db)) is CALLED by add_role, never resolved by FastAPI, and its
    # body is `pass`: a database outage does not run anything in it.
    grant = fid(ctx, "grant_role")
    injected = [edge for edge in ctx["edges"] if edge["source"] == grant and edge["kind"] == "calls"]
    assert not injected
    assert "grant_role" not in names(simulate(ctx, "res:database", "outage"))
