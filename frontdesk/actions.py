"""Actions on mail. Every action follows one shape:

1. resolve the item from the store (never from client-supplied fields);
2. write a PENDING row keyed by the client's per-click idempotency key first, so a double-click,
   a retry or a crash cannot repeat the side effect unnoticed; a request whose effect already
   holds (archiving a thread that is already archived) is a no-op;
3. call Gmail with the separate actions token (`frontdesk authorize-actions`), after checking it
   belongs to the same account as the item;
4. record done or failed.

Archive removes the INBOX label: reversible, and Undo adds it back. Save draft creates a Gmail
draft in the thread from the text the owner sees in the box (never the model's text unedited
by the page, never recipients from the body); it refuses if a new message arrived since the page
loaded the thread. In demo mode (gmail=None) the store side runs and Gmail is skipped, so the
flow is visible without an account."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

import requests
from google.auth.exceptions import GoogleAuthError, TransportError

from . import drafting
from .gmail.client import GmailClient, GmailError
from .items import GMAIL_THREAD
from .store import Store


class ActionError(Exception):
    """Shown to the owner as-is; never carries mail content."""


def _native_id(item_id: str) -> str:
    source, _, native = item_id.partition(":")
    if source != "gmail" or not native:
        raise ActionError(f"not a Gmail thread: {item_id}")
    return native


def _check_account(gmail: GmailClient, account: str) -> None:
    owner = gmail.profile_email().lower()
    if owner != account.lower():
        raise ActionError(f"the actions token is for {owner}, but this thread is in {account}")


# A dropped connection or a credential refresh that fails mid-call. Label changes are idempotent,
# so the owner can simply try again.
_UNREACHABLE = (requests.RequestException, GoogleAuthError)
_TRY_AGAIN = "Gmail did not answer; try again"

_CLIENT_KEY = re.compile(r"[A-Za-z0-9-]{8,64}")


def set_archived(store: Store, item_id: str, archived: bool, gmail: GmailClient | None,
                 client_key: str) -> dict:
    if not _CLIENT_KEY.fullmatch(client_key or ""):
        raise ActionError("missing or malformed idempotency key")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    kind = "archive" if archived else "unarchive"
    key = f"{kind}:{item_id}:{client_key}"
    prior = store.action(key)
    if prior is not None and prior["status"] == "done":
        return {"status": "already_done", "kind": kind}
    if store.is_hidden(item_id) == archived:
        return {"status": "already_done", "kind": kind}
    try:
        action_id = store.begin_action(key, item_id, kind, {})
    except sqlite3.IntegrityError:
        if prior is None:   # a concurrent request inserted it between our read and write
            raise ActionError("this action is already in progress") from None
        action_id = prior["id"]   # a failed attempt being retried: reuse its row
    try:
        if gmail is not None:
            _check_account(gmail, item.account)
            if archived:
                gmail.modify_thread(_native_id(item_id), remove=["INBOX"])
            else:
                gmail.modify_thread(_native_id(item_id), add=["INBOX"])
    except (GmailError, ActionError) as e:
        store.finish_action(action_id, "failed")
        raise ActionError(str(e)) from e
    except _UNREACHABLE as e:
        store.finish_action(action_id, "failed")
        raise ActionError(_TRY_AGAIN) from e
    if archived:
        store.hide(item_id, "archived")
    else:
        store.unhide(item_id)
    store.finish_action(action_id, "done")
    return {"status": "done", "kind": kind}


# What each action on an unstored search result does to its Gmail labels; Undo is the reverse.
RESULT_OPS = {"inbox": (["INBOX"], []), "archive": ([], ["INBOX"]), "read": ([], ["UNREAD"]),
              "unread": (["UNREAD"], []), "star": (["STARRED"], []), "unstar": ([], ["STARRED"])}


def result_op(item_id: str, op: str, gmail: GmailClient | None) -> dict:
    """An action on a Gmail search result FrontDesk has not stored: one label change on the
    thread in Gmail, nothing stored and no model call. Label changes are idempotent, so a retry
    or a repeated click is harmless."""
    m = GMAIL_THREAD.fullmatch(item_id or "")
    if not m:
        raise ActionError("not a Gmail thread id")
    if op not in RESULT_OPS:
        raise ActionError(f"unknown action on a search result: {op}")
    if gmail is None:
        return {"status": "done", "demo": True, "op": op}
    add, remove = RESULT_OPS[op]
    try:
        gmail.modify_thread(m.group(1), add=add, remove=remove)
    except GmailError as e:
        raise ActionError(str(e)) from e
    except _UNREACHABLE as e:
        raise ActionError(_TRY_AGAIN) from e
    return {"status": "done", "op": op}


def move_to_inbox(store: Store, item_id: str, gmail: GmailClient | None, client_key: str) -> dict:
    """Put a Gmail thread that is not in the inbox (one kept from a search) back in Gmail's
    inbox. It stays kept, so sync keeps it current even when it is older than the sync window;
    archiving or marking it done later ends that, as for any kept thread."""
    if not _CLIENT_KEY.fullmatch(client_key or ""):
        raise ActionError("missing or malformed idempotency key")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    if item.source != "gmail":
        raise ActionError("only a Gmail thread has an inbox to move to")
    if "INBOX" in item.labels:
        return {"status": "already_done", "kind": "inbox"}
    key = f"inbox:{item_id}:{client_key}"
    prior = store.action(key)
    if prior is not None and prior["status"] == "done":
        return {"status": "already_done", "kind": "inbox"}
    try:
        action_id = store.begin_action(key, item_id, "inbox", {})
    except sqlite3.IntegrityError:
        if prior is None:
            raise ActionError("this action is already in progress") from None
        action_id = prior["id"]
    try:
        if gmail is not None:
            _check_account(gmail, item.account)
            gmail.modify_thread(_native_id(item_id), add=["INBOX"])
    except (GmailError, ActionError) as e:
        store.finish_action(action_id, "failed")
        raise ActionError(str(e)) from e
    except _UNREACHABLE as e:
        store.finish_action(action_id, "failed")
        raise ActionError(_TRY_AGAIN) from e
    store.set_labels(item_id, [*item.labels, "INBOX"])
    store.unhide(item_id)
    store.finish_action(action_id, "done")
    return {"status": "done", "kind": "inbox"}


def set_starred(store: Store, item_id: str, starred: bool, gmail: GmailClient | None,
                client_key: str) -> dict:
    """Star or unstar a thread, the same shape as archive. Gmail: add or remove the STARRED
    label on the thread (every message in it), with the actions token. Slack: a flag kept in
    FrontDesk only, because Slack has no supported API for saving a message for later
    (stars.add still answers but has had no user-visible effect since 2023). In demo mode
    (gmail=None) only the store changes."""
    if not _CLIENT_KEY.fullmatch(client_key or ""):
        raise ActionError("missing or malformed idempotency key")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    kind = "star" if starred else "unstar"
    key = f"{kind}:{item_id}:{client_key}"
    prior = store.action(key)
    if prior is not None and prior["status"] == "done":
        return {"status": "already_done", "kind": kind, "starred": starred}
    if store.is_starred(item) == starred:
        return {"status": "already_done", "kind": kind, "starred": starred}
    try:
        action_id = store.begin_action(key, item_id, kind, {})
    except sqlite3.IntegrityError:
        if prior is None:
            raise ActionError("this action is already in progress") from None
        action_id = prior["id"]
    if item.source == "slack":
        store.set_local_star(item_id, starred)
        store.finish_action(action_id, "done")
        return {"status": "done", "kind": kind, "starred": starred, "local": True}
    try:
        if gmail is not None:
            _check_account(gmail, item.account)
            if starred:
                gmail.modify_thread(_native_id(item_id), add=["STARRED"])
            else:
                gmail.modify_thread(_native_id(item_id), remove=["STARRED"])
    except (GmailError, ActionError) as e:
        store.finish_action(action_id, "failed")
        raise ActionError(str(e)) from e
    except _UNREACHABLE as e:
        store.finish_action(action_id, "failed")
        raise ActionError(_TRY_AGAIN) from e
    labels = [lb for lb in item.labels if lb != "STARRED"] + (["STARRED"] if starred else [])
    store.set_labels(item_id, labels)
    store.finish_action(action_id, "done")
    return {"status": "done", "kind": kind, "starred": starred}


MAX_DRAFT_CHARS = 20_000
_PLACEHOLDER = re.compile(r"\[[^\]\n]{1,80}\]")


def save_draft(store: Store, item_id: str, body: object, seen_updated_at: str,
               gmail: GmailClient | None, client_key: str, reply_all: bool = False) -> dict:
    """A threaded Gmail draft from exactly the text in the box. Drafts only: nothing here sends."""
    if not _CLIENT_KEY.fullmatch(client_key or ""):
        raise ActionError("missing or malformed idempotency key")
    if not isinstance(body, str) or not body.strip():
        raise ActionError("the reply is empty")
    if len(body) > MAX_DRAFT_CHARS:
        raise ActionError("the reply is too long")
    if _PLACEHOLDER.search(body):
        raise ActionError("fill in the [bracketed] parts first")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    if item.updated_at != seen_updated_at:
        raise ActionError("a new message arrived in this thread; reload before saving")
    key = f"draft:{item_id}:{client_key}"
    prior = store.action(key)
    if prior is not None:
        if prior["status"] == "done":
            return json.loads(prior["payload"])
        if prior["status"] == "unknown":
            raise ActionError("an earlier save may have gone through; check Gmail Drafts")
    sha = hashlib.sha256(body.encode()).hexdigest()
    try:
        action_id = store.begin_action(key, item_id, "draft", {"body_sha256": sha})
    except sqlite3.IntegrityError:
        if prior is None:
            raise ActionError("this save is already in progress") from None
        action_id = prior["id"]
    if gmail is None:
        result = {"status": "done", "kind": "draft", "demo": True,
                  "note": "Demo mode: nothing was saved to Gmail."}
        store.finish_action(action_id, "done", result)
        return result
    try:
        _check_account(gmail, item.account)
        d = drafting.save_reply(gmail, _native_id(item_id), body, reply_all=reply_all)
    except (GmailError, ActionError, drafting.DraftError) as e:
        store.finish_action(action_id, "failed")
        raise ActionError(str(e)) from e
    except TransportError as e:   # before the create call or during it: say we don't know
        store.finish_action(action_id, "unknown")
        raise ActionError("Gmail did not answer; check Drafts before trying again") from e
    except GoogleAuthError as e:   # the token could not be refreshed: nothing was created
        store.finish_action(action_id, "failed")
        raise ActionError("Gmail would not accept the saved sign-in; reconnect Gmail actions") \
            from e
    except requests.RequestException as e:
        # The create call is not retried: it may have reached Gmail. Record that we don't know.
        store.finish_action(action_id, "unknown")
        raise ActionError("Gmail did not answer; check Drafts before trying again") from e
    result = {"status": "done", "kind": "draft", "draft_id": d.draft_id, "url": d.url,
              "body_sha256": sha}
    store.finish_action(action_id, "done", result)
    from .usage import origin_of
    store.log_usage("draft", source=item.source, origin=origin_of(store, item, body))
    return result


def relabel(store: Store, item_id: str, bucket: str) -> dict:
    """The owner moves a thread to another bucket. Local only (no Gmail call); the correction is
    kept as a private label and wins over the model until a new message arrives."""
    from .items import BUCKETS
    if bucket not in BUCKETS:
        raise ActionError(f"unknown bucket {bucket!r}")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    store.set_label(item, bucket)
    return {"status": "done", "kind": "relabel", "bucket": bucket}


def set_done(store: Store, item_id: str, done: bool) -> dict:
    """Done: handled, so hide it in FrontDesk only (nothing changes in Gmail or Slack). It
    comes back by itself when a new message arrives. Undo shows it again."""
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    if done:
        store.hide(item_id, "done", item.updated_at)
    else:
        store.unhide(item_id)
    return {"status": "done", "kind": "done" if done else "undone"}


def mark_read(store: Store, item_id: str, gmail: GmailClient | None, slack=None) -> dict:
    """Mark a thread read where it lives, once the owner has opened it in FrontDesk.
    Gmail: remove UNREAD from the thread. Slack DMs and group DMs: move the read position to
    the newest message. Slack channel threads: read in FrontDesk only (no public API moves a
    thread's read position, and marking the whole channel would hide other unread messages);
    syncs keep it read here until a newer message arrives."""
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    if item.source == "slack" and not item_id.endswith(":dm"):
        newest = (store.slack_read(item_id) or {}).get("newest") or f"{time.time():.6f}"
        store.set_local_read(item_id, newest)
        store.set_labels(item_id, [lb for lb in item.labels if lb != "UNREAD"])
        moved = _follow_in_slack(store, slack, item_id.split(":", 2)[1]) if slack else None
        return {"status": "done", "here_only": moved is None, "slack_marked": moved}
    if item_id in store.local_unread_ids():
        # Marked unread in FrontDesk only (Slack): reading it here clears that mark, whether or
        # not Slack itself can be told.
        store.set_local_unread(item_id, False)
        store.set_labels(item_id, [lb for lb in item.labels if lb != "UNREAD"])
        item = store.get_item(item_id)
        if item is None:
            raise ActionError("unknown thread (it may have been synced away)")
    if "UNREAD" not in item.labels:
        return {"status": "already_read"}
    if item.source == "slack":
        channel = item_id.split(":", 2)[1]
        if slack is not None:
            # A DM's deep link points at its newest message: .../archives/<ch>/p<ts digits>.
            m = re.search(r"/p(\d{10})(\d{6})", item.url)
            if not m:
                raise ActionError("can't find the newest message to mark read")
            newest = f"{m.group(1)}.{m.group(2)}"
            try:
                slack.mark(channel, newest)
            except Exception as e:  # noqa: BLE001 - surfaced to the owner as a short error
                raise ActionError(f"Slack would not mark it read ({e})") from e
    elif gmail is not None:
        _check_account(gmail, item.account)
        try:
            gmail.modify_thread(_native_id(item_id), remove=["UNREAD"])
        except GmailError as e:
            raise ActionError(str(e)) from e
        except _UNREACHABLE as e:
            raise ActionError(_TRY_AGAIN) from e
    store.set_labels(item_id, [lb for lb in item.labels if lb != "UNREAD"])
    store.set_local_unread(item_id, False)
    return {"status": "done"}


def _follow_in_slack(store: Store, slack, channel: str) -> str | None:
    """Move the channel's Slack read position over what the owner has now handled here (see
    slack.sync.advance_channel_mark: it stops at the first message not read or done in
    FrontDesk). Best effort: a missing scope or a failed call leaves it to the next sync."""
    from .slack.sync import advance_channel_mark
    try:
        owner = slack.auth_test()["user_id"]
        last_read = slack.info(channel).get("last_read")
        if last_read in (None, ""):
            return None
        return advance_channel_mark(store, slack, channel, owner, float(last_read),
                                    slack.history(channel, str(last_read)))
    except Exception:  # noqa: BLE001 - Slack stays as it was; the page says "read here"
        return None


def mark_unread(store: Store, item_id: str, gmail: GmailClient | None) -> dict:
    """The owner marks a thread unread (Shift+U). Gmail: add UNREAD to the thread, so Gmail
    shows it unread too. Slack: its API cannot mark a message unread with FrontDesk's scopes, so
    the mark is kept in FrontDesk only (like the Slack star) until the owner reads it here."""
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    if item.source == "slack":
        store.set_local_unread(item_id, True)
    elif gmail is not None:
        _check_account(gmail, item.account)
        try:
            gmail.modify_thread(_native_id(item_id), add=["UNREAD"])
        except GmailError as e:
            raise ActionError(str(e)) from e
        except _UNREACHABLE as e:
            raise ActionError(_TRY_AGAIN) from e
    if "UNREAD" not in item.labels:
        store.set_labels(item_id, [*item.labels, "UNREAD"])
    return {"status": "done"}


# ---- owner-side memory: people's notes and "What's going on". Local only. Every write names its
# author ('owner' from the page, 'session:<name>' from the CLI); there is no default. Delete, merge,
# confirm and naming are the owner's alone, checked again in the store. A record for honest
# writers, not a security boundary (see store.check_author).
def _memory(fn, *args) -> dict:
    from .store import InvalidMemory
    try:
        fn(*args)
    except InvalidMemory as e:
        raise ActionError(str(e)) from e
    return {"status": "done"}


def _author(author) -> str:
    from .store import InvalidMemory, check_author
    try:
        return check_author(author)
    except InvalidMemory as e:
        raise ActionError(str(e)) from e


def _confirmer(author) -> None:
    from .store import OWNER
    if _author(author) != OWNER:
        raise ActionError("only the owner can confirm")


def _owner(author, what: str) -> None:
    from .store import OWNER
    if _author(author) != OWNER:
        raise ActionError(f"only the owner can {what}")


def _situation_id(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ActionError("expected a situation item id")
    return value


def _person_id(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ActionError("expected a person id")
    return value


def save_note(store: Store, who, text, author, append: bool = False) -> dict:
    if not isinstance(who, str) or not isinstance(text, str):
        raise ActionError("expected {who, text, author}")
    return _memory(store.save_note, who, text, author, bool(append))


def save_suggested_note(store: Store, item_id, who, text, author) -> dict:
    """The owner clicked "Save note for <who>" under an Ask answer. `who` is model output, so it
    must resolve to a participant of that thread (never the owner); otherwise nothing is saved.
    The text is appended to that person's note."""
    from .assist import resolve_participant
    _author(author)
    if not isinstance(item_id, str) or not isinstance(who, str) or not isinstance(text, str):
        raise ActionError("expected {item_id, who, text, author}")
    item = store.get_item(item_id)
    if item is None:
        raise ActionError("unknown thread (it may have been synced away)")
    key = resolve_participant(item, who)
    if key is None:
        raise ActionError("that suggestion names someone who is not in this thread; "
                          "nothing was saved")
    return _memory(store.save_note, key, text, author, True)


