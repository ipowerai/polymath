"""Sign in with ChatGPT: the sign-in, staying signed in, and a ChatGPT-plan model writing questions. Nothing here
reaches OpenAI: the sign-in server is a stand-in function and the API is a fake server on this machine."""
import base64
import json
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import polymath_chatgpt as chatgpt      # noqa: E402
import polymath_models as models        # noqa: E402
import polymath_writer as writer        # noqa: E402
import test_models                      # noqa: E402
from test_models import Base, SCHEMAS   # noqa: E402

setUpModule, tearDownModule = test_models.setUpModule, test_models.tearDownModule


def id_token(**claims) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJub25lIn0.{part}.sig"


class FakeAuth:
    """OpenAI's sign-in server: answers the token, discovery and revocation calls, and records each one."""

    def __init__(self):
        self.calls, self.issued, self.nonce, self.n = [], "oaiapp_test123", None, 0
        self.refuse = None      # (status, body) for the next token call

    def __call__(self, method, url, body=None, headers=None, timeout=30):
        form = dict(urllib.parse.parse_qsl(body.decode())) if body else {}
        self.calls.append({"method": method, "url": url, "form": form})
        if url == chatgpt.DISCOVERY:
            return 200, json.dumps({"revocation_endpoint": "https://auth.openai.com/api/accounts/oauth/revoke"}).encode()
        if url.endswith("/revoke"):
            return 200, b"{}"
        if url == chatgpt.TOKEN:
            if self.refuse:
                status, data = self.refuse
                self.refuse = None
                return status, json.dumps(data).encode()
            self.n += 1
            return 200, json.dumps({
                "access_token": f"access-{self.n}", "refresh_token": f"refresh-{self.n}", "expires_in": 3600,
                "scope": chatgpt.SCOPE, "id_token": id_token(nonce=self.nonce, email="ada@example.com", name="Ada"),
            }).encode()
        return 404, b"{}"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Memory:
    """models.json, in memory."""

    def __init__(self):
        self.data = {}

    def read(self):
        return json.loads(json.dumps(self.data))

    def write(self, change):
        change(self.data)


def make_account():
    auth, clock, mem = FakeAuth(), Clock(), Memory()
    return chatgpt.Account(mem.read, mem.write, transport=auth, clock=clock), auth, clock, mem


def signed_in(account, auth, port=8765):
    url = account.start(port)["url"]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    auth.nonce = q["nonce"]
    account.finish({"state": [q["state"]], "code": ["c0de"], "client_id": [auth.issued], "scope": [chatgpt.SCOPE]})
    return q


