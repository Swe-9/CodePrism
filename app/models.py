"""Contracts shared by the parser, providers, ingestion agent and HTTP API."""

import hashlib
import json
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.settings import VECTOR_DIMENSIONS

PROMPT_VERSION = "three-perspectives-v1"
PARSER_VERSION = "python-ast-v1"
ProviderName = Literal["offline", "openai", "gemini"]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Perspective(StrEnum):
    BEHAVIOR = "behavior"
    ERRORS = "errors"
    ARCHITECTURE = "architecture"


class Perspectives(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    behavior: str = Field(min_length=1, max_length=4000)
    errors: str = Field(min_length=1, max_length=4000)
    architecture: str = Field(min_length=1, max_length=4000)

    @field_validator("behavior", "errors", "architecture")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Every perspective must contain a nonblank explanation.")
        return value

    def ordered_texts(self) -> list[str]:
        return [self.behavior, self.errors, self.architecture]


class BatchItem(Perspectives):
    """One unit's annotation inside a batch response, keyed by the id it was sent with."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(min_length=1, max_length=16)


class BatchPerspectives(BaseModel):
    """Several units annotated in one model call. Order and coverage are validated by the caller."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[BatchItem] = Field(min_length=1, max_length=20)


class AnnotationProfile(BaseModel):
    model_config = ConfigDict(frozen=True)
    provider: ProviderName
    annotation_model: str
    embedding_model: str
    dimensions: Literal[768, 1536] = VECTOR_DIMENSIONS
    prompt_version: str = PROMPT_VERSION
    parser_version: str = PARSER_VERSION

    @property
    def id(self) -> str:
        return sha256_text(json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")))


class FunctionFacts(BaseModel):
    model_config = ConfigDict(frozen=True)
    signature: str
    docstring: str = ""
    calls: list[str] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    returns: list[str] = Field(default_factory=list)
    raises: list[str] = Field(default_factory=list)
    catches: list[str] = Field(default_factory=list)
    guards: list[str] = Field(default_factory=list)


class CodeUnit(BaseModel):
    model_config = ConfigDict(frozen=True)
    unit_key: str
    file_path: str
    qualname: str
    language: str = Field(default="python", pattern=r"^[a-z][a-z0-9_+#-]{0,31}$")
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)
    source_code: str = Field(min_length=1)
    source_sha256: str
    context_text: str
    context_sha256: str
    facts: FunctionFacts


class ParsedRepository(BaseModel):
    root_path: str
    units: list[CodeUnit]
    python_files: int
    ignored_files: int
    unsupported_files: list[str]
    files_without_functions: list[str]
    languages: dict[str, int] = Field(default_factory=dict)
    skipped_files: list[str] = Field(default_factory=list)


class IngestionSummary(BaseModel):
    status: Literal["succeeded"] = "succeeded"
    repository_id: UUID
    repository_name: str
    run_id: UUID
    profile_id: str
    provider: ProviderName
    annotation_model: str
    embedding_model: str
    dimensions: int = VECTOR_DIMENSIONS
    files_parsed: int
    units_discovered: int
    created: int
    updated: int
    skipped: int
    deleted: int
    vectors_generated: int
    elapsed_seconds: float
    unsupported_files: list[str]
    files_without_functions: list[str]
    notice: str
    languages: dict[str, int] = Field(default_factory=dict)
    skipped_files: list[str] = Field(default_factory=list)
    # Auto-generated static code summary card (no model call); None if it could not be built.
    code_summary: dict | None = None
    source: dict | None = None


class IntentClassification(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    perspective: Perspective
    confidence: float = Field(ge=0, le=1)
    reason: str = Field(min_length=1, max_length=600)
    ambiguous: bool


class RouteDecision(IntentClassification):
    source: Literal["rules", "openai", "gemini", "manual"]
    vector_column: Literal["behavior_vector", "errors_vector", "architecture_vector"]


class CitedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=1800)
    citations: list[str] = Field(min_length=1, max_length=8)


class AnswerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    abstained: bool
    reason: str = Field(max_length=1500)
    claims: list[CitedClaim] = Field(max_length=6)


class CodeEvidence(BaseModel):
    citation: str
    id: UUID
    repository: str
    file_path: str
    qualname: str
    language: str
    start_line: int
    end_line: int
    source_code: str
    source_sha256: str
    annotations: Perspectives
    embedding_dimensions: int = VECTOR_DIMENSIONS
    similarity: float
    source_verified: bool = True
    used_for_answer: bool = False


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=3, max_length=2000)
    repository: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    perspective: Perspective | None = None
    top_k: int = Field(default=4, ge=1, le=8)


class AskResponse(BaseModel):
    question: str
    repository: str
    provider: ProviderName
    profile_id: str
    embedding_model: str
    dimensions: int = VECTOR_DIMENSIONS
    route: RouteDecision
    status: Literal["answered", "insufficient_evidence"]
    answer: AnswerDraft
    hits: list[CodeEvidence]
    minimum_similarity: float
    elapsed_ms: float
    notice: str
