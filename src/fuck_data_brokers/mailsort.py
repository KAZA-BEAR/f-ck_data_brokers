"""File broker mail into a parent folder, one subfolder per request status. Off unless the person turns it on."""

from __future__ import annotations

import os
import re
from typing import Any

from . import errors, mailsettings, tracker
from .shapes import MailSettings, Profile, State


DEFAULT_PARENT = 'Data brokers'
READ_YOURSELF = 'read_yourself'
# Mail the reader recognizes but does not act on: it still belongs with the request, in a folder of its own.
MUST_READ = ('unconfirmed', 'stranger', 'unreadable', 'unclear', 'delayed')
LEAF = re.compile(r'^[a-z][a-z0-9_]{0,39}$')


def parent_name(value: object) -> str:
    """A folder name a person typed: no path steps, no line breaks, and not empty."""
    name = str(value or '').strip()
    if not name or len(name) > 80 or any(letter in name for letter in '\r\n\0') or name in ('.', '..') or '/' in name or '\\' in name:
        raise errors.Oops('Enter a folder name of up to 80 letters, with no slash or line break.')
    return name


def config(settings: MailSettings | None = None) -> dict[str, Any]:
    """Whether sorting is on, and the parent folder. Environment values override the saved ones for this run."""
    saved = {}
    if settings is None:
        try:
            saved = mailsettings.load()
        except errors.Oops:
            saved = {}
    else:
        saved = settings
    raw_sort = saved.get('sort')
    stored = raw_sort if isinstance(raw_sort, dict) else {}
    enabled = bool(stored.get('enabled'))
    named_parent = stored.get('parent')
    parent = named_parent if isinstance(named_parent, str) and named_parent else DEFAULT_PARENT
    flag = os.environ.get('FDB_SORT', '').strip().lower()
    if flag in ('on', '1', 'true', 'yes'):
        enabled = True
    elif flag in ('off', '0', 'false', 'no'):
        enabled = False
    named = os.environ.get('FDB_SORT_FOLDER', '').strip()
    if named:
        parent = parent_name(named)
    return {'enabled': enabled, 'parent': parent_name(parent)}


def write_needed(settings: MailSettings | None = None) -> bool:
    """OAuth mail needs a write permission only while sorting is on."""
    return bool(config(settings)['enabled'])


def save(profile: Profile, enabled: bool | None = None, parent: str | None = None) -> dict[str, Any]:
    """Keep the sort setting with the mailbox. A mailbox that was never set up still gets a place to store it."""
    saved = dict(mailsettings.load(profile) or {'email': profile['email'], 'transport': 'smtp'})
    current = config(saved)
    saved['sort'] = {'enabled': current['enabled'] if enabled is None else bool(enabled),
                     'parent': current['parent'] if parent is None else parent_name(parent)}
    mailsettings.save(saved)
    return config(saved)


def status_folder(state: State, item: dict[str, Any]) -> str:
    """The subfolder for one recognized message: a request-state key, or read_yourself."""
    kind = item.get('kind')
    if kind in MUST_READ:
        return READ_YOURSELF
    ref = item.get('ref')
    request = state.get('requests', {}).get(ref) if ref else None
    key = str((request or {}).get('state') or '')
    if key in tracker.STATE_WORDS and key not in ('draft',):
        return key
    return READ_YOURSELF


def folder_path(parent: str, leaf: str, delimiter: str = '/') -> str:
    if not LEAF.fullmatch(leaf):
        leaf = READ_YOURSELF
    return parent_name(parent) + delimiter + leaf


def status_keys() -> tuple[str, ...]:
    """Every subfolder sorting may create, including the one for mail the person must read."""
    keys = [key for key in tracker.STATE_WORDS if key != 'draft']
    return tuple(keys) + (READ_YOURSELF,)


def status_line(settings: MailSettings | None = None) -> str:
    now = config(settings)
    if now['enabled']:
        return 'on, into "' + now['parent'] + '/<status>" (run "sort off" to change it)'
    return 'off (run "sort on" to file broker mail by request status)'


def oauth_note(transport: str) -> str:
    if transport == 'gmail':
        return 'Gmail sign-in must include permission to change mail. Run "setup --mail gmail" again so Google asks for it.'
    if transport == 'graph':
        return 'Microsoft sign-in must include Mail.ReadWrite. Run "setup --mail graph" again so Microsoft asks for it. Add that permission on your app registration too.'
    return ''
