"""Match reviewed module grants to independently resolved operation identities.

The native supervisor supplies verified client, session and local resource
identities. Fields asserted by a mailbox request cannot establish those
identities. The registry supplies the action. Durable admission and the grant
store own consumption, revocation and recovery.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

if __package__:
    from .application_modules import ModuleError, Prepared
else:
    from application_modules import ModuleError, Prepared


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class Choice(Enum):
    ONCE = "allow-once"
    SESSION = "allow-for-session"
    ALL_REVIEWED = "allow-all-reviewed"


def _digest(value: str) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


@dataclass(frozen=True)
class ModuleIdentity:
    """Immutable identity of the installed, enrolled module and resource."""

    name: str
    schema: int
    worker_sha256: str
    profile_sha256: str
    resource_sha256: str
    client_sha256: str

    def __post_init__(self):
        if (type(self.name) is not str or type(self.schema) is not int
                or not all(_digest(value) for value in (
                    self.worker_sha256, self.profile_sha256,
                    self.resource_sha256, self.client_sha256,
                ))):
            raise ModuleError("invalid resolved module permission identity")


@dataclass(frozen=True)
class Operation:
    prepared: Prepared
    identity: ModuleIdentity
    request_sha256: str
    session_sha256: str | None = None

    def __post_init__(self):
        if (self.identity.name != self.prepared.module
                or self.identity.schema != self.prepared.schema
                or not _digest(self.request_sha256)
                or (self.session_sha256 is not None and not _digest(self.session_sha256))):
            raise ModuleError("invalid resolved module operation identity")


@dataclass(frozen=True)
class Grant:
    choice: Choice
    identity: ModuleIdentity
    actions: frozenset[str]
    request_sha256: str | None = None
    session_sha256: str | None = None

    def __post_init__(self):
        if (type(self.actions) is not frozenset or not self.actions
                or not all(type(action) is str and action for action in self.actions)):
            raise ModuleError("invalid reviewed action set")
        if self.choice is Choice.ONCE:
            valid = len(self.actions) == 1 and _digest(self.request_sha256) and self.session_sha256 is None
        elif self.choice is Choice.SESSION:
            valid = self.request_sha256 is None and _digest(self.session_sha256)
        else:
            valid = self.choice is Choice.ALL_REVIEWED and self.request_sha256 is self.session_sha256 is None
        if not valid:
            raise ModuleError("invalid reviewed grant scope")

    def matches(self, operation: Operation) -> bool:
        """Match an active grant; the caller must independently check revocation."""
        if self.identity != operation.identity or operation.prepared.action.name not in self.actions:
            return False
        if self.choice is Choice.ONCE:
            return self.request_sha256 is not None and self.request_sha256 == operation.request_sha256
        if self.choice is Choice.SESSION:
            return self.session_sha256 is not None and self.session_sha256 == operation.session_sha256
        return self.choice is Choice.ALL_REVIEWED


def grant_reviewed(
    operation: Operation,
    choice: Choice,
    *,
    recurring_actions: frozenset[str],
    reviewed_actions: frozenset[str],
) -> Grant:
    """Create the grant described by one local approval review.

    The independently enrolled profile supplies recurring_actions, and the
    native review enumerates reviewed_actions for this exact project scope.
    """
    action = operation.prepared.action.name
    if (choice is Choice.ONCE and type(reviewed_actions) is frozenset
            and reviewed_actions == frozenset({action})):
        return Grant(choice, operation.identity, reviewed_actions, request_sha256=operation.request_sha256)
    if (type(recurring_actions) is not frozenset or type(reviewed_actions) is not frozenset
            or action not in reviewed_actions or not reviewed_actions <= recurring_actions):
        raise ModuleError("approval exceeds the reviewed recurring actions")
    if choice is Choice.SESSION:
        if operation.session_sha256 is None:
            raise ModuleError("approval requires a current verified client session")
        return Grant(choice, operation.identity, reviewed_actions, session_sha256=operation.session_sha256)
    if choice is Choice.ALL_REVIEWED:
        return Grant(choice, operation.identity, reviewed_actions)
    raise ModuleError("invalid approval scope for this operation")
