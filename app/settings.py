"""Project-local configuration. Secrets are never included in API responses."""

from pathlib import Path
from typing import Annotated, Literal

from psycopg.conninfo import make_conninfo
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VECTOR_DIMENSIONS = 1536
SUPPORTED_VECTOR_DIMENSIONS = (768, 1536)
LOCAL_DATABASE = "codeprism"
LOCAL_APP_USER = "codeprism_app"


class ConfigurationError(RuntimeError):
    pass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    openai_api_key: SecretStr = SecretStr("")
    openai_chat_model: str = "gpt-4o-mini"
    openai_embedding_model: str = "text-embedding-3-small"
    gemini_api_key: SecretStr = SecretStr("")
    google_api_key: SecretStr = SecretStr("")
    # Flash-Lite: far more reliably available than full Flash on the free tier.
    gemini_chat_model: str = "gemini-3.5-flash-lite"
    gemini_embedding_model: Literal["gemini-embedding-001"] = "gemini-embedding-001"
    gemini_embedding_dimensions: Literal[768, 1536] = 768
    # Questions only (routing + explanation): if the chat model is overloaded, try these
    # same-provider Gemini models. Ingestion never switches models. Comma-separated in .env.
    gemini_fallback_chat_models: Annotated[list[str], NoDecode] = ["gemini-3.1-flash-lite"]
    # Per-attempt timeout for interactive calls (ingestion keeps a longer, patient timeout).
    gemini_interactive_timeout_seconds: float = Field(default=20.0, ge=5, le=120)
    # Sliding 60-second request windows per model (free-tier defaults). Short bursts,
    # e.g. the route + explain calls of one question, run without artificial waiting.
    gemini_chat_requests_per_minute: int = Field(default=10, ge=1, le=100_000)
    gemini_embedding_requests_per_minute: int = Field(default=100, ge=1, le=100_000)
    # Optional extra minimum spacing between requests to one model; 0 disables it.
    gemini_request_interval_seconds: float = Field(default=0.0, ge=0, le=60)
    # Parallel annotation requests during ingestion; still bounded by the RPM windows.
    ingestion_concurrency: int = Field(default=4, ge=1, le=16)
    database_url: SecretStr = SecretStr("")
    local_pg_port: int = Field(default=54329, ge=1024, le=65535)
    data_dir: Path = PROJECT_ROOT / ".data"
    ingest_root: Path = PROJECT_ROOT
    max_source_file_bytes: int = Field(default=1_048_576, gt=0)
    max_function_chars: int = Field(default=60_000, gt=0)
    max_repository_files: int = Field(default=1000, gt=0)
    max_repository_units: int = Field(default=2000, gt=0)
    search_min_similarity: float = Field(default=0.20, ge=-1, le=1)
    offline_min_similarity: float = Field(default=0.035, ge=0, le=1)
    max_answer_context_chars: int = Field(default=36_000, ge=1000, le=120_000)
    max_upload_bytes: int = Field(default=8_000_000, ge=1000, le=30_000_000)
    # Public GitHub URL import: compressed archive cap and total accepted .py source cap.
    github_import_enabled: bool = True
    github_max_archive_bytes: int = Field(default=60_000_000, ge=100_000, le=500_000_000)
    github_max_python_bytes: int = Field(default=12_000_000, ge=10_000, le=200_000_000)

    # ---- Public deployment (DEPLOY_MODE=public, e.g. on Vercel) ---------------------------------
    # local: a single trusted user on 127.0.0.1 (default). public: anyone on the internet, so
    # local-folder ingestion is disabled and imports, uploads and questions are capped and rate limited.
    deploy_mode: Literal["local", "public"] = "local"
    # Extra Host header values to accept besides localhost (comma-separated, e.g. "*.vercel.app").
    public_hosts: Annotated[list[str], NoDecode] = []
    # Public imports/uploads stop above this many functions (Vercel functions time out at 300 s).
    public_max_functions: int = Field(default=50, ge=1, le=2000)
    # Per-IP limits per hour in public mode. Visitors using their own Gemini key get the higher limits.
    public_imports_per_hour: int = Field(default=4, ge=0, le=1000)
    public_questions_per_hour: int = Field(default=40, ge=0, le=10_000)
    own_key_imports_per_hour: int = Field(default=20, ge=0, le=1000)
    own_key_questions_per_hour: int = Field(default=200, ge=0, le=10_000)
    # Keep at most this many visitor-imported projects; the oldest are removed first.
    public_max_repositories: int = Field(default=40, ge=1, le=10_000)
    public_auth_attempts_per_hour: int = Field(default=30, ge=1, le=10_000)
    # Accounts. "auto" requires sign-in whenever DEPLOY_MODE=public; set true/false to force it either way.
    # With sign-in, each account's imports and uploads are private to it; shared projects stay visible to all.
    require_login: Literal["auto", "true", "false"] = "auto"

    # ---- Account email and Google sign-in (both switch on automatically once configured) ---------------
    # Public address of this site, used in emailed links and as the Google redirect base. Leave empty to use
    # the address the visitor is browsing (fine locally and behind one domain).
    public_base_url: str = ""
    # Sender shown on account emails, e.g. "CodePrism <no-reply@yourdomain.com>". Required to send email.
    email_from: str = ""
    # "auto" picks SMTP when SMTP_HOST is set, else Resend when RESEND_API_KEY is set, else off.
    # "console" never sends: it writes emails (and their links) to the server log, for local testing.
    email_provider: Literal["auto", "smtp", "resend", "console", "off"] = "auto"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    resend_api_key: SecretStr = SecretStr("")
    password_reset_minutes: int = Field(default=30, ge=5, le=1440)
    # Legal pages (/privacy, /terms). Fill these in before going live; until then the pages show placeholders.
    legal_entity: str = ""          # who runs the site, e.g. "Acme Labs Pvt. Ltd." or your full name
    legal_contact_email: str = ""   # where privacy requests and questions go
    legal_address: str = ""         # postal address (required in some jurisdictions)
    legal_jurisdiction: str = ""    # governing law, e.g. "India" or "the State of California, USA"
    legal_effective_date: str = "22 November 2026"
    # Google sign-in: create an OAuth client (type "Web application") in Google Cloud Console and set both.
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")

    @field_validator("data_dir", "ingest_root", mode="before")
    @classmethod
    def project_relative_path(cls, value: str | Path) -> Path:
        path = Path(value).expanduser()
        return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()

    @field_validator("gemini_embedding_dimensions", mode="before")
    @classmethod
    def integer_dimensions(cls, value: object) -> object:
        # .env/environment values arrive as strings; Literal[int] does not coerce them.
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return value

    @field_validator("gemini_fallback_chat_models", "public_hosts", mode="before")
    @classmethod
    def comma_separated_models(cls, value: object) -> object:
        if isinstance(value, str):
            return [name.strip() for name in value.split(",") if name.strip()]
        return value

    @property
    def public(self) -> bool:
        return self.deploy_mode == "public"

    @property
    def login_required(self) -> bool:
        return self.require_login == "true" or (self.require_login == "auto" and self.public)

    @property
    def email_backend(self) -> Literal["smtp", "resend", "console"] | None:
        """Which mail backend is active, or None when email is off (the reset link is then hidden)."""
        if self.email_provider == "off":
            return None
        if self.email_provider == "console":
            return "console"
        if not self.email_from.strip():
            return None
        smtp = bool(self.smtp_host.strip())
        resend = bool(self.resend_api_key.get_secret_value().strip())
        if self.email_provider == "smtp":
            return "smtp" if smtp else None
        if self.email_provider == "resend":
            return "resend" if resend else None
        return "smtp" if smtp else "resend" if resend else None

    @property
    def mail_sender(self) -> str:
        return self.email_from.strip() or "CodePrism <no-reply@localhost>"

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id.strip() and self.google_client_secret.get_secret_value().strip())

    @property
    def offline(self) -> bool:
        return self.provider_name == "offline"

    @property
    def gemini_key(self) -> str:
        return self.gemini_api_key.get_secret_value().strip() or self.google_api_key.get_secret_value().strip()

    @property
    def provider_name(self) -> Literal["offline", "openai", "gemini"]:
        if self.gemini_key:
            return "gemini"
        return "openai" if self.openai_api_key.get_secret_value().strip() else "offline"

    def database_dsn(self) -> str:
        external = self.database_url.get_secret_value().strip()
        if external:
            return external
        password_file = self.data_dir / "app-password"
        if not password_file.is_file():
            raise ConfigurationError("Local database is not set up. Run ./run.sh setup first.")
        return make_conninfo(
            host="127.0.0.1",
            port=self.local_pg_port,
            dbname=LOCAL_DATABASE,
            user=LOCAL_APP_USER,
            password=password_file.read_text(encoding="utf-8").strip(),
            connect_timeout=5,
        )
