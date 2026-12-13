"""Sign in with ChatGPT: your ChatGPT plan writes the questions, in place of an API key.

This is OpenAI's open-source flow (developers.openai.com/siwc/token-sharing-open-source): no app registration and
no client secret. The first sign-in registers this install with client_id "dynamic_agent_client"; OpenAI returns
an "oaiapp_" client id that every later sign-in and refresh uses. The browser comes back to this dashboard at
http://127.0.0.1:<port>/auth/callback, the loopback address OpenAI requires.

What it can do: text through the Responses API, paid from the plan's allowance for apps (chatgpt.com/settings/usage).
What it can't: realtime voice. OpenAI's plan usage doesn't cover audio, so voice mock interviews still need an API key.

The tokens live in models.json (owner-only, 0600) and never reach the page."""
import base64
import hashlib
import http.client
import json
import secrets
import ssl
import threading
import time
import urllib.parse
import uuid

import polymath_writer as writer

AUTHORIZE = "https://auth.openai.com/api/accounts/authorize"
TOKEN = "https://auth.openai.com/api/accounts/oauth/token"
DISCOVERY = "https://auth.openai.com/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
API = "https://api.openai.com/v1"
USAGE_PAGE = "https://chatgpt.com/settings/usage"
NEW_CLIENT = "dynamic_agent_client"
APP_NAME = "Polymath"
CALLBACK = "/auth/callback"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
PENDING_SECONDS = 600
MAX_PENDING = 5
REFRESH_EARLY = 120          # refresh this many seconds before the access token runs out
DISCONNECTED = {"invalid_grant", "invalid_refresh_token", "refresh_token_expired", "refresh_token_invalidated",
                "refresh_token_reused", "subscription_sharing_invalid_user", "invalid_client"}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def challenge(verifier: str) -> str:
    return b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def claims(id_token: str) -> dict:
    """The ID token's claims. It came straight from OpenAI's token endpoint over TLS, so its signature isn't
    re-checked (OpenID Connect Core 3.1.3.7); the nonce is."""
    try:
        part = str(id_token).split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, TypeError):
        return {}


def error_code(raw: bytes) -> tuple:
    """(code, message) from an OpenAI error body, whichever shape it came in."""
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return "", raw.decode("utf-8", "replace")[:200].strip()
    if not isinstance(data, dict):
        return "", ""
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or ""), str(err.get("message") or "")[:200]
    if isinstance(err, str):
        return err, str(data.get("error_description") or "")[:200]
    return "", str(data.get("detail") or "")[:200]


def https_request(method: str, url: str, body: bytes = None, headers: dict = None, timeout: float = 30) -> tuple:
    parts = urllib.parse.urlsplit(url)
    conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=ssl.create_default_context())
    try:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        conn.request(method, path, body=body, headers={"User-Agent": "polymath", **(headers or {})})
        response = conn.getresponse()
        return response.status, response.read(8 * 1024 * 1024)
    except (OSError, http.client.HTTPException):
        raise writer.WriterError("OpenAI isn't reachable. Check your internet connection.", "model_offline")
    finally:
        conn.close()


