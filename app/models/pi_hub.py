"""Strict non-secret wire models for Pi Hub v2."""

import hashlib
import json
import re
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PairingStart(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    challenge: str = Field(pattern=r"^[a-f0-9]{64}$")
    origin: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def display_name(cls, value):
        if value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid display name")
        return value


class Redeem(StrictModel):
    verifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class TaskSubmit(StrictModel):
    request_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    target: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    goal: str = Field(min_length=1, max_length=2000)
    snapshot: str = Field(min_length=1, max_length=24000)
    snapshot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    model: str = Field(
        min_length=1, max_length=160, pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+:free$"
    )
    profile_revision: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")

    @model_validator(mode="after")
    def snapshot_integrity(self):
        if (
            "\x00" in self.goal
            or "\x00" in self.snapshot
            or len(self.snapshot.encode()) > 24000
        ):
            raise ValueError("Invalid snapshot")
        if hashlib.sha256(self.snapshot.encode()).hexdigest() != self.snapshot_sha256:
            raise ValueError("Snapshot hash mismatch")
        return self


class Consent(StrictModel):
    consent_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Result(StrictModel):
    text: str = Field(min_length=1, max_length=65536)
    usage: dict[str, Any] = Field(default_factory=dict)
    model: str = Field(min_length=1, max_length=160)
    provider: Literal["openrouter"]

    @model_validator(mode="after")
    def bounded_result(self):
        if (
            "\x00" in self.text
            or len(self.text.encode()) > 65536
            or len(canonical(self.usage)) > 8192
        ):
            raise ValueError("Invalid result")
        return self


class Completion(StrictModel):
    result: Result


class TaskReview(StrictModel):
    review_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
