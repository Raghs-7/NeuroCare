import re
import secrets
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OPD_", extra="ignore", hide_input_in_errors=True)

    provider: Literal["ollama", "rules", "hosted", "llamacpp"] = "ollama"
    hosted_endpoint: HttpUrl | None = None
    hosted_model: str | None = Field(default=None, min_length=1, max_length=120)
    hosted_token: SecretStr | None = Field(default=None, min_length=1)
    speech_url: HttpUrl = HttpUrl("http://localhost:8001")
    ollama_url: HttpUrl = HttpUrl("http://localhost:11434")
    llamacpp_url: HttpUrl = HttpUrl("http://127.0.0.1:18084")
    ollama_model: str = Field(default="llama3.2:3b", min_length=1, max_length=100)
    inference_timeout: float = Field(default=40, gt=0, le=45)
    local_only: bool = False
    structured_inference: bool = False
    redis_url: SecretStr | None = None
    outbox_mode: Literal["off", "direct", "kafka"] = "off"
    kafka_bootstrap_servers: str = "kafka:9092"
    kafka_ca_file: str | None = None
    external_maintenance: bool = False
    require_db_tls: bool = False
    session_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    max_sessions: int = Field(default=128, ge=1, le=1024)
    doctor_password: SecretStr | None = Field(default=None, min_length=16, max_length=256)
    admin_password: SecretStr | None = Field(default=None, min_length=16, max_length=256)
    staff_password: SecretStr | None = Field(default=None, min_length=16, max_length=256)
    database_url: SecretStr = SecretStr("sqlite+aiosqlite:///:memory:")
    jwt_secret: SecretStr = Field(default_factory=lambda: SecretStr(secrets.token_hex(32)))
    data_key: SecretStr = Field(default_factory=lambda: SecretStr(secrets.token_hex(32)))
    key_id: str = Field(default="v1", pattern=r"^[a-zA-Z0-9_-]{1,16}$")
    previous_keys: dict[str, SecretStr] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_storage(self) -> "Settings":
        if self.laptop_gateway and (
            not self.structured_inference or not self.local_only or self.ollama_url.port != 11435
        ):
            raise ValueError("The laptop gateway accepts only structured local inference.")
        if self.local_only and self.provider != "rules":
            if self.provider == "hosted":
                raise ValueError("Hosted inference is disabled for this deployment.")
            target = self.ollama_url if self.provider == "ollama" else self.llamacpp_url
            if (
                target.host not in {"localhost", "127.0.0.1", "[::1]", "ollama", "10.77.0.2"}
                or target.username
                or target.password
                or target.query
                or target.fragment
                or target.path != "/"
                or "cloud" in self.ollama_model.casefold()
            ):
                raise ValueError("Use the local model or the private laptop inference gateway.")
        if self.redis_url:
            if not {"jwt_secret", "data_key"} <= self.model_fields_set:
                raise ValueError("Explicit signing and data keys are required for shared state.")
            if not self.redis_url.get_secret_value().startswith(("redis://", "rediss://")):
                raise ValueError("Invalid shared state URL.")
        if self.provider == "hosted":
            url = self.hosted_endpoint
            if (
                not url
                or url.scheme != "https"
                or url.username
                or url.password
                or url.query
                or url.fragment
                or not self.hosted_token
                or not self.hosted_model
            ):
                raise ValueError(
                    "Hosted inference requires an HTTPS endpoint, model and private token."
                )
        if self.require_db_tls:
            db = urlsplit(self.database_url.get_secret_value())
            if not db.hostname or parse_qs(db.query).get("sslmode") != ["verify-full"]:
                raise ValueError("Use a remote PostgreSQL URL with sslmode=verify-full.")
        if not self.in_memory:
            if not self.database_url.get_secret_value().startswith("postgresql+psycopg://"):
                raise ValueError("Use a PostgreSQL connection for durable storage.")
            if not {"jwt_secret", "data_key"} <= self.model_fields_set:
                raise ValueError("Explicit signing and data keys are required with PostgreSQL.")
        if self.key_id in self.previous_keys or any(
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", k) for k in self.previous_keys
        ):
            raise ValueError("Use independent secrets and unique key versions.")
        material: set[bytes] = set()
        for key in (self.jwt_secret, self.data_key, *self.previous_keys.values()):
            if not re.fullmatch(r"[0-9a-fA-F]{64}", key.get_secret_value()):
                raise ValueError("Expected a 256-bit hex secret.")
            raw = bytes.fromhex(key.get_secret_value())
            if raw in material:
                raise ValueError("Use independent secrets and unique key versions.")
            material.add(raw)
        return self

    @property
    def laptop_gateway(self) -> bool:
        return self.provider == "ollama" and self.ollama_url.host == "10.77.0.2"

    @property
    def in_memory(self) -> bool:
        return self.database_url.get_secret_value() == "sqlite+aiosqlite:///:memory:"
