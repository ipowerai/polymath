"""Tests for prepared interview answers: the common questions, notes, recall review and the consistency check.
None calls a model: they run against the built-in writer."""
import json
import sys
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_interview import Base, job, until  # noqa: E402

import polymath_answers as ans  # noqa: E402
import polymath_interview as iv  # noqa: E402
import polymath_web as web  # noqa: E402
import polymath_writer as writer  # noqa: E402

TEAM_8 = "On the Atlas project I led a team of 8 engineers. We cut release time from two weeks to two days, and I owned the design."
TEAM_12 = "At the payments company I ran a team of 12 architects. I pushed back on the rollout date and we shipped safely a month later."


class Bank(Base):
    def setUp(self):
        super().setUp()
        self.g, self.gid, self.v = self.prepared()
        self.bank = self.g.interviews.answers

    def qid(self, key=None, n=0):
        questions = self.g.view(self.gid)["prep"]["questions"]
        if key:
            return next(q["id"] for q in questions if q.get("common") == key)
        return [q for q in questions if not q.get("common")][n]["id"]

    def answered(self, qid, text):
        self.bank.save(self.gid, qid, text)
        return until(lambda: (lambda a: a if a and not a["pending"] else None)(self.q(self.g.view(self.gid), qid).get("answer")))

    def checked(self):
        return until(lambda: (lambda c: c if c and not c["pending"] else None)(self.g.view(self.gid).get("consistency")))


class Common(Bank):
    def test_every_prep_has_each_common_question_once(self):
        keys = [q.get("common") for q in self.v["prep"]["questions"] if q.get("common")]
        self.assertEqual(sorted(keys), sorted(ans.COMMON_KEYS))

    def test_the_writer_is_asked_for_them_and_its_wording_is_kept(self):
        call = next(c for c in self.g.study.pen.calls if c["schema"] is writer.INTERVIEW_PREP_SCHEMA)
        self.assertIn("challenging_project", call["prompt"])
        self.assertIn("scenario questions", iv.PREP_SYSTEM)
        pushback = next(q for q in self.v["prep"]["questions"] if q.get("common") == "pushback")
        self.assertTrue(pushback["question"].startswith("Practice question 1"))   # the writer's own wording for this job

    def test_ones_it_left_out_are_added_in_plain_words_and_show_what_to_cover(self):
        intro = next(q for q in self.v["prep"]["questions"] if q.get("common") == "intro")
        self.assertEqual(intro["question"], "Tell me about yourself.")
        self.assertEqual(intro["likelihood"], "high")

    def test_a_key_is_only_used_once(self):
        qs = [{"id": "a", "common": "intro"}]
        out = ans.ensure_common(qs, lambda t: "id-" + t)
        self.assertEqual(sum(1 for q in out if q.get("common") == "intro"), 1)
        self.assertEqual(len(out), len(ans.COMMON))


class Notes(Bank):
    def test_saving_an_answer_writes_notes_to_reread(self):
        a = self.answered(self.qid("challenging_project"), TEAM_8)
        self.assertEqual(a["text"], TEAM_8)
        self.assertEqual(a["notes"]["opener"], "On the Atlas project I led a team of 8 engineers.")
        self.assertEqual(a["notes"]["story"], "Atlas project")
        self.assertTrue(any("8" in c for c in a["notes"]["claims"]))
        self.assertTrue(a["due"])                                  # a new answer is up for review
        call = next(c for c in self.g.study.pen.calls if c["schema"] is writer.ANSWER_NOTES_SCHEMA)
        self.assertFalse(call["web"])
        self.assertNotIn("RESUME-SECRET", call["prompt"])          # the notes only need the answer

    def test_too_short_is_refused_and_empty_removes_it(self):
        qid = self.qid("pushback")
        with self.assertRaises(ans.study_mod.StudyError):
            self.bank.save(self.gid, qid, "I said no.")
        self.answered(qid, TEAM_12)
        v = self.bank.save(self.gid, qid, "")
        self.assertNotIn("answer", self.q(v, qid))

    def test_notes_for_an_older_version_are_dropped(self):
        qid = self.qid("pushback")
        self.answered(qid, TEAM_12)
        self.bank._notes_job(self.gid, qid, "0" * 16)              # a job for text that's since been replaced
        self.assertEqual(self.q(self.g.view(self.gid), qid)["answer"]["notes"]["opener"], TEAM_12.split(". ")[0] + ".")

    def test_notes_lost_to_a_restart_say_so(self):
        qid = self.qid("pushback")
        self.answered(qid, TEAM_12)
        next(q for q in self.g.goals[self.gid]["prep"]["questions"] if q["id"] == qid)["answer"]["pending"] = "oldboot"
        a = self.q(self.g.view(self.gid), qid)["answer"]
        self.assertFalse(a["pending"])
        self.assertIn("restarted", a["notes_error"])


