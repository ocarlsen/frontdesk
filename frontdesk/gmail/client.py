"""A deliberately small Gmail REST client: the three read calls ingest needs, with retry on
rate limits and server errors. Exceptions carry status, endpoint and Google's own error message
only, never a raw response body, since bodies can echo mail content into logs."""
from __future__ import annotations

import time
from collections.abc import Sequence

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class GmailError(RuntimeError):
    def __init__(self, status: int, endpoint: str, message: str = ""):
        self.status = status
        self.endpoint = endpoint
        super().__init__(f"Gmail API {status} on {endpoint}" + (f": {message}" if message else ""))


def _error_message(resp) -> str:
    try:
        err = resp.json().get("error", {})
    except ValueError:
        return ""
    msg = err.get("message", "") if isinstance(err, dict) else ""
    return str(msg)[:300]


class GmailClient:
    def __init__(self, creds: Credentials, retries: int = 4, backoff: float = 1.0,
                 timeout: float = 30.0):
        self.creds = creds
        self.session = AuthorizedSession(creds)
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout

    def clone(self) -> GmailClient:
        """A client with its own HTTP session on the same credentials, for one worker thread
        (a requests session is not guaranteed safe to share across threads)."""
        return GmailClient(self.creds, self.retries, self.backoff, self.timeout)

    def _get(self, endpoint: str, params: dict | None = None) -> dict:
        return self._request("GET", endpoint, params=params)

    def _request(self, method: str, endpoint: str, params: dict | None = None,
                 body: dict | None = None, retry: bool = True) -> dict:
        """retry=False for calls that are not safe to repeat (creating a draft, sending): a
        timeout there may have succeeded, so the caller must reconcile, not resend."""
        url = f"{BASE}/{endpoint}"
        for attempt in range(self.retries + 1):
            resp = self.session.request(method, url, params=params, json=body,
                                        timeout=self.timeout)  # pyright: ignore[reportArgumentType]  # google-auth infers int from its default (120); requests takes float
            if resp.status_code in (200, 204):
                return resp.json() if resp.content else {}
            if retry and resp.status_code in RETRY_STATUSES and attempt < self.retries:
                retry_after = resp.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else self.backoff * 2 ** attempt
                time.sleep(delay)
                continue
            raise GmailError(resp.status_code, endpoint, _error_message(resp))
        raise AssertionError("unreachable")

    def profile_email(self) -> str:
        return self._get("profile")["emailAddress"]

    def profile(self) -> dict:
        """emailAddress and historyId, which changes whenever anything in the mailbox does."""
        return self._get("profile")

    def list_thread_ids(self, query: str, max_threads: int) -> list[str]:
        ids: list[str] = []
        page_token = None
        while len(ids) < max_threads:
            params = {"q": query, "maxResults": min(500, max_threads - len(ids))}
            if page_token:
                params["pageToken"] = page_token
            data = self._get("threads", params)
            ids.extend(t["id"] for t in data.get("threads", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return ids[:max_threads]

    def get_thread(self, thread_id: str, fmt: str = "full") -> dict:
        """fmt "metadata" returns headers and labels without bodies (a third of the quota)."""
        return self._get(f"threads/{thread_id}", {"format": fmt})

    def modify_thread(self, thread_id: str, add: Sequence[str] = (),
                      remove: Sequence[str] = ()) -> dict:
        """Label changes are idempotent (removing INBOX twice is a no-op), so retry is safe."""
        return self._request("POST", f"threads/{thread_id}/modify",
                             body={"addLabelIds": list(add), "removeLabelIds": list(remove)})

    def create_draft(self, body: dict) -> dict:
        """Not retried: a timeout may have created it, and a retry would make a duplicate."""
        return self._request("POST", "drafts", body=body, retry=False)

    def send_message(self, raw: str, thread_id: str | None = None) -> dict:
        """Not retried, ever: a timeout may already have sent it."""
        body: dict = {"raw": raw}
        if thread_id:
            body["threadId"] = thread_id
        return self._request("POST", "messages/send", body=body, retry=False)

    def get_draft(self, draft_id: str, fmt: str = "full") -> dict:
        return self._get(f"drafts/{draft_id}", {"format": fmt})

    def list_drafts(self, max_drafts: int = 500) -> list[dict]:
        """Every draft as {id, message: {id, threadId}}, to map a DRAFT message to its draft."""
        out: list[dict] = []
        page_token = None
        while len(out) < max_drafts:
            params = {"maxResults": min(500, max_drafts - len(out))}
            if page_token:
                params["pageToken"] = page_token
            data = self._get("drafts", params)
            out.extend(data.get("drafts", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return out[:max_drafts]

    def update_draft(self, draft_id: str, body: dict) -> dict:
        """Replaces the draft's message. Safe to retry: a second identical PUT changes nothing."""
        return self._request("PUT", f"drafts/{draft_id}", body=body)

    def delete_draft(self, draft_id: str) -> None:
        self._request("DELETE", f"drafts/{draft_id}")

    def get_attachment(self, message_id: str, attachment_id: str) -> str:
        """Base64url data of one attachment (used for inline cid: images)."""
        return self._get(f"messages/{message_id}/attachments/{attachment_id}")["data"]
