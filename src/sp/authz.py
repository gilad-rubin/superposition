"""Typed AuthZEN 1.0 authorization boundary."""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field


class AuthorizationModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthorizationSubject(AuthorizationModel):
    type: str
    id: str
    properties: dict[str, Any] | None = None


class AuthorizationAction(AuthorizationModel):
    name: str
    properties: dict[str, Any] | None = None


class AuthorizationResource(AuthorizationModel):
    type: str
    id: str
    properties: dict[str, Any] | None = None


class AuthorizationRequest(AuthorizationModel):
    subject: AuthorizationSubject
    action: AuthorizationAction
    resource: AuthorizationResource
    context: dict[str, Any] | None = None


class AuthorizationResponse(AuthorizationModel):
    decision: bool
    context: dict[str, Any] = Field(default_factory=dict)


class PolicyDecisionPoint(Protocol):
    def evaluate(self, request: AuthorizationRequest) -> AuthorizationResponse: ...
