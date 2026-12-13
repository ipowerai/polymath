"""Tests for voice mock interviews, run against the built-in writer and a stand-in for OpenAI. None calls a model."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import polymath as engine  # noqa: E402
import polymath_goals as goals_mod  # noqa: E402
import polymath_mock as mk  # noqa: E402
import polymath_models as models_mod  # noqa: E402
import polymath_study as study_mod  # noqa: E402
import polymath_web as web  # noqa: E402
import polymath_writer as writer  # noqa: E402

NOW = "2026-12-12T18:00:00Z"
KEY = "sk-test-KEYSECRET-0123456789"
RESUME = "RESUME-SECRET Ada Lovelace, ada@example.com. Led the analytical engine programme for ten years."
OWN_RESUME = "OWN-RESUME-SECRET Ada Lovelace. Ran integration architecture for a payments platform for six years."
DESCRIPTION = "JD-PRIVATE We need a principal architect to own integration design."
SDP = "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\n"


def until(check, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("timed out waiting")


def job(**extra):
    return {"company": "Acme", "role": "Principal Architect", "level": "Principal", "location": "Remote", "round": "Technical screen",
            "job_url": "", "company_url": "", "interview_date": "", "notes": "", "description": DESCRIPTION, "resume": RESUME,
            "interviewers": [{"name": "Grace Hopper", "title": "VP Engineering", "url": "", "round": "Technical", "notes": ""}], **extra}


class OpenAI:
    """Stands in for api.openai.com: lists models and answers a call with an SDP."""

    def __init__(self, models=("gpt-realtime-2.1", "gpt-realtime-2.1-mini", "gpt-4o", "gpt-transcribe"), call_status=201):
        self.models, self.call_status, self.calls = list(models), call_status, []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "body": body, "headers": dict(headers or {})})
        if headers.get("Authorization") != f"Bearer {KEY}":
            return 401, b'{"error": {"message": "Incorrect API key provided"}}'
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": m} for m in self.models]}).encode()
        if url.endswith("/realtime/calls"):
            if self.call_status != 201:
                return self.call_status, b'{"error": {"message": "nope"}}'
            return 201, b"v=0\r\no=- 9 9 IN IP4 0.0.0.0\r\ns=answer\r\n"
        return 404, b"{}"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def minutes(self, n):
        self.t += n * 60


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.env = mock.patch.dict(os.environ, {"POLYMATH_NOW": NOW, "TZ": "UTC"})
        self.env.start()
        self.store = engine.Store(self.root)
        with redirect_stdout(io.StringIO()):
            engine.cmd_init(Namespace(name="Ada Lovelace", persona=None, json=True), self.store)
        self.pen = writer.FakeWriter()
        self.study = study_mod.Study(self.store, self.pen)
        self.goals = goals_mod.Goals(self.store, self.study)
        self.openai, self.clock = OpenAI(), Clock()
        self.mocks = self.goals.interviews.mocks
        self.mocks.transport, self.mocks.clock = self.openai, self.clock
        self.gid = self.goals.interviews.create(job())["id"]
        until(lambda: (lambda v: None if v.get("busy") else v)(self.goals.view(self.gid)))

    def tearDown(self):
        self.goals.stop()
        self.study.stop()
        self.env.stop()
        self.tmp.cleanup()

    def view(self):
        return self.goals.view(self.gid)

    def m(self, mid):
        return next(x for x in self.view()["mocks"] if x["id"] == mid)

    def raw(self, mid):
        goal = self.goals.goals[self.gid]
        return next(x for x in goal["mocks"] if x["id"] == mid)

    def planned(self, **body):
        mid = self.mocks.create(self.gid, {"minutes": 30, **body})["mocks"][0]["id"]
        until(lambda: self.m(mid)["status"] in ("ready", "failed"))
        self.assertEqual(self.m(mid)["status"], "ready", self.m(mid).get("error"))
        return mid

    def keyed(self, **extra):
        return self.mocks.save_settings({"key": KEY, **extra})

    def live(self, **body):
        mid = self.planned(**body)
        self.keyed()
        out = self.mocks.connect(self.gid, mid, {"sdp": SDP})
        return mid, out


# --- the router: which question comes next ---------------------------------------------------------------
def tiny_plan(minutes=30):
    plan, problems = mk.clean_plan(writer._fake_mock_plan({"minutes": minutes}), minutes)
    assert not problems, problems
    return plan


def call(qid, branch, summary="They said something.", quality=3, own=""):
    return mk.clean_call({"question_id": qid, "branch_id": branch, "summary": summary, "quality": quality, "own_follow_up": own})


class Router(unittest.TestCase):
    def test_a_planned_follow_up_comes_before_the_next_question(self):
        plan, state = tiny_plan(), mk.fresh_state()
        out, began = mk.step(plan, state, call("s1q1", "b2"), 2, 30, False)
        self.assertEqual((out["next"], out["question_id"], began), ("follow_up", "s1q1", False))
        self.assertEqual(out["say"], "What exactly did you do yourself?")
        self.assertEqual([b["id"] for b in out["branches"]], ["b1", "b2", "b3"])

    def test_a_complete_answer_moves_on(self):
        plan, state = tiny_plan(), mk.fresh_state()
        out, _ = mk.step(plan, state, call("s1q1", "b3"), 2, 30, False)
        self.assertEqual((out["next"], out["question_id"]), ("question", "s1q2"))
        self.assertEqual(out["say"], plan["sections"][0]["questions"][1]["ask"])

    def test_follow_ups_are_limited_and_never_repeated(self):
        plan, state = tiny_plan(), mk.fresh_state()
        self.assertEqual(mk.step(plan, state, call("s1q1", "b2"), 1, 30, False)[0]["next"], "follow_up")
        self.assertEqual(mk.step(plan, state, call("s1q1", "b2"), 2, 30, False)[0]["question_id"], "s1q2")   # b2 was used
        state = mk.fresh_state()
        mk.step(plan, state, call("s1q1", "b1"), 1, 30, False)
        mk.step(plan, state, call("s1q1", "b2"), 2, 30, False)
        self.assertEqual(mk.step(plan, state, call("s1q1", "none", own="And then?"), 3, 30, False)[0]["question_id"], "s1q2")

    def test_its_own_follow_up_only_when_no_branch_fits(self):
        plan, state = tiny_plan(), mk.fresh_state()
        out, _ = mk.step(plan, state, call("s1q1", "none", own="How did you measure that?"), 1, 30, False)
        self.assertEqual((out["next"], out["say"]), ("follow_up", "How did you measure that?"))
        out, _ = mk.step(plan, mk.fresh_state(), call("s1q1", "b3", own="Ignored?"), 1, 30, False)
        self.assertEqual(out["next"], "question")

    def test_a_section_out_of_time_moves_to_the_next_section(self):
        plan, state = tiny_plan(), mk.fresh_state()
        over = plan["sections"][0]["minutes"] + 1
        out, began = mk.step(plan, state, call("s1q1", "b2"), over, 30, False)
        self.assertEqual((out["next"], out["question_id"], began), ("question", "s2q1", True))
        self.assertEqual(state["section_started"], over)

    def test_the_end_of_a_section_begins_the_next(self):
        plan, state = tiny_plan(), mk.fresh_state()
        mk.step(plan, state, call("s1q1", "b3"), 1, 30, False)
        out, began = mk.step(plan, state, call("s1q2", "b3"), 2, 30, False)
        self.assertEqual((out["question_id"], began), ("s2q1", True))

    def test_time_and_the_spend_cap_close_the_interview(self):
        plan = tiny_plan()
        out, _ = mk.step(plan, mk.fresh_state(), call("s1q1", "b2"), 27.5, 30, False)
        self.assertEqual(out["next"], "close")
        state = mk.fresh_state()
        out, _ = mk.step(plan, state, call("s1q1", "b2"), 1, 30, True)
        self.assertEqual((out["next"], out["say"], state["closed"]), ("close", plan["closing"], True))
        self.assertEqual(mk.step(plan, state, call("s1q1", "b2"), 2, 30, False)[0]["next"], "close")   # stays closed

    def test_running_out_of_questions_closes(self):
        plan, state = tiny_plan(), mk.fresh_state()
        outs = [mk.step(plan, state, call("x", "b3"), n * 0.1, 30, False)[0]["next"] for n in range(6)]
        self.assertEqual(outs[-1], "close")
        self.assertEqual(outs.count("question"), 5)

    def test_every_answer_is_noted(self):
        plan, state = tiny_plan(), mk.fresh_state()
        mk.step(plan, state, call("s1q1", "b2", "Vague on ownership.", 2), 1.5, 30, False)
        note = state["notes"][0]
        self.assertEqual((note["question_id"], note["branch"], note["quality"], note["summary"]), ("s1q1", "Vague", 2, "Vague on ownership."))

    def test_a_bad_quality_is_clamped(self):
        self.assertEqual(call("q", "b1", quality=99)["quality"], 5)
        self.assertEqual(mk.clean_call({"quality": "x"})["quality"], 3)


class Plans(unittest.TestCase):
    def test_minutes_add_up_and_leave_time_for_questions(self):
        for minutes in mk.MINUTES:
            plan = tiny_plan(minutes)
            self.assertEqual(sum(s["minutes"] for s in plan["sections"]), minutes - mk.CLOSING_MINUTES)

    def test_ids_are_stable(self):
        plan = tiny_plan()
        self.assertEqual([q["id"] for s in plan["sections"] for q in s["questions"]], ["s1q1", "s1q2", "s2q1", "s2q2", "s3q1", "s3q2"])

    def test_too_little_is_refused(self):
        data = writer._fake_mock_plan({"minutes": 30})
        _, problems = mk.clean_plan({**data, "sections": data["sections"][:1]}, 30)
        self.assertTrue(problems)
        data["sections"][0]["questions"][0]["branches"] = data["sections"][0]["questions"][0]["branches"][:1]
        _, problems = mk.clean_plan(data, 30)
        self.assertTrue(any("branches" in p for p in problems))

    def test_a_follow_up_with_nothing_to_say_moves_on(self):
        data = writer._fake_mock_plan({"minutes": 30})
        data["sections"][0]["questions"][0]["branches"][0]["say"] = ""
        plan, _ = mk.clean_plan(data, 30)
        self.assertEqual(plan["sections"][0]["questions"][0]["branches"][0]["kind"], "move_on")


class Money(unittest.TestCase):
    def test_cost_from_usage(self):
        usage = {"audio_in": 1_000_000, "audio_out": 0, "cached": 0, "text_in": 0, "text_out": 0}
        self.assertEqual(mk.cost("gpt-realtime-2.1-mini", usage), 10.0)
        self.assertEqual(mk.cost("some-future-realtime", usage), 32.0)   # unknown: the dearest rates, never too low

    def test_usage_is_cleaned(self):
        self.assertEqual(mk.clean_usage({"audio_in": -5, "audio_out": "x", "cached": 10 ** 12}),
                         {"audio_in": 0, "audio_out": 0, "cached": 10 ** 9, "text_in": 0, "text_out": 0})


# --- a whole mock interview ------------------------------------------------------------------------------
class VoiceSettings(Base):
    def test_a_key_is_checked_and_never_returned(self):
        out = self.keyed()
        self.assertTrue(out["has_key"])
        self.assertEqual(out["model"], "gpt-realtime-2.1-mini")        # the preferred one this account has
        self.assertEqual(out["models"], ["gpt-realtime-2.1", "gpt-realtime-2.1-mini"])
        self.assertNotIn(KEY, json.dumps(out))
        self.assertNotIn(KEY, json.dumps(self.view()))
        config = self.root / models_mod.CONFIG
        self.assertEqual(config.stat().st_mode & 0o077, 0)
        self.assertEqual(models_mod.read_config(self.store)["keys"]["openai"], KEY)

    def test_a_rejected_key_is_not_kept(self):
        with self.assertRaises(writer.WriterError) as caught:
            self.mocks.save_settings({"key": "sk-wrong-0123456789"})
        self.assertEqual(caught.exception.code, "key_rejected")
        self.assertFalse(self.mocks.settings()["has_key"])

    def test_choices_are_checked(self):
        self.keyed()
        self.assertEqual(self.mocks.save_settings({"model": "gpt-realtime-2.1", "voice": "cedar", "cap_usd": 3})["model"], "gpt-realtime-2.1")
        with self.assertRaises(writer.WriterError):
            self.mocks.save_settings({"voice": "nobody"})
        with self.assertRaises(writer.WriterError):
            self.mocks.save_settings({"cap_usd": 500})

    def test_saving_a_voice_key_does_not_change_the_question_writer(self):
        self.keyed()
        self.assertIs(self.study.pen, self.pen)
        self.assertNotIn("active", models_mod.read_config(self.store))


class Planning(Base):
    def test_planning_uses_no_tools_and_the_plan_stays_hidden(self):
        mid = self.planned(interviewer="grace hopper", focus="Push me on integration.")
        plan_call = next(c for c in self.pen.calls if c["schema"] is writer.MOCK_PLAN_SCHEMA)
        self.assertFalse(plan_call["web"])
        self.assertIn("RESUME-SECRET", plan_call["prompt"])
        self.assertIn("Push me on integration.", plan_call["prompt"])
        shown = self.m(mid)
        self.assertEqual((shown["interviewer"], shown["minutes"]), ("Grace Hopper", 30))
        self.assertNotIn("plan", shown)
        self.assertNotIn("Question 1.1", json.dumps(self.view()))       # no spoilers
        self.assertEqual([s["minutes"] for s in shown["outline"]], [9, 9, 9])

    def test_its_own_resume_and_job_description(self):
        mid = self.planned(resume=OWN_RESUME, description="OWN-JD Lead the architecture.")
        prompt = [c for c in self.pen.calls if c["schema"] is writer.MOCK_PLAN_SCHEMA][-1]["prompt"]
        self.assertIn("OWN-RESUME-SECRET", prompt)
        self.assertNotIn("ada@example.com", prompt)               # the job's own resume was not used
        self.assertIn("OWN-JD", prompt)
        self.assertTrue(self.m(mid)["own_resume"])
        self.assertNotIn("OWN-RESUME-SECRET", json.dumps(self.view()))
        self.assertNotIn("OWN-RESUME-SECRET", json.dumps(web.collect_state(self.store), default=str))

    def test_bad_choices_are_refused(self):
        with self.assertRaises(study_mod.StudyError):
            self.mocks.create(self.gid, {"minutes": 20})
        with self.assertRaises(study_mod.StudyError):
            self.mocks.create(self.gid, {"minutes": 30, "interviewer": "Someone Else"})

    def test_a_failed_plan_can_be_tried_again(self):
        with mock.patch.object(mk, "clean_plan", return_value=(None, ["broken"])):
            mid = self.mocks.create(self.gid, {"minutes": 15})["mocks"][0]["id"]
            until(lambda: self.m(mid)["status"] == "failed")
        self.assertIn("didn't come back usable", self.m(mid)["error"])
        self.mocks.retry(self.gid, mid)
        until(lambda: self.m(mid)["status"] == "ready")

    def test_a_job_lost_to_a_restart_shows_as_stopped(self):
        mid = self.planned()
        self.raw(mid).update(status="evaluating", boot="earlier")
        self.assertEqual(self.m(mid)["status"], "stalled")


class Call(Base):
    def test_the_offer_goes_to_openai_with_the_key_and_the_plan_but_not_the_resume(self):
        mid, out = self.live()
        self.assertTrue(out["sdp"].startswith("v=0"))
        self.assertEqual((out["first"]["next"], out["first"]["question_id"]), ("question", "s1q1"))
        self.assertNotIn(KEY, json.dumps(out))
        sent = self.openai.calls[-1]
        self.assertTrue(sent["url"].endswith("/v1/realtime/calls"))
        self.assertEqual(sent["headers"]["Authorization"], f"Bearer {KEY}")
        body = sent["body"].decode()
        self.assertIn(SDP, body)
        session = json.loads(body.split('name="session"')[1].split("\r\n\r\n", 1)[1].rsplit("\r\n--", 1)[0])
        self.assertEqual(session["model"], "gpt-realtime-2.1-mini")
        self.assertEqual(session["tools"][0]["name"], "route_answer")
        self.assertEqual(session["audio"]["input"]["transcription"]["model"], mk.TRANSCRIBE)
        self.assertIn("Question 1.1", session["instructions"])
        for private in ("RESUME-SECRET", "JD-PRIVATE", "ada@example.com"):
            self.assertNotIn(private, body)
        self.assertEqual(self.m(mid)["status"], "live")

    def test_your_prepared_answers_never_go_to_openai(self):
        bank = self.goals.interviews.answers
        qid = next(q["id"] for q in self.view()["prep"]["questions"] if q.get("common") == "intro")
        bank.save(self.gid, qid, "ANSWER-PRIVATE I lead integration architecture and ran a team of 8 on a payments platform.")
        until(lambda: not next(q for q in self.view()["prep"]["questions"] if q["id"] == qid)["answer"]["pending"])
        self.live()
        self.assertNotIn("ANSWER-PRIVATE", json.dumps([c["body"].decode() if isinstance(c["body"], bytes) else c["body"] for c in self.openai.calls]))
        plan_call = next(c for c in self.pen.calls if c["schema"] is writer.MOCK_PLAN_SCHEMA)
        self.assertNotIn("ANSWER-PRIVATE", plan_call["prompt"])

    def test_no_key_no_call(self):
        mid = self.planned()
        with self.assertRaises(writer.WriterError) as caught:
            self.mocks.connect(self.gid, mid, {"sdp": SDP})
        self.assertEqual(caught.exception.code, "key_missing")
        self.assertEqual(self.openai.calls, [])

    def test_a_bad_offer_is_refused(self):
        mid = self.planned()
        self.keyed()
        with self.assertRaises(study_mod.StudyError):
            self.mocks.connect(self.gid, mid, {"sdp": "hello"})

    def test_openai_refusing_says_why(self):
        mid = self.planned()
        self.keyed()
        self.openai.call_status = 429
        with self.assertRaises(writer.WriterError) as caught:
            self.mocks.connect(self.gid, mid, {"sdp": SDP})
        self.assertEqual(caught.exception.code, "usage_limit")
        self.assertEqual(self.m(mid)["status"], "ready")

    def test_routing_keeps_the_transcript_and_the_cost(self):
        mid, _ = self.live()
        self.clock.minutes(2)
        out = self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b2", "summary": "Vague.", "quality": 2,
                                               "lines": [{"n": 0, "who": "interviewer", "text": "Tell me about area 1."},
                                                         {"n": 1, "who": "you", "text": "I worked on it."}],
                                               "usage": {"audio_in": 100000}})
        self.assertEqual(out["output"]["next"], "follow_up")
        self.assertAlmostEqual(out["cost_usd"], 1.0)
        raw = self.raw(mid)
        self.assertEqual([t["who"] for t in raw["transcript"]], ["interviewer", "you"])
        # a late transcription fills its own place; usage only goes up
        self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b3", "summary": "Better.", "quality": 4,
                                         "lines": [{"n": 1, "who": "you", "text": "I led the integration myself."}], "usage": {"audio_in": 50}})
        raw = self.raw(mid)
        self.assertEqual(raw["transcript"][1]["text"], "I led the integration myself.")
        self.assertEqual(raw["usage"]["audio_in"], 100000)

    def test_the_spend_cap_closes_the_interview(self):
        mid, _ = self.live()
        self.mocks.save_settings({"cap_usd": 1})
        out = self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b2", "summary": "x", "quality": 3,
                                               "usage": {"audio_out": 60000}})
        self.assertEqual(out["output"]["next"], "close")
        self.assertIn("spend cap", out["output"]["note"])
        with self.assertRaises(study_mod.StudyError):
            self.mocks.connect(self.gid, mid, {"sdp": SDP})            # no reconnecting past the cap

    def test_a_new_section_re_plans_the_rest_in_the_background(self):
        mid, _ = self.live()
        self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b3", "summary": "Good.", "quality": 4})
        self.clock.minutes(3)
        out = self.mocks.route(self.gid, mid, {"question_id": "s1q2", "branch_id": "b3", "summary": "Weak on scale.", "quality": 2})
        self.assertEqual(out["output"]["question_id"], "s2q1")
        until(lambda: self.raw(mid).get("adapted") == 1)
        raw = self.raw(mid)
        steer = next(c for c in self.pen.calls if c["schema"] is writer.MOCK_ADAPT_SCHEMA)
        self.assertFalse(steer["web"])
        self.assertIn("Weak on scale.", steer["prompt"])
        self.assertTrue(raw["plan"]["sections"][2]["questions"][0]["ask"].startswith("Adapted"))
        self.assertFalse(raw["plan"]["sections"][1]["questions"][0]["ask"].startswith("Adapted"))   # the current part is left alone
        self.assertEqual(raw["plan"]["sections"][2]["questions"][0]["id"], "s3q1")
        self.assertEqual(sum(s["minutes"] for s in raw["plan"]["sections"]), 27)

    def test_reconnecting_picks_up_where_it_left_off(self):
        mid, _ = self.live()
        self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b3", "summary": "Good.", "quality": 4,
                                         "lines": [{"n": 0, "who": "you", "text": "Hello."}]})
        self.clock.minutes(4)
        self.assertEqual(self.m(mid)["next_line"], 1)
        out = self.mocks.connect(self.gid, mid, {"sdp": SDP})
        self.assertEqual(out["first"]["question_id"], "s1q2")
        self.assertAlmostEqual(out["elapsed"], 4.0)
        self.assertIn("The line dropped", self.openai.calls[-1]["body"].decode())


class Report(Base):
    def finished(self):
        mid, _ = self.live()
        self.clock.minutes(5)
        self.mocks.route(self.gid, mid, {"question_id": "s1q1", "branch_id": "b2", "summary": "Vague.", "quality": 2,
                                         "lines": [{"n": 0, "who": "interviewer", "text": "Tell me about area 1."}]})
        self.mocks.finish(self.gid, mid, {"lines": [{"n": 1, "who": "you", "text": "I designed the integration layer."}], "usage": {"audio_in": 1000}})
        until(lambda: self.m(mid)["status"] in ("done", "failed"))
        return mid

    def test_the_report_uses_no_tools_and_reveals_the_plan_afterwards(self):
        mid = self.finished()
        shown = self.m(mid)
        self.assertEqual(shown["status"], "done", shown.get("error"))
        report_call = next(c for c in self.pen.calls if c["schema"] is writer.MOCK_REPORT_SCHEMA)
        self.assertFalse(report_call["web"])
        self.assertIn("I designed the integration layer.", report_call["prompt"])
        self.assertEqual(shown["report"]["score"], 4)
        self.assertEqual([t["who"] for t in shown["transcript"]], ["interviewer", "you"])
        self.assertEqual(shown["notes"][0]["summary"], "Vague.")
        self.assertIn("Question 1.1", json.dumps(shown["plan"]))

    def test_what_you_said_is_checked_against_your_prepared_answers(self):
        bank = self.goals.interviews.answers
        qid = next(q["id"] for q in self.view()["prep"]["questions"] if q.get("common") == "intro")
        bank.save(self.gid, qid, "I lead integration architecture. Most recently I ran a team of 8 engineers on a payments platform.")
        until(lambda: not next(q for q in self.view()["prep"]["questions"] if q["id"] == qid)["answer"]["pending"])
        mid, _ = self.live()
        self.mocks.finish(self.gid, mid, {"lines": [{"n": 0, "who": "you", "text": "I ran a team of 20 engineers."}], "usage": {}})
        until(lambda: self.m(mid)["status"] in ("done", "failed"))
        report_call = next(c for c in self.pen.calls if c["schema"] is writer.MOCK_REPORT_SCHEMA)
        self.assertIn("prepared_answers", report_call["prompt"])
        self.assertIn("team of 20", self.m(mid)["report"]["conflicts"][0])

    def test_nothing_said_means_nothing_to_judge(self):
        mid, _ = self.live()
        out = self.mocks.finish(self.gid, mid, {"lines": [{"n": 0, "who": "interviewer", "text": "Hello?"}]})
        shown = next(x for x in out["mocks"] if x["id"] == mid)
        self.assertEqual(shown["status"], "ended")
        self.assertFalse([c for c in self.pen.calls if c["schema"] is writer.MOCK_REPORT_SCHEMA])

    def test_a_finished_interview_cannot_be_finished_twice_or_reconnected(self):
        mid = self.finished()
        with self.assertRaises(study_mod.StudyError):
            self.mocks.finish(self.gid, mid, {})
        with self.assertRaises(study_mod.StudyError):
            self.mocks.connect(self.gid, mid, {"sdp": SDP})

    def test_delete(self):
        mid = self.finished()
        self.assertEqual(self.mocks.delete(self.gid, mid)["mocks"], [])


class Routes(Base):
    def test_the_web_routes_reach_the_mocks(self):
        app = SimpleNamespace(goals=self.goals)
        with self.assertRaises(web.NotFound):
            web.goals_post(app, f"/api/goals/{self.gid}/mock/xyz/connect", {})
        out = web.goals_post(app, f"/api/goals/{self.gid}/mock", {"minutes": 15})
        mid = out["mocks"][0]["id"]
        until(lambda: self.m(mid)["status"] == "ready")
        self.assertTrue(web.mock_post(app, "/api/voice", {"key": KEY})["has_key"])
        out = web.goals_post(app, f"/api/goals/{self.gid}/mock/{mid}/connect", {"sdp": SDP})
        self.assertIn("sdp", out)
        out = web.goals_post(app, f"/api/goals/{self.gid}/mock/{mid}/route", {"question_id": "s1q1", "branch_id": "b3", "summary": "ok", "quality": 3})
        self.assertEqual(out["output"]["next"], "question")
        self.assertEqual(web.goals_post(app, f"/api/goals/{self.gid}/mock/{mid}/delete", {})["mocks"], [])


if __name__ == "__main__":
    unittest.main()
