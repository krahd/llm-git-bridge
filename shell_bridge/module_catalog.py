"""Common preparation of typed operations after independent enrolment.

The bridge supervisor must verify the installed worker and local profile,
resolve the resource and client, and establish the current session before
calling this code. This catalog does not advertise or run live capabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

if __package__:
    from .application_modules import ModuleError, Registry, canonical
    from .blender_edit import BLENDER_EDIT
    from .blender_inspection import BLENDER_SCOPED
    from .browser_visual import BROWSER_VISUAL
    from .mail_fixture import MAIL_FIXTURE
    from .module_permissions import ModuleIdentity, Operation
else:
    from application_modules import ModuleError, Registry, canonical
    from blender_edit import BLENDER_EDIT
    from blender_inspection import BLENDER_SCOPED
    from browser_visual import BROWSER_VISUAL
    from mail_fixture import MAIL_FIXTURE
    from module_permissions import ModuleIdentity, Operation


APPLICATIONS = Registry((BLENDER_SCOPED, BLENDER_EDIT, BROWSER_VISUAL, MAIL_FIXTURE))
_OPERATION_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class ReviewedProfile:
    identity: ModuleIdentity
    actions: frozenset[str]
    recurring_actions: frozenset[str]

    def __post_init__(self):
        if (type(self.actions) is not frozenset or not self.actions
                or type(self.recurring_actions) is not frozenset
                or not self.recurring_actions <= self.actions):
            raise ModuleError("invalid independently reviewed module profile actions")


def prepare_module_operation(
    trusted_operation: object,
    profile: ReviewedProfile,
    *,
    operation_id: str,
    effective_timeout: int,
    source_request_sha256: str,
    verified_session_sha256: str | None = None,
) -> Operation:
    prepared = APPLICATIONS.prepare_trusted(trusted_operation)
    if prepared.action.name not in profile.actions:
        raise ModuleError("module action is outside the reviewed profile")
    if type(effective_timeout) is not int or not 1 <= effective_timeout <= prepared.action.max_seconds:
        raise ModuleError("module timeout exceeds its declared bound")
    if (type(operation_id) is not str or not _OPERATION_ID.fullmatch(operation_id)
            or type(source_request_sha256) is not str or not _SHA256.fullmatch(source_request_sha256)):
        raise ModuleError("module operation requires a verified durable request identity")
    identity = hashlib.sha256(canonical({
        "operation_id": operation_id,
        "source_request_sha256": source_request_sha256,
        "module": prepared.module,
        "schema": prepared.schema,
        "action": prepared.action.name,
        "parameters": prepared.parameters(),
        "timeout": effective_timeout,
    })).hexdigest()
    return Operation(prepared, profile.identity, identity, verified_session_sha256)
