"""Import a PUBLIC GitHub repository by URL, without git, credentials or code execution.

Only ``https://codeload.github.com`` tarballs are fetched (no redirects, so no SSRF to
other hosts). The archive is size-capped while streaming and read member-by-member:
never ``extractall``. Only regular source/doc files of a supported language (Python, JS/TS, Go,
Java, Rust, C#, Ruby, PHP, C/C++, Kotlin, Markdown, YAML...) under safe relative paths are written;
links, devices, hidden/dependency folders and traversal paths are skipped. Files that do
not parse as Python 3 are skipped and reported instead of aborting the whole import.

Each import is a snapshot pinned to the archive's commit SHA. Re-importing the same URL
reuses the same repository name, so unchanged functions are not re-annotated.
"""

from __future__ import annotations

import ast
import io
import json
import re
import shutil
import tarfile
import tempfile
import threading
import tokenize
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.languages import is_supported, language_for, skip_reason
from app.parsing import IGNORED_DIRECTORIES, ParseError, parse_file
from app.settings import Settings

CODELOAD = "https://codeload.github.com"
SOURCE_FILE = ".source.json"
NAME_PART = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})$")
REF_PART = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
REPO_PAGES = {
    "issues", "pulls", "pull", "actions", "wiki", "projects", "security", "pulse", "graphs", "network",
    "branches", "tags", "releases", "commits", "discussions", "stargazers", "forks", "settings", "activity",
}
TEST_PATH = re.compile(
    r"(^|/)(tests?|testing|__tests__|spec|specs|docs?|examples?|benchmarks?|fixtures|testdata)(/|$)"
    r"|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$|\.(test|spec)\.[jt]sx?$|_test\.go$|Tests?\.(java|cs|kt)$|_spec\.rb$")
MAX_SCANNED_BYTES = 600_000_000  # Decompressed archive bytes examined (gzip-bomb guard).
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class GitHubImportError(ValueError):
    pass


class GitHubImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    url: str = Field(min_length=3, max_length=500)
    name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    include_tests: bool = False
    dry_run: bool = False
    # Pin to the commit seen by a preview so the confirmed import matches it.
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


class GitHubTarget(BaseModel):
    owner: str
    repo: str
    ref: str | None = None  # None: default branch (HEAD)
    subpath: str = ""
    candidates: list[tuple[str, str]] = Field(default_factory=list)  # (ref, subpath) splits to try

    @property
    def url(self) -> str:
        base = f"https://github.com/{self.owner}/{self.repo}"
        if self.ref:
            base += f"/tree/{self.ref}"
            if self.subpath:
                base += f"/{self.subpath}"
        return base