class SigningIn(unittest.TestCase):
    def test_the_first_sign_in_registers_this_install(self):
        account, auth, _, mem = make_account()
        url = account.start(8765)["url"]
        self.assertTrue(url.startswith(chatgpt.AUTHORIZE + "?"))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(q["client_id"], "dynamic_agent_client")
        self.assertEqual(q["agent_name_hint"], "Polymath")
        self.assertEqual(q["redirect_uri"], "http://127.0.0.1:8765/auth/callback")
        self.assertEqual((q["response_type"], q["code_challenge_method"]), ("code", "S256"))
        self.assertEqual(q["resource"], "https://api.openai.com/v1")
        self.assertIn("chatgpt.tokens.use.direct", q["scope"].split())
        self.assertIn("offline_access", q["scope"].split())
        self.assertTrue(q["ext_agent_host_id"].startswith("urn:uuid:"))
        self.assertEqual(mem.data["chatgpt"]["host_id"], q["ext_agent_host_id"])
        self.assertNotIn("id_token_hint", q)
        again = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))
        self.assertEqual(again["ext_agent_host_id"], q["ext_agent_host_id"])     # the same install every time
        self.assertNotEqual(again["state"], q["state"])

    def test_finishing_keeps_the_tokens_and_shows_only_who_signed_in(self):
        account, auth, _, mem = make_account()
        q = signed_in(account, auth)
        exchange = auth.calls[-1]["form"]
        self.assertEqual(exchange["grant_type"], "authorization_code")
        self.assertEqual(exchange["client_id"], "oaiapp_test123")
        self.assertEqual(exchange["redirect_uri"], q["redirect_uri"])
        self.assertEqual(chatgpt.challenge(exchange["code_verifier"]), q["code_challenge"])
        saved = mem.data["chatgpt"]
        self.assertEqual((saved["client_id"], saved["access_token"], saved["refresh_token"]),
                         ("oaiapp_test123", "access-1", "refresh-1"))
        view = account.view()
        self.assertEqual((view["signed_in"], view["email"], view["name"]), (True, "ada@example.com", "Ada"))
        self.assertNotIn("access-1", json.dumps(view))
        self.assertNotIn("refresh-1", json.dumps(view))

    def test_a_later_sign_in_uses_the_issued_client(self):
        account, auth, _, _ = make_account()
        signed_in(account, auth)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))
        self.assertEqual(q["client_id"], "oaiapp_test123")
        self.assertNotIn("agent_name_hint", q)
        self.assertIn("id_token_hint", q)

    def test_a_state_this_dashboard_never_issued_is_refused(self):
        account, auth, _, mem = make_account()
        account.start(8765)
        for query in ({}, {"state": ["made-up"], "code": ["x"], "client_id": ["oaiapp_x"]}):
            with self.assertRaises(writer.WriterError) as ctx:
                account.finish(query)
            self.assertEqual(ctx.exception.code, "bad_request")
        self.assertFalse(any(c["url"] == chatgpt.TOKEN for c in auth.calls))
        self.assertNotIn("refresh_token", mem.data.get("chatgpt", {}))

    def test_a_state_is_good_once_and_for_ten_minutes(self):
        account, auth, clock, _ = make_account()
        url = account.start(8765)["url"]
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
        clock.now += chatgpt.PENDING_SECONDS
        with self.assertRaises(writer.WriterError) as ctx:
            account.finish({"state": [state], "code": ["x"], "client_id": [auth.issued]})
        self.assertEqual(ctx.exception.code, "bad_request")
        q = signed_in(account, auth)
        with self.assertRaises(writer.WriterError):    # replayed
            account.finish({"state": [q["state"]], "code": ["c0de"], "client_id": [auth.issued]})

    def test_cancelling_at_chatgpt(self):
        account, auth, _, _ = make_account()
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))["state"]
        with self.assertRaises(writer.WriterError) as ctx:
            account.finish({"state": [state], "error": ["access_denied"]})
        self.assertIn("cancelled", str(ctx.exception))
        self.assertFalse(account.view()["signed_in"])

    def test_a_registration_without_an_issued_client_is_refused(self):
        account, auth, _, _ = make_account()
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))["state"]
        with self.assertRaises(writer.WriterError):
            account.finish({"state": [state], "code": ["x"], "client_id": ["someone-else"]})

    def test_a_sign_in_that_did_not_allow_the_plan_is_refused(self):
        account, auth, _, _ = make_account()
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))["state"]
        with self.assertRaises(writer.WriterError) as ctx:
            account.finish({"state": [state], "code": ["x"], "client_id": [auth.issued], "scope": ["openid email"]})
        self.assertEqual(ctx.exception.code, "signed_out")
        self.assertFalse(account.view()["signed_in"])

    def test_a_wrong_nonce_is_refused(self):
        account, auth, _, _ = make_account()
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(account.start(8765)["url"]).query))["state"]
        auth.nonce = "not-the-one-we-sent"
        with self.assertRaises(writer.WriterError):
            account.finish({"state": [state], "code": ["x"], "client_id": [auth.issued], "scope": [chatgpt.SCOPE]})
        self.assertFalse(account.view()["signed_in"])


class StayingSignedIn(unittest.TestCase):
    def test_a_fresh_token_is_used_without_asking(self):
        account, auth, _, _ = make_account()
        signed_in(account, auth)
        before = len(auth.calls)
        self.assertEqual(account.token(), "access-1")
        self.assertEqual(len(auth.calls), before)

    def test_an_expiring_token_is_refreshed_and_the_refresh_token_rotates(self):
        account, auth, clock, mem = make_account()
        signed_in(account, auth)
        clock.now += 3600 - chatgpt.REFRESH_EARLY + 1
        self.assertEqual(account.token(), "access-2")
        form = auth.calls[-1]["form"]
        self.assertEqual((form["grant_type"], form["refresh_token"], form["client_id"]),
                         ("refresh_token", "refresh-1", "oaiapp_test123"))
        self.assertEqual(mem.data["chatgpt"]["refresh_token"], "refresh-2")

    def test_not_refreshed_before_openai_allows_it(self):
        account, auth, clock, mem = make_account()
        signed_in(account, auth)
        mem.data["chatgpt"]["earliest_refresh_at"] = clock.now + 600
        before = len(auth.calls)
        self.assertEqual(account.token(force=True), "access-1")
        self.assertEqual(len(auth.calls), before)

    def test_a_revoked_sign_in_forgets_the_tokens(self):
        account, auth, clock, mem = make_account()
        signed_in(account, auth)
        clock.now += 4000
        auth.refuse = (400, {"error": "refresh_token_reused", "error_description": "used twice"})
        with self.assertRaises(writer.WriterError) as ctx:
            account.token()
        self.assertEqual(ctx.exception.code, "signed_out")
        self.assertFalse(account.view()["signed_in"])
        self.assertNotIn("access_token", mem.data["chatgpt"])

    def test_a_passing_problem_keeps_the_sign_in(self):
        account, auth, clock, _ = make_account()
        signed_in(account, auth)
        clock.now += 4000
        auth.refuse = (503, {"error": {"message": "busy"}})
        with self.assertRaises(writer.WriterError) as ctx:
            account.token()
        self.assertEqual(ctx.exception.code, "failed")
        self.assertTrue(account.view()["signed_in"])

    def test_signing_out_revokes_and_forgets_but_keeps_the_install(self):
        account, auth, _, mem = make_account()
        signed_in(account, auth)
        out = account.sign_out()
        self.assertFalse(out["signed_in"])
        self.assertEqual(out["email"], "")
        revoke = auth.calls[-1]
        self.assertTrue(revoke["url"].endswith("/revoke"))
        self.assertEqual(revoke["form"]["token"], "refresh-1")
        saved = mem.data["chatgpt"]
        for k in ("access_token", "refresh_token", "id_token", "email"):
            self.assertNotIn(k, saved)
        self.assertEqual(saved["client_id"], "oaiapp_test123")
        self.assertIn("host_id", saved)


