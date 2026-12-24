"""Signing in, "who am I" and the Team page (2026-12-24, services/staff.py).

`/session/*` is for the dashboard's own server only (service token, no person yet): it has checked
the password or Google's ID token and asks which team member that is. The dashboard's browser proxy
must never forward these two paths.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..config import get_settings
from ..db import transaction
from ..security import DashboardActor, require_dashboard_service
from ..services import staff
from ..services.staff import StaffError
from .dashboard import Actor, _audit

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])
Role = Literal["super_admin", "employee"]


class PasswordSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_id: str = Field(min_length=3, max_length=32)


class GoogleSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sub: str = Field(min_length=1, max_length=255)
    email: str = Field(min_length=3, max_length=254)
    email_verified: bool = Field(strict=True)
    hosted_domain: str | None = Field(default=None, max_length=253)


def _lists_mean_only_these(self):
    """A list without its "all" switch means "only these": never quietly everything."""
    for everything, chosen in (("all_offices", "office_ids"), ("all_services", "service_ids")):
        if getattr(self, chosen) and everything not in self.model_fields_set:
            setattr(self, everything, False)
    return self


class PersonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    role: Role = "employee"
    all_offices: bool = Field(default=False, strict=True)
    office_ids: list[int] = Field(default_factory=list, max_length=50)
    all_services: bool = Field(default=True, strict=True)
    service_ids: list[int] = Field(default_factory=list, max_length=50)

    _lists = model_validator(mode="after")(_lists_mean_only_these)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value.strip()


class PersonUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    email: str | None = Field(default=None, min_length=3, max_length=254)
    role: Role | None = None
    all_offices: bool | None = Field(default=None, strict=True)
    office_ids: list[int] | None = Field(default=None, max_length=50)
    all_services: bool | None = Field(default=None, strict=True)
    service_ids: list[int] | None = Field(default=None, max_length=50)
    is_active: bool | None = Field(default=None, strict=True)

    _lists = model_validator(mode="after")(_lists_mean_only_these)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("name must not be blank")
        return value


def _refuse(error: StaffError) -> HTTPException:
    detail: Any = {"code": error.code, "message": error.detail} if error.code else error.detail
    return HTTPException(status_code=error.status_code, detail=detail)


@router.post("/session/password", dependencies=[Depends(require_dashboard_service)])
def password_session(payload: PasswordSession):
    try:
        with transaction() as conn:
            row = staff.password_sign_in(conn, payload.login_id)
    except StaffError as error:
        raise _refuse(error) from None
    return {"staff_id": row["id"], "session_version": row["session_version"]}


@router.post("/session/google", dependencies=[Depends(require_dashboard_service)])
def google_session(payload: GoogleSession):
    try:
        with transaction() as conn:
            row, linked = staff.google_sign_in(
                conn, sub=payload.sub, email=payload.email, email_verified=payload.email_verified,
                hosted_domain=payload.hosted_domain,
                workspace_domain=get_settings().staff_workspace_domain,
            )
            if linked:
                user_id = row["login_id"] or f"staff-{row['id']}"
                person = DashboardActor(user_id, user_id, display_name=row["display_name"])
                _audit(conn, person, person.practice_id, "staff.google_linked", "staff", str(row["id"]))
    except StaffError as error:
        raise _refuse(error) from None
    return {"staff_id": row["id"], "session_version": row["session_version"]}


@router.get("/me")
def me(actor: Actor):
    with transaction() as conn:
        return staff.viewer(conn, actor)


def _public(row: dict[str, Any], actor: DashboardActor) -> dict[str, Any]:
    return {
        "id": row["id"], "name": row["display_name"], "email": row["email"], "role": row["role"],
        "all_offices": row["all_offices"], "office_ids": row["office_ids"],
        "all_services": row["all_services"], "service_ids": row["service_ids"],
        "is_active": row["is_active"], "google_linked": row["google_linked"],
        "password_login": row["login_id"] is not None, "last_login_at": row["last_login_at"],
        "is_you": row["id"] == actor.staff_id,
    }


@router.get("/team")
def team(actor: Actor):
    with transaction() as conn:
        people = staff.people(conn, actor.practice_id)
        held = tuple({service_id for row in people for service_id in row["service_ids"]})
        return {"people": [_public(row, actor) for row in people],
                "offices": staff.offices(conn, actor.practice_id),
                "services": staff.services(conn, actor.practice_id, also=held)}


def _access(row: dict[str, Any]) -> dict[str, Any]:
    """What the audit log keeps about a person's access: no name, no email."""
    return {key: row[key] for key in ("role", "all_offices", "office_ids", "all_services",
                                    "service_ids", "is_active")}


@router.post("/team", status_code=201)
def add_person(payload: PersonCreate, actor: Actor):
    try:
        with transaction() as conn:
            row = staff.add_person(
                conn, actor.practice_id, actor_staff_id=actor.staff_id, name=payload.name,
                email=payload.email, role=payload.role, all_offices=payload.all_offices,
                office_ids=payload.office_ids, all_services=payload.all_services,
                service_ids=payload.service_ids,
            )
            _audit(conn, actor, actor.practice_id, "staff.added", "staff", str(row["id"]), _access(row))
    except StaffError as error:
        raise _refuse(error) from None
    return _public(row, actor)


@router.patch("/team/{staff_id}")
def change_person(staff_id: int, payload: PersonUpdate, actor: Actor):
    # null means "not sent": no field here can be emptied.
    changes = payload.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Nothing to change.")
    try:
        with transaction() as conn:
            before, after = staff.change_person(
                conn, actor.practice_id, staff_id, changes, actor_staff_id=actor.staff_id)
            action = ("staff.updated" if before["is_active"] == after["is_active"]
                      else "staff.reactivated" if after["is_active"] else "staff.deactivated")
            _audit(conn, actor, actor.practice_id, action, "staff", str(staff_id), {
                "from": _access(before), "to": _access(after),
                "name_changed": before["display_name"] != after["display_name"],
                "email_changed": before["email"] != after["email"],
            })
    except StaffError as error:
        raise _refuse(error) from None
    return _public(after, actor)


@router.post("/team/{staff_id}/reset-google")
def reset_google(staff_id: int, actor: Actor):
    try:
        with transaction() as conn:
            row = staff.reset_google(conn, actor.practice_id, staff_id, actor_staff_id=actor.staff_id)
            _audit(conn, actor, actor.practice_id, "staff.google_reset", "staff", str(staff_id))
    except StaffError as error:
        raise _refuse(error) from None
    return _public(row, actor)