def confirm_note(store: Store, who, author) -> dict:
    _confirmer(author)
    if not isinstance(who, str):
        raise ActionError("expected {who, author}")
    return _memory(store.confirm_note, who, author)


def person_update(store: Store, person_id, text, author, name=None) -> dict:
    if not isinstance(text, str) or (name is not None and not isinstance(name, str)):
        raise ActionError("expected {id, text, author} and an optional name")
    if name is not None:
        _owner(author, "name a person")
    return _memory(store.update_person, _person_id(person_id), text, author, name)


def person_confirm(store: Store, person_id, author) -> dict:
    _confirmer(author)
    return _memory(store.confirm_person, _person_id(person_id), author)


def person_delete(store: Store, person_id, author) -> dict:
    _owner(author, "delete a person")
    return _memory(store.delete_person, _person_id(person_id), author)


def person_merge(store: Store, person_id, into, author) -> dict:
    _owner(author, "merge people")
    return _memory(store.merge_people, _person_id(person_id), _person_id(into), author)


def situation_add(store: Store, text, author) -> dict:
    return _memory(store.add_situation, text, author)


def situation_update(store: Store, item_id, text, author) -> dict:
    return _memory(store.update_situation, _situation_id(item_id), text, author)


def situation_confirm(store: Store, item_id, author) -> dict:
    _confirmer(author)
    return _memory(store.confirm_situation, _situation_id(item_id))


def situation_reopen(store: Store, item_id, author) -> dict:
    _author(author)
    return _memory(store.reopen_situation, _situation_id(item_id))


def situation_delete(store: Store, item_id, author) -> dict:
    _owner(author, "delete a situation item")
    return _memory(store.delete_situation, _situation_id(item_id))