def sse(*events) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class Stream(unittest.TestCase):
    def test_deltas_and_usage(self):
        text, usage = chatgpt.parse_stream(sse(
            {"type": "response.output_text.delta", "delta": '{"ok":'},
            {"type": "response.output_text.delta", "delta": " true}"},
            {"type": "response.completed", "response": {"usage": {"input_tokens": 9, "output_tokens": 4}}}))
        self.assertEqual(text, '{"ok": true}')
        self.assertEqual(usage, {"input_tokens": 9, "output_tokens": 4})

    def test_the_text_of_a_finished_response_without_deltas(self):
        text, _ = chatgpt.parse_stream(sse({"type": "response.completed", "response": {
            "output": [{"content": [{"type": "output_text", "text": "hello"}]}]}}))
        self.assertEqual(text, "hello")

    def test_only_a_completed_response_counts(self):
        with self.assertRaises(writer.WriterError):
            chatgpt.parse_stream(sse({"type": "response.output_text.delta", "delta": "half"}))
        with self.assertRaises(writer.WriterError) as ctx:
            chatgpt.parse_stream(sse({"type": "response.incomplete", "response": {}}))
        self.assertEqual(ctx.exception.code, "invalid")
        with self.assertRaises(chatgpt.StreamError) as ctx:
            chatgpt.parse_stream(sse({"type": "response.failed", "response": {
                "error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}}))
        self.assertEqual(ctx.exception.api_code, "subscription_sharing_usage_limit_exceeded")


class FakeOpenAI:
    """api.openai.com for a signed-in ChatGPT plan: /v1/models and a streamed /v1/responses."""

    def __init__(self, token="access-1"):
        self.token, self.seen, self.pen = token, [], writer.FakeWriter()
        self.refuse_schema, self.fail = False, None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, raw, ctype="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def allowed(self):
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    self.reply(401, json.dumps({"error": {"code": "invalid_token", "message": "expired"}}).encode())
                    return False
                if outer.fail:
                    status, code = outer.fail
                    self.reply(status, json.dumps({"error": {"code": code, "message": code}}).encode())
                    return False
                return True

            def do_GET(self):
                outer.seen.append({"path": self.path, "auth": self.headers.get("Authorization")})
                if not self.allowed():
                    return
                if self.path == "/v1/models":
                    rows = [{"slug": "gpt-6", "visibility": "list"}, {"slug": "gpt-6-mini", "visibility": "list"},
                            {"slug": "internal-thing", "visibility": "hide"}]
                    return self.reply(200, json.dumps({"models": rows}).encode())
                self.reply(404, b"{}")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                if not self.allowed():
                    return
                if self.path != "/v1/responses":
                    return self.reply(404, b"{}")
                fmt = (body.get("text") or {}).get("format") or {}
                if outer.refuse_schema and fmt.get("type") == "json_schema":
                    return self.reply(400, json.dumps({"error": {"code": "subscription_sharing_unsupported_capability",
                                                                 "message": "text.format not supported"}}).encode())
                user = body["input"][0]["content"]
                schema = fmt.get("schema")
                if schema == models.TEST_SCHEMA or "Set ok to true" in user:
                    answer = json.dumps({"ok": True})
                else:
                    known = next((s for s in SCHEMAS if s == schema), schema)
                    answer = json.dumps(outer.pen.run(body["instructions"], user, known))
                self.reply(200, sse({"type": "response.output_text.delta", "delta": answer},
                                    {"type": "response.completed", "response": {"usage": {"input_tokens": 5, "output_tokens": 3}}}),
                           "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class OnThePlan(unittest.TestCase):
    def setUp(self):
        self.api = FakeOpenAI()
        self.addCleanup(self.api.close)
        self.account, self.auth, self.clock, self.mem = make_account()
        signed_in(self.account, self.auth)

    def pen(self, model="gpt-6"):
        return models.ChatGPTModel(model, self.account, self.api.url)

    def test_it_lists_the_models_on_the_plan(self):
        self.assertEqual(self.pen().list_models(), ["gpt-6", "gpt-6-mini"])
        self.assertEqual(self.api.seen[-1]["auth"], "Bearer access-1")

    def test_a_question_goes_to_the_responses_api_without_being_stored(self):
        out = self.pen().run("You reply only with the requested JSON.", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(out, {"ok": True})
        body = self.api.seen[-1]["body"]
        self.assertEqual((body["store"], body["stream"], body["model"]), (False, True, "gpt-6"))
        self.assertEqual(body["text"]["format"]["type"], "json_schema")
        for banned in ("temperature", "max_output_tokens", "max_tokens"):
            self.assertNotIn(banned, body)

    def test_without_structured_output_the_schema_goes_in_the_instructions(self):
        self.api.refuse_schema = True
        pen = self.pen()
        out = pen.run("You reply only with the requested JSON.", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(pen.format, "plain")
        body = self.api.seen[-1]["body"]
        self.assertNotIn("text", body)
        self.assertIn("JSON schema", body["instructions"])

    def test_an_expired_token_is_refreshed_once_and_the_call_retried(self):
        self.api.token = "access-2"      # OpenAI no longer takes access-1
        out = self.pen().run("s", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(self.auth.calls[-1]["form"]["grant_type"], "refresh_token")
        self.assertEqual(self.api.seen[-1]["auth"], "Bearer access-2")

    def test_the_plans_allowance_running_out_says_where_to_look(self):
        self.api.fail = (429, "subscription_sharing_usage_limit_exceeded")
        with self.assertRaises(writer.WriterError) as ctx:
            self.pen().run("s", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(ctx.exception.code, "usage_limit")
        self.assertIn(chatgpt.USAGE_PAGE, str(ctx.exception))
        self.assertTrue(self.account.view()["signed_in"])

    def test_a_plan_that_cannot_be_used_by_apps(self):
        self.api.fail = (403, "subscription_sharing_user_not_eligible")
        pen = self.pen()
        with self.assertRaises(writer.WriterError) as ctx:
            pen.run("s", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(ctx.exception.code, "plan_not_eligible")
        self.assertEqual(pen.auth_status()["code"], "plan_not_eligible")

    def test_a_signed_out_account_is_not_called(self):
        self.account.sign_out()
        before = len(self.api.seen)
        with self.assertRaises(writer.WriterError) as ctx:
            self.pen().run("s", "Set ok to true.", models.TEST_SCHEMA)
        self.assertEqual(ctx.exception.code, "signed_out")
        self.assertEqual(len(self.api.seen), before)
        self.assertEqual(self.pen().auth_status()["code"], "signed_out")


class Choosing(Base):
    def setUp(self):
        super().setUp()
        self.api = FakeOpenAI()
        self.addCleanup(self.api.close)
        self.auth = FakeAuth()
        self.st = self.study(models.NoModel())
        self.m = models.Models(self.store, self.st, defaults={"chatgpt": self.api.url})
        self.m.account.transport = self.auth
        self.addCleanup(models._ACCOUNTS.pop, str(self.store.root), None)

    def sign_in(self):
        url = self.m.chatgpt_start(8765)["url"]
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.auth.nonce = q["nonce"]
        self.m.chatgpt_finish({"state": [q["state"]], "code": ["c"], "client_id": [self.auth.issued], "scope": [chatgpt.SCOPE]})

    def test_the_page_shows_the_sign_in_but_never_a_token(self):
        row = next(p for p in self.m.view()["providers"] if p["id"] == "chatgpt")
        self.assertEqual((row["kind"], row["signed_in"]), ("oauth", False))
        self.sign_in()
        page = json.dumps(self.m.view())
        self.assertIn("ada@example.com", page)
        self.assertNotIn("access-1", page)
        self.assertNotIn("refresh-1", page)
        saved = json.loads((self.root / models.CONFIG).read_text("utf-8"))
        self.assertEqual(saved["chatgpt"]["refresh_token"], "refresh-1")

    def test_choosing_a_plan_model_and_coming_back_to_it(self):
        with self.assertRaises(writer.WriterError) as ctx:
            self.m.use({"provider": "chatgpt", "model": "gpt-6"})
        self.assertEqual(ctx.exception.code, "signed_out")
        self.sign_in()
        self.assertEqual(self.m.list({"provider": "chatgpt"})["models"], ["gpt-6", "gpt-6-mini"])
        out = self.m.use({"provider": "chatgpt", "model": "gpt-6"})
        self.assertTrue(out["status"]["ok"])
        self.assertEqual(out["status"]["provider"], "chatgpt")
        self.assertIsInstance(self.st.pen, models.ChatGPTModel)
        again = models.startup_writer(self.store)
        self.assertIsInstance(again, models.ChatGPTModel)
        self.assertEqual(again.model, "gpt-6")

    def test_signing_out_is_refused_while_the_plan_is_writing(self):
        self.sign_in()
        self.m.use({"provider": "chatgpt", "model": "gpt-6"})
        with self.assertRaises(writer.WriterError) as ctx:
            self.m.chatgpt_sign_out()
        self.assertEqual(ctx.exception.code, "in_use")
        self.st.set_pen(models.NoModel())
        self.assertFalse(next(p for p in self.m.chatgpt_sign_out()["providers"] if p["id"] == "chatgpt")["signed_in"])

    def test_a_fixed_model_dashboard_cannot_start_a_sign_in(self):
        m = models.Models(self.store, self.st, locked=True)
        with self.assertRaises(writer.WriterError) as ctx:
            m.chatgpt_start(8765)
        self.assertEqual(ctx.exception.code, "locked")


class Routes(test_models.Routes):
    """The two web routes: starting a sign-in from the page, and ChatGPT sending the browser back."""

    def setUp(self):
        super().setUp()
        self.fakeapi = test_models.FakeModelServer()
        self.server = self.configured(self.fakeapi)
        self.auth = FakeAuth()
        self.server.app.models.account.transport = self.auth
        self.addCleanup(models._ACCOUNTS.pop, str(self.store.root), None)

    def test_starting_a_sign_in_returns_chatgpts_address_with_this_port(self):
        status, out = self.post_json(self.server, "/api/models/chatgpt/start", {})
        self.assertEqual(status, 200)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(out["url"]).query))
        self.assertEqual(q["redirect_uri"], f"http://127.0.0.1:{self.server.server_address[1]}/auth/callback")
        self.assertEqual(self.post_json(self.server, "/api/models/chatgpt/start", {}, page=False)[0], 403)

    def test_the_callback_needs_no_session_and_returns_to_the_ai_model_page(self):
        _, out = self.post_json(self.server, "/api/models/chatgpt/start", {})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(out["url"]).query))
        self.auth.nonce = q["nonce"]
        path = "/auth/callback?" + urllib.parse.urlencode({"state": q["state"], "code": "c", "client_id": self.auth.issued,
                                                           "scope": chatgpt.SCOPE})
        status, headers, _ = self.call(self.server, "GET", path, auth=False)
        self.assertEqual(status, 303)
        self.assertEqual(dict(headers)["Location"], "/#/models/chatgpt")
        row = next(p for p in self.get_json(self.server, "/api/models")[1]["providers"] if p["id"] == "chatgpt")
        self.assertEqual((row["signed_in"], row["problem"]), (True, ""))

    def test_a_forged_callback_signs_no_one_in_and_says_why(self):
        status, headers, _ = self.call(self.server, "GET", "/auth/callback?state=forged&code=c", auth=False)
        self.assertEqual(status, 303)
        row = next(p for p in self.get_json(self.server, "/api/models")[1]["providers"] if p["id"] == "chatgpt")
        self.assertFalse(row["signed_in"])
        self.assertIn("expired", row["problem"])
        self.assertFalse(any(c["url"] == chatgpt.TOKEN for c in self.auth.calls))

    def test_signing_out_from_the_page(self):
        self.test_the_callback_needs_no_session_and_returns_to_the_ai_model_page()
        status, out = self.post_json(self.server, "/api/models/chatgpt/signout", {})
        self.assertEqual(status, 200)
        self.assertFalse(next(p for p in out["providers"] if p["id"] == "chatgpt")["signed_in"])


for _name in [n for n in vars(test_models.Routes) if n.startswith("test_")]:
    setattr(Routes, _name, None)    # run the inherited route tests once, in test_models


if __name__ == "__main__":
    unittest.main()