class Review(Bank):
    def test_remembering_spaces_it_out_and_shaky_brings_it_back(self):
        qid = self.qid("failure")
        self.answered(qid, TEAM_8)
        v = self.bank.recall(self.gid, qid, True)
        self.assertNotIn(qid, v["bank"]["due"])
        self.assertEqual(self.q(v, qid)["answer"]["review"]["due"], "2026-11-23")
        v = self.bank.recall(self.gid, qid, False)
        self.assertIn(qid, v["bank"]["due"])
        self.assertEqual(self.q(v, qid)["answer"]["review"]["streak"], 0)

    def test_the_day_before_the_interview_always_gets_a_review(self):
        today, interview = date(2026, 11, 22), date(2026, 12, 2)
        self.assertEqual(ans.next_due(1, today, interview), date(2026, 11, 23))
        self.assertEqual(ans.next_due(3, today, interview), date(2026, 11, 29))
        self.assertEqual(ans.next_due(9, today, interview), date(2026, 12, 1))
        self.assertEqual(ans.next_due(9, today, None), date(2026, 12, 6))
        self.assertEqual(ans.next_due(9, date(2026, 12, 1), interview), date(2026, 12, 15))   # nothing to move it back to

    def test_no_answer_nothing_to_review(self):
        with self.assertRaises(ans.study_mod.StudyError):
            self.bank.recall(self.gid, self.qid("failure"), True)


class Gaps(Bank):
    def test_common_and_likely_questions_without_an_answer_are_listed(self):
        missing = {m["id"] for m in self.v["bank"]["missing"]}
        self.assertIn(self.qid("pushback"), missing)
        self.answered(self.qid("pushback"), TEAM_12)
        self.assertNotIn(self.qid("pushback"), {m["id"] for m in self.g.view(self.gid)["bank"]["missing"]})

    def test_a_number_left_to_fill_in_is_flagged(self):
        qid = self.qid("proudest")
        self.answered(qid, "I rebuilt the integration layer and cut failures by [add your real number] across every region we served.")
        rows = self.g.view(self.gid)["bank"]["placeholders"]
        self.assertEqual([r["id"] for r in rows], [qid])

    def test_one_story_behind_too_many_answers_is_flagged(self):
        for key in ("challenging_project", "pushback", "failure", "conflict"):
            self.answered(self.qid(key), f"{key}: " + TEAM_8)
        over = self.g.view(self.gid)["bank"]["overused"]
        self.assertEqual(over[0]["story"], "Atlas project")
        self.assertEqual(len(over[0]["ids"]), 4)