def parse_github_url(raw: str) -> GitHubTarget:
    """Accept github.com repository/tree URLs, ``.git`` URLs and ``owner/repo`` shorthand."""
    text = raw.strip().strip("<>\"'")
    ssh = re.fullmatch(r"(?:ssh://)?git@github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?", text)
    if ssh:  # git@github.com:owner/repo.git: read the same public repo over HTTPS
        text = f"https://github.com/{ssh.group(1)}/{ssh.group(2)}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+", text):
        text = "https://github.com/" + text
    if text.startswith("github.com/") or text.startswith("www.github.com/"):
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in {"https", "http"} or (parts.hostname or "").lower() not in {"github.com", "www.github.com"}:
        raise GitHubImportError("Paste a public github.com repository URL, e.g. https://github.com/owner/repo.")
    if parts.username or parts.password or parts.port not in (None, 443, 80):
        raise GitHubImportError("GitHub URLs must not contain credentials or a custom port.")
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 2:
        raise GitHubImportError("The URL must include both the owner and the repository name.")
    owner, repo = segments[0], segments[1].removesuffix(".git")
    if not (NAME_PART.fullmatch(owner) and NAME_PART.fullmatch(repo)) or ".." in owner + repo:
        raise GitHubImportError("That does not look like a valid GitHub owner/repository name.")
    rest = segments[2:]
    if len(rest) >= 2 and rest[0] == "commit" and re.fullmatch(r"[0-9a-f]{7,40}", rest[1]):
        return GitHubTarget(owner=owner, repo=repo, ref=rest[1], candidates=[(rest[1], "")])
    if len(rest) >= 3 and rest[:2] == ["releases", "tag"] and REF_PART.fullmatch(rest[2]):
        return GitHubTarget(owner=owner, repo=repo, ref=rest[2], candidates=[(rest[2], "")])
    # Any page of an open repository (README, issues, pulls, actions, wiki...) means "this repo".
    if rest and rest[0] in REPO_PAGES:
        rest = []
    if not rest:
        return GitHubTarget(owner=owner, repo=repo)
    if rest[0] not in {"tree", "blob"} or len(rest) < 2:
        raise GitHubImportError("Use the repository URL or a /tree/<branch>/<folder> URL.")
    tail = rest[1:]
    if rest[0] == "blob" and tail and "." in tail[-1]:
        tail = tail[:-1]  # A file URL imports its containing folder.
    if any(part in {".", ".."} or part.startswith(".") and part not in {".github"} for part in tail):
        raise GitHubImportError("The URL path contains an unsafe component.")
    if not all(REF_PART.fullmatch(part) for part in tail):
        raise GitHubImportError("The branch or folder name contains unsupported characters.")
    # Branch names may contain '/', so try the shortest ref first and treat the rest as a folder.
    candidates = [("/".join(tail[:cut]), "/".join(tail[cut:])) for cut in range(1, min(len(tail), 4) + 1)]
    ref, subpath = candidates[0]
    return GitHubTarget(owner=owner, repo=repo, ref=ref, subpath=subpath, candidates=candidates)


def default_name(target: GitHubTarget) -> str:
    slug = f"gh-{target.owner}-{target.repo}"
    if target.subpath:
        slug += "-" + target.subpath.replace("/", "-")
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", slug).strip("-.")[:80].rstrip("-.")
    return slug or "gh-import"


def download_archive(client: httpx.Client, owner: str, repo: str, ref: str, max_bytes: int):
    """Stream the codeload tarball into a temporary file; returns None on 404."""
    url = f"{CODELOAD}/{owner}/{repo}/tar.gz/{ref}"
    spool = tempfile.SpooledTemporaryFile(max_size=8_000_000)
    try:
        with client.stream("GET", url, timeout=httpx.Timeout(60.0, connect=15.0)) as response:
            if response.status_code == 404:
                spool.close()
                return None
            if response.status_code in {301, 302, 303, 307, 308}:
                raise GitHubImportError("GitHub redirected the archive request; check the repository URL.")
            if response.status_code == 429 or response.status_code == 403:
                raise GitHubImportError("GitHub rate-limited or refused the download. Wait a minute and retry.")
            if response.status_code >= 400:
                raise GitHubImportError(f"GitHub archive download failed (HTTP {response.status_code}).")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise GitHubImportError(f"Repository archive exceeds {max_bytes // 1_000_000} MB (GITHUB_MAX_ARCHIVE_BYTES).")
            total = 0
            for chunk in response.iter_bytes(1 << 16):
                total += len(chunk)
                if total > max_bytes:
                    raise GitHubImportError(f"Repository archive exceeds {max_bytes // 1_000_000} MB (GITHUB_MAX_ARCHIVE_BYTES).")
                spool.write(chunk)
    except httpx.TimeoutException as exc:
        spool.close()
        raise GitHubImportError("GitHub did not respond in time. Retry later.") from exc
    except httpx.HTTPError as exc:
        spool.close()
        raise GitHubImportError("Cannot reach GitHub. Check network access and retry.") from exc
    except BaseException:
        spool.close()
        raise
    spool.seek(0)
    return spool


def safe_member_path(name: str) -> PurePosixPath | None:
    parts = name.split("/")
    if len(parts) < 2:
        return None
    relative = parts[1:]  # Drop the "<repo>-<ref>/" archive prefix.
    if not relative or any(not part or part in {".", ".."} for part in relative):
        return None
    if "\\" in name or ":" in name or any(ord(char) < 32 for char in name):
        return None
    return PurePosixPath(*relative)


