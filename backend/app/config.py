from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# The owner-approved AFLUX workflow, registered in the synthetic fixture guide.
APPROVED_SKILL_SHA256 = "081c18b367967ae50c1d0e3d8e16b3caba21783cecfd2aed41a61bea886250ce"


class Settings(BaseSettings):
    environment: str = "development"
    database_url: str | None = None
    postgres_schema: str = "invoice_breakdown"
    cors_allowed_origins: str = "http://localhost:5173"
    llm_api_key: SecretStr | None = None
    llm_base_url: str = "https://api.openai.com/v1"
    classification_model: str | None = None
    classification_skill_path: Path | None = Path("rules/SKILL.md")
    classification_skill_sha256: str = Field(default=APPROVED_SKILL_SHA256, pattern=r"^[0-9a-f]{64}$")
    classification_skill_version: str | None = Field(
        default=None, min_length=1, max_length=96, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
    )
    classification_rules_archive: Path | None = None
    classification_codex_path: Path | None = None
    # full: isolated LibreOffice worker; the only mode that can certify delivery.
    # lightweight: in-process checks for internal review; never certifies delivery.
    qa_mode: Literal["full", "lightweight"] = "full"
    qa_worker_image: str | None = None
    qa_docker_runtime: str = "docker"
    operator_tokens: SecretStr | None = None
    source_storage_directory: Path | None = None
    azure_client_id: str | None = None
    azure_storage_blob_endpoint: str | None = None
    azure_storage_documents_container: str = "documents"
    azure_storage_processed_documents_container: str = "processed-documents"

    slack_enabled: bool = False
    slack_team_id: str | None = None
    slack_app_id: str | None = None
    slack_signing_secret: SecretStr | None = None
    slack_bot_token: SecretStr | None = None
    slack_operator_map: str = "{}"
    slack_demo_source_sha256: str = ""

    execution_max_attempts: int = Field(default=3, ge=1, le=10)
    execution_retry_base_seconds: float = Field(default=0.5, gt=0, le=30)
    execution_lease_seconds: float = Field(default=30, ge=1, le=300)
    execution_deadline_seconds: int = Field(default=720, ge=1, le=3600)
    execution_duplicate_wait_seconds: float = Field(default=2, ge=0, le=10)
    execution_db_timeout_seconds: int = Field(default=5, ge=1, le=30)
    execution_upload_seconds: int = Field(default=45, ge=1, le=600)
    execution_checkpoint_seconds: int = Field(default=25, ge=1, le=600)
    execution_extraction_seconds: int = Field(default=25, ge=1, le=600)
    execution_classification_seconds: int = Field(default=60, ge=1, le=600)
    execution_rules_seconds: int = Field(default=25, ge=1, le=600)
    execution_workbook_seconds: int = Field(default=55, ge=1, le=600)
    execution_qa_seconds: int = Field(default=260, ge=1, le=600)

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )


settings = Settings()