class Check(Bank):
    def test_contradicting_answers_are_found(self):
        a, b = self.qid("challenging_project"), self.qid("conflict")
        self.answered(a, TEAM_8)
        self.answered(b, TEAM_12.replace("12", "15"))
        self.bank.check(self.gid)
        c = self.checked()
        self.assertEqual(c["issues"][0]["kind"], "contradiction")
        self.assertEqual(set(c["issues"][0]["question_ids"]), {a, b})
        self.assertFalse(c["stale"])

    def test_it_reads_the_resume_job_interviewers_and_mock_answers_without_tools(self):
        self.answered(self.qid("intro"), TEAM_8)
        self.g.goals[self.gid]["mocks"] = [{"id": "m1", "transcript": [{"who": "you", "text": "SAID-IN-MOCK I had a team of 30."},
                                                                      {"who": "interviewer", "text": "Tell me more."}]}]
        self.bank._check_job(self.gid)          # run in place: this stand-in mock is too bare for the page view
        call = next(c for c in self.g.study.pen.calls if c["schema"] is writer.ANSWER_CHECK_SCHEMA)
        self.assertFalse(call["web"])
        for part in ("RESUME-SECRET", "JD-PRIVATE", "SAID-IN-MOCK", TEAM_8):
            self.assertIn(part, call["prompt"])
        self.assertNotIn("Tell me more.", call["prompt"])          # only what you said

    def test_changing_an_answer_makes_the_check_out_of_date(self):
        qid = self.qid("intro")
        self.answered(qid, TEAM_8)
        self.bank.check(self.gid)
        self.checked()
        self.answered(qid, TEAM_12)
        self.assertTrue(self.g.view(self.gid)["consistency"]["stale"])

    def test_nothing_to_check_without_an_answer(self):
        with self.assertRaises(ans.study_mod.StudyError):
            self.bank.check(self.gid)

    def test_made_up_question_ids_are_dropped(self):
        out = ans.clean_check({"issues": [{"kind": "bogus", "severity": "low", "question_ids": ["x", "q1", "mock"], "detail": "d", "fix": "f"},
                                          {"kind": "role", "severity": "high", "question_ids": [], "detail": "", "fix": ""}]}, {"q1"})
        self.assertEqual(len(out["issues"]), 1)
        self.assertEqual(out["issues"][0]["question_ids"], ["q1", "mock"])
        self.assertEqual(out["issues"][0]["kind"], "unsupported")


class Practice(Bank):
    def test_typed_practice_is_checked_against_your_other_answers(self):
        self.answered(self.qid("intro"), TEAM_8)
        qid = self.qid("pushback")
        self.g.interviews.practice(self.gid, qid, TEAM_12)
        until(lambda: not self.q(self.g.view(self.gid), qid).get("checking"))
        call = [c for c in self.g.study.pen.calls if c["schema"] is writer.INTERVIEW_FEEDBACK_SCHEMA][-1]
        self.assertIn("your_other_answers", call["prompt"])
        self.assertIn("team of 8", call["prompt"])


class Questions(Bank):
    def test_your_own_question_can_be_added_answered_and_removed(self):
        v = self.bank.add_question(self.gid, "Tell me about a time you had to deliver bad news to an executive.", "leadership")
        q = v["prep"]["questions"][0]
        self.assertTrue(q["own"])
        self.assertIn(q["id"], {m["id"] for m in v["bank"]["missing"]})
        with self.assertRaises(ans.study_mod.StudyError):
            self.bank.add_question(self.gid, q["question"], "leadership")
        v = self.bank.remove_question(self.gid, q["id"])
        self.assertNotIn(q["id"], {x["id"] for x in v["prep"]["questions"]})
        with self.assertRaises(ans.study_mod.StudyError):
            self.bank.remove_question(self.gid, self.qid("intro"))

    def test_updating_the_job_keeps_your_answers_and_your_questions(self):
        qid = self.qid("pushback")
        self.answered(qid, TEAM_12)
        own = self.bank.add_question(self.gid, "Why do you want to leave consulting?", "resume")["prep"]["questions"][0]["id"]
        self.g.interviews.update(self.gid, job(notes="NOTES-CHANGED the round moved."))
        v = self.settled(self.g, self.gid)
        self.assertEqual(self.q(v, qid)["answer"]["text"], TEAM_12)
        self.assertTrue(self.q(v, own)["own"])


class Routes(Bank):
    def test_the_web_routes_reach_the_answers(self):
        app = SimpleNamespace(goals=self.g)
        qid = self.qid("intro")
        web.goals_post(app, f"/api/goals/{self.gid}/answer", {"qid": qid, "text": TEAM_8})
        until(lambda: not self.q(self.g.view(self.gid), qid)["answer"]["pending"])
        out = web.goals_post(app, f"/api/goals/{self.gid}/recall", {"qid": qid, "ok": True})
        self.assertNotIn(qid, out["bank"]["due"])
        self.assertTrue(web.goals_post(app, f"/api/goals/{self.gid}/check-answers", {})["consistency"]["pending"])
        self.checked()
        out = web.goals_post(app, f"/api/goals/{self.gid}/add-question", {"question": "What would your first 90 days look like?", "category": "role"})
        own = out["prep"]["questions"][0]["id"]
        out = web.goals_post(app, f"/api/goals/{self.gid}/remove-question", {"qid": own})
        self.assertNotIn(own, json.dumps(out["prep"]["questions"]))


if __name__ == "__main__":
    unittest.main()
