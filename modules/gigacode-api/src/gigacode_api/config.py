"""Standalone configuration; no dependency on the parent application or its .env."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    command: str = "qwen"
    cli_version: str = "0.22.0"
    default_model: str | None = None
    default_reasoning_effort: str | None = None
    api_key: str | None = Field(default=None, repr=False)
    host: str = "127.0.0.1"
    port: int = Field(default=8790, ge=1, le=65535)
    ssl_certfile: Path | None = None
    ssl_keyfile: Path | None = None
    ssl_keyfile_password: str | None = Field(default=None, repr=False)
    timeout_seconds: float = Field(default=180, gt=0, le=3600)
    probe_timeout_seconds: float = Field(default=10, gt=0, le=60)
    queue_timeout_seconds: float = Field(default=30, gt=0, le=3600)
    max_concurrency: int = Field(default=2, ge=1, le=64)
    max_request_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    max_output_bytes: int = Field(default=8_388_608, ge=1024, le=67_108_864)
    # Optional additional CLI configuration, merged above the user's CLI settings.
    settings_file: Path | None = None

    @field_validator("command", "cli_version", "host")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip() or "\0" in value or "\n" in value:
            raise ValueError("Must be a nonempty value without NUL or newlines")
        return value

    @field_validator("api_key", "default_model", "default_reasoning_effort")
    @classmethod
    def optional_nonempty(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "\0" in value):
            raise ValueError("Must be nonempty when provided")
        return value

    @field_validator("ssl_certfile", "ssl_keyfile", mode="before")
    @classmethod
    def tls_path_not_empty(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("TLS file paths must not be empty")
        return value

    @field_validator("ssl_certfile", "ssl_keyfile")
    @classmethod
    def absolute_tls_path(cls, value: Path | None) -> Path | None:
        return value.expanduser().resolve() if value is not None else None

    @model_validator(mode="after")
    def tls_files_together(self) -> Settings:
        if (self.ssl_certfile is None) != (self.ssl_keyfile is None):
            raise ValueError("ssl_certfile and ssl_keyfile must be provided together")
        if self.ssl_keyfile_password and self.ssl_keyfile is None:
            raise ValueError("A TLS key password requires ssl_certfile and ssl_keyfile")
        return self

    @classmethod
    def from_env(cls, overrides: dict[str, object] | None = None) -> Settings:
        prefix = "GIGACODE_API_"
        values: dict[str, object] = {
            name: os.environ[prefix + name.upper()]
            for name in cls.model_fields if prefix + name.upper() in os.environ
        }
        # Merge before validation, so an env certificate and a CLI key form one pair.
        values.update(overrides or {})
        return cls.model_validate(values)
