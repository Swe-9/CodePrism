"""Bounded browser folder uploads. Only validated source/doc text files, never archives."""

from pathlib import PurePosixPath
from unicodedata import normalize
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from app.agents.ingestion import ingest_repository
from app.db import Database
from app.languages import is_supported
from app.llm import AnnotationProvider
from app.models import IngestionSummary
from app.parsing import IGNORED_DIRECTORIES
from app.settings import Settings


class SourceUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=1_048_576)


class DirectoryUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="uploaded", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$")
    files: list[SourceUpload] = Field(min_length=1, max_length=500)


def validate_upload_path(path: str) -> PurePosixPath:
    parts = path.split("/")
    if any(not part or part in {".", ".."} or part.startswith(".") for part in parts):
        raise ValueError("Upload paths must be relative and cannot contain hidden or traversal components.")
    if "\\" in path or ":" in path or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise ValueError("Invalid upload path.")
    if any(part in IGNORED_DIRECTORIES for part in parts[:-1]):
        raise ValueError("Dependency/build folders cannot be uploaded.")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or not is_supported(parsed.as_posix()):
        raise ValueError("Folder uploads accept relative paths of supported source/doc files only.")
    return parsed


def validate_upload_paths(paths: list[str]) -> list[PurePosixPath]:
    """Reject file/directory and case/Unicode aliases before any disk writes.

    macOS commonly has a case-insensitive, normalization-insensitive filesystem.
    Use the same conservative rule on every OS to keep snapshots portable.
    """
    parsed = [validate_upload_path(path) for path in paths]
    seen: dict[str, tuple[str, bool]] = {}
    for path in parsed:
        for length in range(1, len(path.parts) + 1):
            prefix = PurePosixPath(*path.parts[:length]).as_posix()
            key = normalize("NFC", prefix).casefold()
            is_file = length == len(path.parts)
            previous = seen.get(key)
            if previous is not None and (previous[0] != prefix or previous[1] or is_file):
                raise ValueError("Upload contains duplicate or conflicting file/directory paths (including case/Unicode aliases).")
            seen[key] = (prefix, is_file)
    return parsed


def ingest_upload(
    payload: DirectoryUpload, database: Database, provider: AnnotationProvider, settings: Settings,
    owner_id=None,
) -> IngestionSummary:
    if len(payload.files) > settings.max_repository_files:
        raise ValueError("Upload exceeds MAX_REPOSITORY_FILES.")
    paths = validate_upload_paths([item.path for item in payload.files])
    sizes = [len(item.content.encode("utf-8")) for item in payload.files]
    if any(size > settings.max_source_file_bytes for size in sizes):
        raise ValueError("An uploaded source file exceeds MAX_SOURCE_FILE_BYTES.")
    if sum(sizes) > settings.max_upload_bytes:
        raise ValueError("Upload exceeds MAX_UPLOAD_BYTES.")
    # Each upload is a new isolated snapshot, never an overwrite of another local folder. With accounts it is
    # also private to the uploader (owner_id) and stored under a per-account folder.
    name = f"{payload.name}-{uuid4().hex[:8]}"
    root = (settings.data_dir / "uploads" / "users" / str(owner_id) / name) if owner_id else (settings.data_dir / "uploads" / name)
    root.mkdir(parents=True, mode=0o700, exist_ok=False)
    for path, item in zip(paths, payload.files, strict=True):
        destination = root.joinpath(*path.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(item.content.encode("utf-8"))
    # Retain the selected source locally, including on failure, so the snapshot can
    # be retried/inspected. It is under private, gitignored .data/, never /static/.
    return ingest_repository(root, database, provider, name=name, settings=settings, owner_id=owner_id)


class UploadBodyLimitMiddleware:
    """Bound the JSON body before FastAPI/Pydantic materializes uploaded strings."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/api/ingest-upload":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = self.max_bytes + 1
        if length > self.max_bytes:
            await JSONResponse({"detail": "Upload request is too large."}, status_code=413)(scope, receive, send)
            return
        chunks = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_bytes:
                await JSONResponse({"detail": "Upload request is too large."}, status_code=413)(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        sent = False

        async def buffered_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, buffered_receive, send)
