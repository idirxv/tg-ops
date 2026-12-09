"""Thin blocking client for the Dockhand REST API.

Callers in async code must wrap calls in ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
import threading
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)


class DockhandError(Exception):
    """A Dockhand API call failed."""


class DockhandTimeout(DockhandError):
    """Dockhand accepted the request but did not answer in time.

    Unlike a connection failure, the operation may still be running.
    """


class DockhandClient:
    # (connect, read) timeouts: listing is quick; actions may pull images.
    LIST_TIMEOUT = (5, 15)
    ACTION_TIMEOUT = (5, 180)

    def __init__(self, base_url: str, token: str, env: str | None = None):
        self._base = base_url.rstrip("/")
        self._token = token
        self._env = env
        # requests.Session is not thread-safe; keep one per worker thread so
        # concurrent asyncio.to_thread calls don't share mutable session state.
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._sessions: list[requests.Session] = []

    def _get_session(self) -> requests.Session:
        session: requests.Session | None = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            # Never pick up container proxy env vars or .netrc for internal API calls.
            session.trust_env = False
            session.headers["Authorization"] = f"Bearer {self._token}"
            session.headers["Accept"] = "application/json"
            self._local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return session

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            session.close()

    def list_stacks(self) -> list[dict]:
        resp = self._request("GET", "/api/stacks", self.LIST_TIMEOUT)
        try:
            return resp.json()
        except ValueError as exc:
            raise DockhandError("Dockhand returned invalid JSON") from exc

    def stack_action(self, name: str, action: str) -> None:
        """Run "start", "stop" or "restart" on a stack.

        The body is never read: only the status code carries the outcome,
        and Dockhand may answer with no body at all.
        """
        self._request(
            "POST",
            f"/api/stacks/{quote(name, safe='')}/{action}",
            self.ACTION_TIMEOUT,
        )

    def _request(
        self, method: str, path: str, timeout: tuple[int, int]
    ) -> requests.Response:
        url = f"{self._base}{path}"
        params = {"env": self._env} if self._env else None
        try:
            resp = self._get_session().request(
                method,
                url,
                params=params,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.ReadTimeout as exc:
            log.error("%s %s timed out after %ss", method, url, timeout[1])
            raise DockhandTimeout(
                f"Dockhand did not answer within {timeout[1]}s"
            ) from exc
        except requests.RequestException as exc:
            log.error("%s %s failed: %s", method, url, exc)
            raise DockhandError(
                f"Dockhand unreachable ({exc.__class__.__name__})"
            ) from exc
        if 300 <= resp.status_code < 400:
            location = resp.headers.get("Location", "")
            log.error(
                "%s %s -> unexpected redirect HTTP %s (Location: %s)",
                method,
                url,
                resp.status_code,
                location[:200],
            )
            raise DockhandError(
                f"Dockhand returned unexpected redirect (HTTP {resp.status_code})"
            )
        if resp.status_code == 401:
            raise DockhandError("Dockhand rejected the API token (401)")
        if resp.status_code == 403:
            raise DockhandError("Dockhand denied permission (403)")
        if not resp.ok:
            log.error(
                "%s %s -> HTTP %s: %s", method, url, resp.status_code, resp.text[:200]
            )
            raise DockhandError(f"Dockhand returned HTTP {resp.status_code}")
        return resp