def extract_python(archive, destination: Path, subpath: str, include_tests: bool, settings: Settings) -> dict:
    """Write accepted Python files below ``destination``; return a report."""
    report = {"python_files": 0, "functions": 0, "bytes": 0, "skipped_tests": 0, "skipped_unparsable": [],
              "skipped_large": [], "skipped_other": 0, "commit": None, "subpath_found": not subpath, "languages": {}, "skipped_sensitive": []}
    prefix = PurePosixPath(subpath) if subpath else None
    scanned = 0
    seen: set[str] = set()
    try:
        tar = tarfile.open(fileobj=archive, mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise GitHubImportError("GitHub returned an unreadable archive.") from exc
    with tar:
        commit = (tar.pax_headers or {}).get("comment", "")
        report["commit"] = commit if re.fullmatch(r"[0-9a-f]{40}", commit or "") else None
        try:
            for member in tar:
                scanned += max(0, member.size)
                if scanned > MAX_SCANNED_BYTES:
                    raise GitHubImportError("Repository archive is too large to scan safely.")
                path = safe_member_path(member.name)
                if path is None:
                    continue
                if prefix is not None:
                    if path == prefix or prefix in path.parents:
                        report["subpath_found"] = True
                        path = path.relative_to(prefix)
                        if not path.parts:
                            continue
                    else:
                        continue
                if not member.isreg():
                    continue  # Directories are implied; links/devices are never written.
                if not is_supported(path.as_posix()):
                    report["skipped_other"] += 1
                    continue
                if any(part.startswith(".") for part in path.parts) or any(part in IGNORED_DIRECTORIES for part in path.parts[:-1]):
                    report["skipped_other"] += 1
                    continue
                relative = path.as_posix()
                if not include_tests and TEST_PATH.search(relative):
                    report["skipped_tests"] += 1
                    continue
                if member.size > settings.max_source_file_bytes:
                    report["skipped_large"].append(relative)
                    continue
                key = relative.casefold()
                if key in seen:
                    continue  # Case-alias collision on case-insensitive volumes.
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                data = handle.read(settings.max_source_file_bytes + 1)
                if len(data) > settings.max_source_file_bytes:
                    report["skipped_large"].append(relative)
                    continue
                try:
                    if relative.endswith(".py"):
                        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
                        text = data.decode(encoding)
                        ast.parse(text, filename=relative)
                    else:
                        if b"\x00" in data[:8192]:
                            report["skipped_other"] += 1
                            continue
                        text = data.decode("utf-8-sig", errors="replace")
                    reason = skip_reason(relative, text)
                    if reason:
                        report["skipped_sensitive"].append(f"{relative}: {reason}")
                        continue
                    units = parse_file(text, relative, settings.max_function_chars)
                except (SyntaxError, UnicodeError, ValueError, RecursionError, ParseError, LookupError):
                    report["skipped_unparsable"].append(relative)
                    continue
                language = language_for(relative) or "text"
                report["languages"][language] = report["languages"].get(language, 0) + 1
                report["python_files"] += 1
                report["functions"] += len(units)
                report["bytes"] += len(data)
                if report["python_files"] > settings.max_repository_files:
                    raise GitHubImportError("Repository exceeds MAX_REPOSITORY_FILES indexable files; import a sub-folder URL instead.")
                if report["functions"] > settings.max_repository_units:
                    raise GitHubImportError(
                        f"Repository has more than {settings.max_repository_units} functions (MAX_REPOSITORY_UNITS). "
                        "Paste a /tree/<branch>/<folder> URL to import part of it.")
                if report["bytes"] > settings.github_max_python_bytes:
                    raise GitHubImportError("Repository source exceeds GITHUB_MAX_PYTHON_BYTES; import a sub-folder.")
                seen.add(key)
                target = destination.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
            if isinstance(exc, GitHubImportError):
                raise
            raise GitHubImportError("GitHub returned a truncated or corrupt archive.") from exc
    return report


def repository_lock(name: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(name, threading.Lock())


def snapshot_base(settings: Settings, name: str, owner_id=None) -> Path:
    """Snapshot folder for a GitHub project. Private projects get a per-account folder, so two accounts that
    import the same repository never share files on disk."""
    root = settings.data_dir / "uploads" / "github"
    return (root / "users" / str(owner_id) / name) if owner_id else (root / name)


def fetch_snapshot(request: GitHubImportRequest, settings: Settings, client: httpx.Client | None = None,
                   owner_id=None) -> dict:
    """Download and extract into a fresh snapshot directory. Caller owns cleanup on failure."""
    target = parse_github_url(request.url)
    name = request.name or default_name(target)
    owns_client = client is None
    client = client or httpx.Client(follow_redirects=False, headers={"User-Agent": "codeprism-local"})
    try:
        # A /tree/<a>/<b>/<c> URL is ambiguous (branch names may contain '/'): try each split
        # until the branch exists AND contains the folder. A pinned commit is tried per split too.
        attempts = target.candidates or [(target.ref or "HEAD", target.subpath)]
        base = snapshot_base(settings, name, owner_id)
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
        found_branch = False
        report = ref = subpath = staging = None
        for index, (ref_candidate, subpath_candidate) in enumerate(attempts):
            archive = download_archive(client, target.owner, target.repo, request.commit or ref_candidate,
                                       settings.github_max_archive_bytes)
            if archive is None:
                continue
            found_branch = True
            staging = Path(tempfile.mkdtemp(prefix=".import-", dir=base))
            try:
                with archive:
                    report = extract_python(archive, staging, subpath_candidate, request.include_tests, settings)
                if not report["subpath_found"]:
                    if index < len(attempts) - 1:
                        shutil.rmtree(staging, ignore_errors=True)
                        staging = None
                        continue
                    raise GitHubImportError(f"Folder '{subpath_candidate}' was not found in that branch.")
                if report["functions"] == 0:
                    raise GitHubImportError("No indexable code or docs were found in that repository/folder.")
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                try:
                    base.rmdir()
                except OSError:
                    pass
                raise
            ref, subpath = ref_candidate, subpath_candidate
            break
        if staging is None or report is None:
            try:
                base.rmdir()  # Remove the empty per-project folder of a failed first import.
            except OSError:
                pass
            if found_branch:
                raise GitHubImportError("That folder was not found in the repository.")
            raise GitHubImportError(
                "Repository or branch not found. It must be PUBLIC; private repositories are not supported.")
        commit = report["commit"] or request.commit
        source = {
            "kind": "github", "url": GitHubTarget(owner=target.owner, repo=target.repo, ref=ref if target.ref else None,
                                                   subpath=subpath).url,
            "owner": target.owner, "repo": target.repo, "ref": ref if target.ref else "default branch",
            "commit": commit, "subpath": subpath, "include_tests": request.include_tests,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        (staging / SOURCE_FILE).write_text(json.dumps(source, indent=2) + "\n", encoding="utf-8")
        return {"name": name, "base": base, "staging": staging, "source": source, "report": report}
    finally:
        if owns_client:
            client.close()


def install_snapshot(snapshot: dict) -> tuple[Path, Path | None]:
    """Swap the staged files into the stable ``current`` folder; returns (current, backup).

    The repository's recorded root path stays stable across re-imports, so a newer commit
    updates the same index (unchanged functions are skipped) instead of conflicting.
    """
    current = snapshot["base"] / "current"
    backup = None
    if current.exists():
        backup = snapshot["base"] / f".previous-{snapshot['staging'].name.removeprefix('.import-')}"
        current.rename(backup)
    snapshot["staging"].rename(current)
    return current, backup


def commit_snapshot(current: Path, backup: Path | None) -> None:
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def rollback_snapshot(current: Path, backup: Path | None) -> None:
    shutil.rmtree(current, ignore_errors=True)
    if backup is not None and backup.exists():
        backup.rename(current)


def estimate_seconds(functions: int, provider: str, settings: Settings) -> int:
    if provider == "offline":
        return max(1, functions // 40)
    if provider == "gemini":
        return int(functions * 60 / settings.gemini_chat_requests_per_minute) + 5
    return functions * 2 + 5