class Account:
    """The ChatGPT sign-in for one Polymath data folder: starting it, finishing it, and keeping its token fresh."""

    def __init__(self, read, write, transport=None, clock=None):
        self.read, self.write = read, write            # read() -> models.json as a dict; write(change)
        self.transport = transport or https_request
        self.clock = clock or time.time
        self.pending = {}
        self.lock = threading.Lock()
        self.refreshing = threading.Lock()             # the refresh token rotates: one refresh at a time
        self.problem = ""                              # why the last sign-in didn't finish, for the page

    def _saved(self) -> dict:
        data = self.read().get("chatgpt")
        return data if isinstance(data, dict) else {}

    def view(self) -> dict:
        s = self._saved()
        return {"signed_in": bool(s.get("refresh_token")), "email": s.get("email") or "", "name": s.get("name") or "",
                "usage_page": USAGE_PAGE, "problem": self.problem}

    # -- signing in --
    def start(self, port: int) -> dict:
        saved = self._saved()
        host_id = saved.get("host_id")
        if not host_id:
            host_id = f"urn:uuid:{uuid.uuid4()}"
            self.write(lambda c: c.setdefault("chatgpt", {}).setdefault("host_id", host_id))
            host_id = self._saved().get("host_id") or host_id
        self.problem = ""
        client = saved.get("client_id") or NEW_CLIENT
        verifier, state, nonce = b64url(secrets.token_bytes(48)), b64url(secrets.token_bytes(24)), b64url(secrets.token_bytes(24))
        redirect = f"http://127.0.0.1:{int(port)}{CALLBACK}"
        params = {"response_type": "code", "client_id": client, "redirect_uri": redirect, "scope": SCOPE,
                  "resource": RESOURCE, "state": state, "nonce": nonce, "code_challenge": challenge(verifier),
                  "code_challenge_method": "S256", "ext_agent_host_id": host_id}
        if client == NEW_CLIENT:
            params["agent_name_hint"] = APP_NAME
        elif saved.get("id_token"):
            params["id_token_hint"] = saved["id_token"]
        now = self.clock()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if now - v["at"] < PENDING_SECONDS}
            while len(self.pending) >= MAX_PENDING:
                self.pending.pop(min(self.pending, key=lambda k: self.pending[k]["at"]))
            self.pending[state] = {"verifier": verifier, "nonce": nonce, "redirect": redirect, "client": client, "at": now}
        return {"url": AUTHORIZE + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}

    def finish(self, query: dict) -> dict:
        """The browser came back from OpenAI. Only a state this dashboard issued in the last ten minutes is accepted."""
        one = lambda k: (query.get(k) or [""])[0]
        with self.lock:
            attempt = self.pending.pop(one("state"), None) if one("state") else None
        if not attempt or self.clock() - attempt["at"] >= PENDING_SECONDS:
            raise writer.WriterError("That sign-in link has expired or wasn't started here. Start again from the AI model page.", "bad_request")
        if one("error"):
            raise writer.WriterError("Sign-in was cancelled." if one("error") == "access_denied"
                                     else f"ChatGPT didn't sign you in ({one('error')[:60]}).", "signed_out")
        issued = one("client_id")
        if attempt["client"] == NEW_CLIENT:
            if not issued.startswith("oaiapp_"):
                raise writer.WriterError("ChatGPT didn't finish registering Polymath. Try again.", "failed")
            client = issued
        else:
            if issued and issued != attempt["client"]:
                raise writer.WriterError("ChatGPT answered for a different app. Try again.", "failed")
            client = attempt["client"]
        if PLAN_SCOPE not in one("scope").split() and one("scope"):
            raise writer.WriterError("ChatGPT signed you in but didn't allow Polymath to use your plan. Try again and allow it.", "signed_out")
        tokens = self._token({"grant_type": "authorization_code", "client_id": client, "code": one("code"),
                              "code_verifier": attempt["verifier"], "redirect_uri": attempt["redirect"], "resource": RESOURCE})
        if PLAN_SCOPE not in str(tokens.get("scope") or "").split():
            raise writer.WriterError("ChatGPT signed you in but didn't allow Polymath to use your plan. Try again and allow it.", "signed_out")
        who = claims(tokens.get("id_token") or "")
        if who.get("nonce") != attempt["nonce"]:
            raise writer.WriterError("The sign-in couldn't be confirmed. Try again.", "failed")
        self._keep(tokens, client_id=client, email=str(who.get("email") or "")[:200], name=str(who.get("name") or "")[:200])
        return self.view()

    def _token(self, fields: dict) -> dict:
        status, raw = self.transport("POST", TOKEN, urllib.parse.urlencode(fields).encode("ascii"),
                                     {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, 30)
        if status != 200:
            code, message = error_code(raw)
            if code in DISCONNECTED:
                raise writer.WriterError("ChatGPT signed Polymath out. Sign in again on the AI model page.", "signed_out")
            raise writer.WriterError(f"ChatGPT's sign-in server refused ({status}). {message}".strip(), "failed")
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = None
        if not isinstance(data, dict) or not data.get("access_token"):
            raise writer.WriterError("ChatGPT's sign-in server gave an answer Polymath couldn't read.", "failed")
        return data

    def _keep(self, tokens: dict, **who) -> None:
        now = self.clock()

        def change(c):
            s = c.setdefault("chatgpt", {})
            s.update({k: v for k, v in who.items() if v})
            s["access_token"] = tokens["access_token"]
            if tokens.get("refresh_token"):
                s["refresh_token"] = tokens["refresh_token"]
            if tokens.get("id_token"):
                s["id_token"] = tokens["id_token"]
            s["expires_at"] = now + max(60, int(tokens.get("expires_in") or 3600))
            s["earliest_refresh_at"] = float(tokens.get("earliest_refresh_at") or 0) or None
        self.write(change)

    def _drop_tokens(self) -> None:
        def change(c):
            s = c.get("chatgpt") or {}
            for k in ("access_token", "refresh_token", "expires_at", "earliest_refresh_at"):
                s.pop(k, None)
        self.write(change)

    # -- staying signed in --
    def token(self, force: bool = False) -> str:
        with self.refreshing:
            s = self._saved()
            if not s.get("refresh_token"):
                raise writer.WriterError("Sign in with ChatGPT on the AI model page.", "signed_out")
            now = self.clock()
            fresh = s.get("access_token") and now < float(s.get("expires_at") or 0) - REFRESH_EARLY
            too_soon = now < float(s.get("earliest_refresh_at") or 0)
            if (fresh and not force) or (too_soon and s.get("access_token") and now < float(s.get("expires_at") or 0)):
                return s["access_token"]
            try:
                tokens = self._token({"grant_type": "refresh_token", "client_id": s.get("client_id") or "",
                                      "refresh_token": s["refresh_token"], "resource": RESOURCE})
            except writer.WriterError as exc:
                if exc.code == "signed_out":
                    self._drop_tokens()
                raise
            self._keep(tokens)
            return tokens["access_token"]

    def sign_out(self) -> dict:
        """Revoke the refresh token at OpenAI (best effort), then forget it. The install's client id is kept."""
        s = self._saved()
        if s.get("refresh_token"):
            try:
                status, raw = self.transport("GET", DISCOVERY, None, {"Accept": "application/json"}, 10)
                end = json.loads(raw.decode("utf-8")).get("revocation_endpoint") if status == 200 else ""
                if isinstance(end, str) and end.startswith("https://auth.openai.com/"):
                    self.transport("POST", end, urllib.parse.urlencode({"token": s["refresh_token"], "token_type_hint": "refresh_token",
                                                                        "client_id": s.get("client_id") or ""}).encode("ascii"),
                                   {"Content-Type": "application/x-www-form-urlencoded"}, 10)
            except (writer.WriterError, ValueError, AttributeError):
                pass    # signing out here still works; OpenAI expires the token on its own
        self.write(lambda c: c.get("chatgpt", {}).pop("refresh_token", None))
        self._drop_tokens()
        self.write(lambda c: [c.get("chatgpt", {}).pop(k, None) for k in ("id_token", "email", "name")])
        return self.view()


def parse_stream(raw: bytes) -> tuple:
    """(text, usage) from a Responses API event stream. Only response.completed counts as an answer."""
    text, done, usage = [], None, {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if not body or body == "[DONE]":
            continue
        try:
            event = json.loads(body)
        except ValueError:
            continue
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "response.output_text.delta":
            text.append(str(event.get("delta") or ""))
        elif kind == "response.completed":
            done = event.get("response") or {}
        elif kind == "response.incomplete":
            raise writer.WriterError("The model ran out of room before finishing.", "invalid")
        elif kind in ("response.failed", "error"):
            err = (event.get("response") or {}).get("error") if kind == "response.failed" else event.get("error", event)
            err = err if isinstance(err, dict) else {}
            raise StreamError(str(err.get("code") or ""), str(err.get("message") or "")[:200])
    if done is None:
        raise writer.WriterError("ChatGPT stopped before finishing its answer. Try again.", "failed")
    if not text:   # no deltas: take the text from the finished response
        for item in done.get("output") or []:
            for part in (item.get("content") or []) if isinstance(item, dict) else []:
                if isinstance(part, dict) and part.get("type") == "output_text":
                    text.append(str(part.get("text") or ""))
    u = done.get("usage") if isinstance(done.get("usage"), dict) else {}
    return "".join(text), {"input_tokens": int(u.get("input_tokens") or 0), "output_tokens": int(u.get("output_tokens") or 0)}


class StreamError(writer.WriterError):
    def __init__(self, code: str, message: str):
        super().__init__(message or code or "ChatGPT couldn't answer.", "failed")
        self.api_code = code
