"""Request schemas for setup and session authentication endpoints."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SetupRequest(BaseModel):
    token: str | None = Field(default=None, max_length=512)
    setup_token: str | None = Field(default=None, max_length=512)
    username: str = Field(default="admin", max_length=64)
    password: str = Field(default="", max_length=1024)


class LoginRequest(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=1024)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(default="", max_length=1024)
    new_password: str = Field(default="", max_length=1024)
