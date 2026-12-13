"""Synthetic-only mail module. No account, network or Outlook access.

The legacy standalone CLI is a compatibility test harness over the same
module validators and implementation, not a second bridge protocol.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass

if __package__:
    from .application_modules import Action, Module, ModuleError, Registry, exact_fields, strict_json, text_field
else:
    from application_modules import Action, Module, ModuleError, Registry, exact_fields, strict_json, text_field

MAX_REQUEST_BYTES = 4096
MAX_QUERY = 160
MAX_RESULTS = 10
InvalidRequest = ModuleError


@dataclass(frozen=True)
class Message:
    id: str
    thread_id: str
    subject: str
    sender: str
    body: str
    unread: bool


_MESSAGES = (
    Message('fixture-001', 'thread-001', 'Workshop planning', 'alex@example.com',
            'Please review the fictional workshop schedule.', False),
    Message('fixture-002', 'thread-001', 'Re: Workshop planning', 'sam@example.com',
            'The fictional schedule is ready for review.', True),
    Message('fixture-003', 'thread-002', 'Design review', 'lee@example.com',
            'Please compare the two fictional layouts.', True),
)
_LEGACY = {'health': 'health', 'search': 'search',
           'list_unread': 'list-unread', 'get_thread': 'get-thread'}


def _empty(value):
    return exact_fields(value, set())


def _limited(value, *, search=False):
    required = {'query'} if search else set()
    if type(value) is not dict or not required <= set(value) <= required | {'limit'}:
        raise ModuleError('invalid mail parameters')
    limit = value.get('limit', MAX_RESULTS)
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ModuleError('invalid mail limit')
    result = {'limit': limit}
    if search:
        query = text_field(value['query'], MAX_QUERY * 4)
        if len(query) > MAX_QUERY or not query.strip():
            raise ModuleError('invalid mail query')
        result['query'] = query
    return result


def _search(value):
    return _limited(value, search=True)


def _thread(value):
    value = exact_fields(value, {'thread_id'})
    thread_id = text_field(value['thread_id'], 64 * 4)
    if len(thread_id) > 64:
        raise ModuleError('invalid thread identity')
    return {'thread_id': thread_id}


MAIL_FIXTURE = Module('mail-fixture', 1, (
    Action('health', 'read', _empty, 1, 4096),
    Action('search', 'read', _search, 1, 4096),
    Action('list-unread', 'read', _limited, 1, 4096),
    Action('get-thread', 'read', _thread, 1, 4096),
))
_REGISTRY = Registry((MAIL_FIXTURE,))


def _metadata(message: Message) -> dict:
    return {'id': message.id, 'thread_id': message.thread_id,
            'subject': message.subject, 'sender': message.sender,
            'unread': message.unread}


def _response(**values: object) -> dict:
    return {'protocol': 1, 'source': 'synthetic', 'ok': True, **values}


def _error() -> dict:
    return {'protocol': 1, 'source': 'synthetic', 'ok': False,
            'error': 'invalid or unsupported request'}


def _execute(prepared):
    operation, params = prepared.action.name, prepared.parameters()
    if operation == 'health':
        result = _response(operations=list(_LEGACY), live_access=False, write_access=False)
    elif operation in ('search', 'list-unread'):
        if operation == 'search':
            needle = params['query'].strip().casefold()
            matches = [m for m in _MESSAGES if any(needle in field.casefold()
                       for field in (m.subject, m.sender, m.body))]
        else:
            matches = [m for m in _MESSAGES if m.unread]
        limit = params['limit']
        result = _response(messages=[_metadata(m) for m in matches[:limit]],
                           truncated=len(matches) > limit)
    elif operation == 'get-thread':
        matches = [m for m in _MESSAGES if m.thread_id == params['thread_id']]
        result = _response(messages=[{**_metadata(m), 'body': m.body} for m in matches],
                           found=bool(matches))
    else:
        raise ModuleError('unsupported mail fixture action')
    return prepared.bound_result(result)


def run_trusted(operation: object) -> bytes:
    """Internal fixture entry, not registered with the daemon."""
    return _execute(_REGISTRY.prepare_trusted(operation))


def dispatch(request: object) -> dict:
    if type(request) is not dict or type(request.get('protocol')) is not int or request['protocol'] != 1:
        raise InvalidRequest('invalid fixture protocol')
    operation = request.get('operation')
    if type(operation) is not str or operation not in _LEGACY:
        raise InvalidRequest('unsupported fixture operation')
    params = {k: v for k, v in request.items() if k not in {'protocol', 'operation'}}
    # Never allow legacy input to replace the internal action/schema identity.
    if {'schema', 'action'} & set(params):
        raise InvalidRequest('unexpected fixture field')
    return json.loads(run_trusted({'name': MAIL_FIXTURE.name, 'action': _LEGACY[operation],
                                   'parameters': {'schema': 1, 'action': _LEGACY[operation], **params}}))


def handle(raw: bytes) -> dict:
    if len(raw) > MAX_REQUEST_BYTES:
        return _error()
    try:
        return dispatch(strict_json(raw))
    except (UnicodeError, ValueError, RecursionError):
        return _error()


def main() -> int:
    result = _error() if len(sys.argv) != 1 else handle(sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1))
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    return 0 if result['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
