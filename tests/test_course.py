from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from subtitle_translator.course import (
    agy,
    catalog,
    codex,
    estimate,
    repair,
    review,
    store,
    workflow,
)
from subtitle_translator.course.__main__ import execute, parser
from subtitle_translator.course.usage import usage
from subtitle_translator.models import Cue
from subtitle_translator.srt_io import read_srt, write_srt


def line(n, text):
    return Cue(n, f"00:00:{n * 5:02d},000", f"00:00:{n * 5 + 4:02d},500", text)


def label(mention, sense, form, target=None):
    return {
        "id": mention["id"],
        "sense": sense,
        "target": target or mention["start"],
        "form": form,
        "evidence": mention["surface"],
    }


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "output"
        self.src = self.root / "source"
        self.src.mkdir()
        self.file = self.src / "Lecture 1.srt"
        self.cues = [line(2, "The bias term."), line(4, "Social bias.")]
        write_srt(self.cues, self.file)
        self.terms = json.loads(catalog.DEFAULT_TERMS.read_text(encoding="utf-8"))
        self.options = {
            "model": "gpt-6-luna",
            "review_model": "gpt-6.1-terra",
            "size": 20,
            "repairs": 1,
        }
        cm = store.project(self.work, create=True)
        self.db = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.index()
        self.packet = json.loads(self.row()["packet"])
        a, b = self.packet["mentions"]
        self.draft = {
            "cues": [{"id": 2, "ko": "바이어스 항입니다."}, {"id": 4, "ko": "사회적 편견입니다."}],
            "terms": [label(a, "additive", "바이어스"), label(b, "human", "편견")],
        }
        self.clean = {"checked": [2, 4], "issues": []}
        self.provider = Mock()
        self.provider.last = {"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 50}

    def index(self, **kwargs):
        return store.index(self.db, self.src, self.terms, self.options, "tester", **kwargs)

    def row(self):
        return store.active(self.db)[0]

    def run_job(self, *responses):
        self.provider.request.side_effect = responses
        return workflow.Runner(self.db, self.provider, len(responses)).run_job(self.row())

    def edit(self):
        return {"key": self.row()["key"], "checksum": self.row()["checksum"], "draft": self.draft}

    def issue(self, kind="fix", index=2):
        return {"checked": [2, 4], "issues": [{"id": index, "kind": kind, "reason": "의미 대조"}]}

    def patch(self, text="바이어스 항이죠."):
        return {"base": catalog.digest(self.draft), "cues": [{"id": 2, "ko": text}], "terms": []}

    def test_parallel_review_retains_success_and_resumes_only_failed_peer(self):
        self.options.update(
            second_review=agy.NEON, cross_provider=True, second_review_effort="high"
        )
        self.index()
        barrier = threading.Barrier(2, timeout=5)
        prompts = {}

        def answer(model, prompt, schema, effort):
            if model == self.options["model"]:
                return self.draft
            prompts[model] = prompt
            barrier.wait()
            if model == agy.NEON:
                self.assertEqual(effort, "high")
                raise codex.Paused("quota")
            return self.clean

        self.provider.request.side_effect = answer
        with self.assertRaisesRegex(codex.Paused, "quota"):
            workflow.Runner(self.db, self.provider, 3).run_job(self.row())
        self.assertEqual(len(set(prompts.values())), 1)
        self.assertEqual(self.run_job(self.clean), "validated")
        self.assertEqual(self.provider.request.call_count, 4)
        self.assertEqual(self.provider.request.call_args.args[0], agy.NEON)
        result = usage(self.db, 1)["providers"]
        self.assertEqual(result["agy"]["statuses"], {"paused": 1, "ok": 1})
        self.assertEqual(result["codex"]["attempts"], 2)

    def test_split_budget_for_independent_reviews(self):
        self.options.update(second_review="gpt-6.3-astra")
        self.index()
        with self.assertRaises(codex.Paused):
            self.run_job(self.draft, self.clean)
        self.assertEqual(self.run_job(self.clean), "validated")
        self.assertEqual(self.provider.request.call_count, 3)
        self.assertEqual(self.provider.request.call_args.args[0], "gpt-6.3-astra")

    def test_rejected_candidate_preserves_initial_and_preview_cannot_publish(self):
        self.assertEqual(
            self.run_job(self.draft, self.issue(), self.patch(), self.issue("source")),
            "needs_review",
        )
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertEqual(self.run_job(), "needs_review")
        result = review.report(self.db, self.work)
        html = Path(result["report"]).read_text(encoding="utf8")
        self.assertIn('"decision":"rejected"', html)
        self.assertIn("바이어스 항이죠.", html)
        path = workflow.publish(self.db, self.work, preview=True)
        self.assertFalse((path / "complete.json").exists())
        self.assertEqual(read_srt(path / "Lecture 1.review.ko.srt")[0].text, "바이어스 항입니다.")
        self.assertEqual(
            json.loads((path / "review-only.json").read_text(encoding="utf8"))["holds"][0]["first"],
            2,
        )
        with self.assertRaisesRegex(ValueError, "needs_review"):
            workflow.publish(self.db, self.work)
        rev = self.db.execute("SELECT max(id) FROM revisions WHERE action='candidate'").fetchone()[
            0
        ]
        with self.assertRaisesRegex(ValueError, "saved job state"):
            review.rollback(self.db, rev, "reader")

    def test_hold_dominates_conflicting_fix_but_allows_other_id(self):
        both = self.issue("source", 4)
        both["issues"].extend(self.issue()["issues"] + self.issue("fix", 4)["issues"])
        self.assertEqual(self.run_job(self.draft, both, self.patch(), self.clean), "needs_review")
        chosen = json.loads(self.row()["draft"])
        self.assertEqual(chosen["cues"][0]["ko"], "바이어스 항이죠.")
        self.assertEqual(chosen["cues"][1], self.draft["cues"][1])
        data = json.loads(self.provider.request.call_args_list[2].args[1].split("\nDATA\n")[1])
        self.assertEqual(data["editable_cues"], [2])
        self.assertEqual(data["editable_terms"], [self.draft["terms"][0]["id"]])
        self.assertEqual(review.report(self.db, self.work)["changed_cues"], 1)
        self.assertEqual({i["id"] for i in json.loads(self.row()["faults"])}, {4})
        with self.assertRaises(ValueError):
            workflow.publish(self.db, self.work)

    def test_rereview_source_survives_partial_resolution(self):
        rereview = self.issue("source", 4)
        rereview["issues"].extend(self.issue("fix", 4)["issues"])
        self.assertEqual(
            self.run_job(self.draft, self.issue(), self.patch(), rereview), "needs_review"
        )
        row = self.row()
        self.assertEqual(json.loads(row["draft"]), self.draft)
        edit = {"key": row["key"], "checksum": row["checksum"], "ids": [2], "reason": "원문 대조"}
        review.resolve(self.db, edit, "reader")
        self.assertEqual(
            json.loads(self.row()["faults"]),
            [{**rereview["issues"][0], "model": self.options["review_model"]}],
        )
        self.assertFalse(self.row()["locked"])
        with self.assertRaisesRegex(ValueError, "needs_review"):
            workflow.publish(self.db, self.work)

    def test_unknown_sense_in_rejected_patch_is_not_a_draft_hold(self):
        term = {**self.draft["terms"][0], "sense": "?"}
        patch = {**self.patch(), "terms": [term]}
        self.assertEqual(self.run_job(self.draft, self.issue(), patch), "needs_review")
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertEqual([i["kind"] for i in json.loads(self.row()["faults"])], ["fix"])

    def test_held_unknown_sense_allows_independent_repair(self):
        self.draft["terms"][1]["sense"] = "?"
        self.assertEqual(
            self.run_job(self.draft, self.issue(), self.patch(), self.clean), "needs_review"
        )
        self.assertEqual(self.provider.request.call_count, 4)
        chosen = json.loads(self.row()["draft"])
        self.assertEqual(chosen["cues"][0], self.patch()["cues"][0])
        self.assertEqual(chosen["terms"], self.draft["terms"])
        self.assertEqual(
            json.loads(self.row()["faults"]),
            workflow.check(self.packet, self.draft, store.configuration())[2],
        )
        with self.assertRaisesRegex(ValueError, "needs_review"):
            workflow.publish(self.db, self.work)

    def test_new_validation_fault_on_held_cue_rejects_repair(self):
        self.draft["terms"][1].update(sense="?", target=2)
        self.draft["cues"][0]["ko"] += " 사회적 편견은"
        self.draft["cues"][1]["ko"] = "다릅니다."
        self.assertEqual(self.run_job(self.draft, self.issue(), self.patch()), "needs_review")
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertIn(
            "missing_or_reused_form",
            self.db.execute("SELECT data FROM revisions WHERE action='candidate'").fetchone()[0],
        )

    def test_bad_category_and_untyped_opinions_cannot_trigger_repair(self):
        old = {"checked": [2, 4], "issues": [{"id": 2, "reason": "[수정] 오역"}]}
        with self.assertRaises(codex.BadReply):
            self.run_job(self.draft, self.issue("guessed"), old)
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertEqual(self.run_job(self.issue("source")), "needs_review")

    def test_empty_answer_and_invalid_merged_glossary_do_not_replace_draft(self):
        self.assertEqual(self.run_job(self.draft, self.issue(), self.patch("")), "needs_review")
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertEqual(self.provider.request.call_count, 3)
        self.assertIn(
            "missing_or_reused_form",
            self.db.execute("SELECT data FROM revisions WHERE action='candidate'").fetchone()[0],
        )

    def test_patch_bounds_use_positions_and_protect_held_terms(self):
        draft = {"cues": [{"id": n, "ko": "원문"} for n in (1, 8, 40, 100, 200, 300)], "terms": []}
        plan = repair.plan({"mentions": []}, draft, self.issue(index=8)["issues"])
        self.assertEqual(plan["editable_cues"], [1, 8, 40, 100])
        patch = {"base": catalog.digest(draft), "cues": [{"id": 100, "ko": "수정"}], "terms": []}
        self.assertEqual(repair.merge(plan, patch)["cues"][3]["ko"], "수정")
        self.assertEqual(draft["cues"][3]["ko"], "원문")
        for wrong in (
            {"base": "unknown"},
            {"cues": patch["cues"] * 2},
            {"cues": [{"id": 200, "ko": "수정"}]},
            {"cues": [draft["cues"][0]]},
            {"terms": [{"id": "unknown"}]},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(codex.BadReply):
                repair.merge(plan, {**patch, **wrong})

    def test_source_hold_and_abstention_cannot_clear_review(self):
        patch = {**self.patch(), "cues": []}
        self.assertEqual(self.run_job(self.draft, self.issue(), patch), "needs_review")
        self.assertEqual(self.provider.request.call_count, 3)

    def test_number_identifier_and_short_time_are_advisory(self):
        cues = [Cue(2, "00:00:01,000", "00:00:01,013", "540 million with GPT-40."), line(4, "O(1)")]
        write_srt(cues, self.file)
        self.index()
        draft = {
            "cues": [{"id": 2, "ko": "GPT-4o로 5억 4천만입니다."}, {"id": 4, "ko": "O(1)입니다."}],
            "terms": [],
        }
        self.assertEqual(self.run_job(draft, self.clean), "validated")
        self.assertEqual(self.provider.request.call_count, 2)
        page = Path(review.report(self.db, self.work)["report"]).read_text(encoding="utf8")
        self.assertIn("숫자 표기 차이", page)
        self.assertIn("cps_overflow", page)
        self.assertTrue(workflow.publish(self.db, self.work).exists())

    def test_real_quantity_error_still_repaired_after_semantic_review(self):
        write_srt([line(2, "Only 540 million."), line(4, "That's all.")], self.file)
        self.index()
        self.draft = {
            "cues": [{"id": 2, "ko": "5억뿐입니다."}, {"id": 4, "ko": "이게 다입니다."}],
            "terms": [],
        }
        fix = self.issue()
        fix["issues"][0]["reason"] = "540 million에서 4천만이 빠졌습니다."
        self.assertEqual(
            self.run_job(self.draft, fix, self.patch("5억 4천만뿐입니다."), self.clean), "validated"
        )
        self.assertEqual(json.loads(self.row()["draft"])["cues"][0]["ko"], "5억 4천만뿐입니다.")

    def test_cross_provider_requires_explicit_consent_for_each_role(self):
        for arg in ["--repair-model", "--second-review-model"]:
            cmd = ["--work", str(self.root / "other"), "init", str(self.src), arg, agy.NEON]
            with self.subTest(arg=arg), self.assertRaisesRegex(ValueError, "cross-provider"):
                execute(parser().parse_args(cmd))
        self.options.update(second_review=agy.NEON)
        self.index()
        with self.assertRaisesRegex(ValueError, "cross-provider"):
            workflow.Runner(self.db, self.provider, 3)

    def test_draft_only_cli_and_frozen_korean_context(self):
        root = self.root / "cli"
        # A long gap forces one block per packet.
        write_srt([line(2, "One."), line(6, "Two.")], self.file)
        cmd = ["--work", str(root)]

        def cli(*args):
            return execute(parser().parse_args(cmd + list(args)))

        initial = cli("init", str(self.src), "--pack", "1", "--domain", "test course")
        self.assertEqual(initial["packets"], 2)
        a = {"cues": [{"id": 2, "ko": "같은 말입니다."}], "terms": []}
        b = {"cues": [{"id": 6, "ko": "말입니다. 다음입니다."}], "terms": []}
        self.provider.request.side_effect = [
            a,
            b,
            {"checked": [2], "issues": []},
            {"checked": [6], "issues": []},
        ]
        with patch("subtitle_translator.course.__main__.Subscriptions", return_value=self.provider):
            self.assertEqual(cli("run", "--draft-only")["processed"], {"draft": 2})
            self.assertEqual(cli("run", "--draft-only")["calls"], 0)
            completed = cli("run", "--calls", "2")
            self.assertEqual(completed["lecture_usage"][1]["codex"]["attempts"], 4)
        first, second = [
            json.loads(c.args[1].split("\nDATA\n")[1])
            for c in self.provider.request.call_args_list[2:]
        ]
        self.assertEqual(first["after_ko"], b["cues"])
        self.assertEqual(second["before_ko"], a["cues"])
        self.assertEqual(cli("report")["boundaries"], 1)
        self.assertEqual(cli("usage", "--lecture", "1")["providers"]["codex"]["attempts"], 4)
        self.assertIn("test course", self.provider.request.call_args.args[1])

    def test_parallel_review_duration_counts_overlap_once(self):
        self.options.update(second_review=agy.NEON, cross_provider=True)
        self.index()
        self.run_job(self.draft, self.clean, self.clean)
        with self.db:
            for model, start in [(agy.NEON, 7), (self.options["review_model"], 10)]:
                self.db.execute(
                    "UPDATE calls SET seconds=5, usage=? WHERE stage='review' AND model=?",
                    (catalog.encode({"started_unix": start}), model),
                )
        self.assertEqual(usage(self.db, 1)["review_active_seconds"], 8)

    def test_missing_usage_and_local_reuse_are_separate(self):
        self.provider.last = {}
        self.run_job(self.draft, self.clean)
        result = usage(self.db, 1)["providers"]["codex"]
        self.assertEqual(result["missing_usage"], 2)
        self.assertIsNone(result["observed_input"])
        self.assertIsNone(result["overage_credits"])
        self.options["review_model"] = "gpt-6.3-astra"
        self.index()
        self.provider.last = {"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 50}
        self.run_job(self.clean)
        result = usage(self.db, 1)["providers"]["codex"]
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["observed_input"], 200)
        self.assertEqual(result["statuses"]["reused"], 1)
        self.assertEqual(result["missing_usage"], 0)

    def test_reviewer_rejects_after_pause_without_losing_candidate(self):
        with self.assertRaises(codex.Paused):
            self.run_job(self.draft, self.issue(), self.patch())
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)
        self.assertIn(
            '"decision":"pending"',
            Path(review.report(self.db, self.work)["report"]).read_text(encoding="utf8"),
        )
        self.assertEqual(self.run_job(self.issue()), "needs_review")
        self.assertEqual(self.provider.request.call_count, 4)
        self.assertEqual(json.loads(self.row()["draft"]), self.draft)

    def test_nested_forms_keep_source_order_after_korean_reordering(self):
        a, b = self.packet["mentions"]
        self.draft["cues"][0]["ko"] = "편향 보정으로 추정의 편향을 고칩니다."
        self.draft["cues"][1]["ko"] = "결과를 봅시다."
        self.draft["terms"] = [label(a, "data", "편향"), label(b, "adam", "편향 보정", 2)]
        wrapped, links, issues = workflow.check(self.packet, self.draft, store.configuration())
        self.assertFalse(issues)
        self.assertEqual([l["id"] for l in links], [a["id"], b["id"]])
        self.assertEqual(links[1]["span"], [0, 5])
        self.assertEqual(links[0]["span"][0], wrapped[0].text.rindex("편향"))

    def test_repeated_number_is_a_review_note_not_a_hard_failure(self):
        cues = [line(2, "32 filters."), line(4, "32 channels.")]
        packet = {**self.packet, "cues": [vars(c) for c in cues], "mentions": []}
        single = [line(2, "필터와 채널은"), line(4, "각각 32개입니다.")]
        both = [line(2, "필터 32개와"), line(4, "채널 32개입니다.")]
        self.assertFalse(review.number_notes(packet["cues"], both))
        for output in (single, [both[0], line(4, "채널입니다.")]):
            self.assertIn("32", review.number_notes(packet["cues"], output)[0])
        draft = {"cues": [{"id": c.index, "ko": c.text} for c in single], "terms": []}
        self.assertFalse(workflow.check(packet, draft, store.configuration())[2])

    def test_reindexed_reviewer_counts_reused_draft_once(self):
        self.run_job(self.draft, self.clean)
        self.options["review_model"] = "gpt-6.3-astra"
        self.index()
        with self.assertRaises(codex.Paused):
            self.run_job()
        self.run_job(self.clean)
        result = estimate.estimate(self.db)
        self.assertEqual(result["sample"], 1)
        self.assertEqual(result["reused_calls"], 1)
        self.assertEqual(result["through_review"]["sample_calls"], 2)
        self.assertEqual(result["new_calls_only"]["sample_calls"], 1)
        self.assertEqual(result["initial_only"]["sample_input"], 200)
        self.assertEqual(self.provider.request.call_count, 3)

    def test_context_senses_and_verified_release(self):
        self.assertEqual(self.run_job(self.draft, self.clean), "validated")
        result = review.report(self.db, self.work)
        self.assertEqual(result["decisions"], 2)
        decisions = [
            json.loads(l) for l in (self.work / "decisions.jsonl").read_text().splitlines()
        ]
        self.assertEqual([r["concept"] for r in decisions], ["bias.additive", "bias.human"])
        self.assertEqual(decisions[1]["actual"], "편견")
        path = workflow.publish(self.db, self.work)
        self.assertTrue((path / "complete.json").exists())
        actual = read_srt(path / "Lecture 1.ko.srt")
        self.assertEqual([line(2, "바이어스 항입니다."), line(4, "사회적 편견입니다.")], actual)
        self.assertEqual(self.run_job(), "validated")
        self.assertEqual(self.provider.request.call_count, 2)
        write_srt([line(2, "Changed.")], self.file)
        with self.assertRaisesRegex(ValueError, "Changed source"):
            workflow.publish(self.db, self.work)

    def test_anchors_variants_quotes_and_missing_links(self):
        for field, value, reason in [
            ("sense", "?", "unknown_sense"),
            ("form", "편견", "glossary_violation"),
            ("evidence", "a fabricated quote", "ungrounded_evidence"),
            ("target", 3, "invalid_alignment"),
        ]:
            with self.subTest(field=field):
                draft = copy.deepcopy(self.draft)
                draft["terms"][0][field] = value
                faults = workflow.check(self.packet, draft, store.configuration())[2]
                self.assertIn(reason, faults[0]["reason"])
        self.draft["cues"][1]["ko"] = ""
        faults = workflow.check(self.packet, self.draft, store.configuration())[2]
        self.assertEqual(faults[0]["reason"], "empty")

    def test_disallow_reused_span_allow_adjacent(self):
        t = self.draft["terms"]
        t[1].update(target=2, form="바이어스", sense="additive")
        self.assertIn(
            "missing_or_reused_form",
            workflow.check(self.packet, self.draft, store.configuration())[2][0]["reason"],
        )
        t[0].update(target=4, form="편견", sense="human")
        self.assertFalse(workflow.check(self.packet, self.draft, store.configuration())[2])

    def test_incomplete_malformed_or_reordered_cues_are_not_released(self):
        for rows in (
            [{"id": 2, "ko": "가"}],
            list(reversed(self.draft["cues"])),
            self.draft["cues"][:1] * 2,
        ):
            with self.assertRaises(codex.BadReply):
                workflow.structure(self.packet, {**self.draft, "cues": rows})
        with self.assertRaises(codex.BadReply):
            self.run_job({}, {"terms": []})
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(self.provider.request.call_count, 2)
        with self.assertRaisesRegex(ValueError, "still failed"):
            workflow.publish(self.db, self.work)

    def test_pause_resume_replays_same_review_and_repairs_once(self):
        bad = {"checked": [2, 4], "issues": [{"id": 2, "kind": "fix", "reason": "오역"}]}
        with self.assertRaises(codex.Paused):
            self.run_job(self.draft, bad, codex.Paused("limit"))
        self.assertEqual(self.row()["status"], "paused")
        better = {
            "base": catalog.digest(self.draft),
            "cues": [{"id": 2, "ko": "바이어스 항이죠."}],
            "terms": [],
        }
        self.assertEqual(self.run_job(better, self.clean), "validated")
        self.assertEqual(self.provider.request.call_count, 5)
        self.assertEqual(
            [x.args[0] for x in self.provider.request.call_args_list],
            ["gpt-6-luna", "gpt-6.1-terra", "gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra"],
        )
        self.assertEqual(estimate.estimate(self.db)["through_review"]["sample_calls"], 4)

    def test_interruption_and_bad_review_never_mark_done(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_job(self.draft, KeyboardInterrupt())
        with self.assertRaises(codex.BadReply):
            self.run_job({"checked": [4], "issues": []}, {"checked": [], "issues": []})
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(self.run_job(self.clean), "validated")

    def test_review_lock_rollback_and_preview(self):
        self.run_job(self.draft, self.clean)
        revision = self.db.execute("SELECT max(id) FROM revisions").fetchone()[0]
        edit = self.edit()
        review.review(self.db, [edit], "kim")
        self.assertTrue(self.row()["locked"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            review.review(self.db, [edit], "lee")
        self.terms["bias"]["senses"]["human"]["targets"] = ["편향"]
        self.assertEqual(self.index(preview=True)["locked"], 1)
        with self.assertRaisesRegex(ValueError, "Locked"):
            self.index()
        review.rollback(self.db, revision, "kim")
        self.assertFalse(self.row()["locked"])
        self.assertEqual(self.index()["changed"], 1)
        self.assertEqual(self.row()["status"], "pending")

    def test_unrelated_glossary_edit_preserves_jobs_and_manual_edits_are_checked(self):
        self.run_job(self.draft, self.clean)
        self.terms.pop("class")
        self.assertEqual(self.index()["reused"], 1)
        edit = self.edit()
        edit["draft"]["cues"][0]["ko"] = "다른 말"
        with self.assertRaisesRegex(ValueError, "Resolve"):
            review.review(self.db, [edit], "kim")
        self.assertEqual(self.row()["status"], "validated")

    def test_drift_corruption_and_cache_corruption(self):
        with self.assertRaises(codex.Paused):
            self.run_job(self.draft)
        self.db.execute("UPDATE calls SET response='{}'")
        with self.assertRaisesRegex(ValueError, "Corrupt cached"):
            self.run_job(self.clean)
        self.db.execute("UPDATE jobs SET status='approved'")
        with self.assertRaisesRegex(ValueError, "Damaged"):
            workflow.publish(self.db, self.work)

    def test_unknown_held_and_duplicate_writer_refused(self):
        with self.assertRaisesRegex(RuntimeError, "Another course"):
            with store.project(self.work):
                pass
        self.draft["terms"][0]["sense"] = "?"
        self.assertEqual(self.run_job(self.draft, self.clean), "needs_review")
        with self.assertRaisesRegex(ValueError, "needs_review"):
            workflow.publish(self.db, self.work)

    def test_backup_and_newer_options(self):
        dest = self.root / "copy.db"
        store.backup(self.db, dest)
        db = sqlite3.connect(dest)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.assertRaises(FileExistsError):
            store.backup(self.db, dest)
        self.options.update(effort="high", review_effort="medium")
        self.index()
        self.run_job(self.draft, self.clean)
        self.assertEqual(
            [x.kwargs["effort"] for x in self.provider.request.call_args_list], ["high", "medium"]
        )

    def test_new_candidates_are_not_auto_approved(self):
        with self.db:
            self.db.execute(
                "UPDATE settings SET value=? WHERE name='candidates'",
                (catalog.encode([{"term": "new term", "examples": [[1, 2, "a new term"]]}]),),
            )
        entry = {
            "term": "new term",
            "definition": "설명",
            "korean": "새 용어",
            "example": "a new term",
        }
        self.provider.request.return_value = {"proposals": [entry, {**entry, "example": "made up"}]}
        result = workflow.Runner(self.db, self.provider, 1).discover(1)
        self.assertEqual(result["proposals"], [entry])
        self.assertEqual(len(result["unverified"]), 1)
        self.assertEqual(store.setting(self.db, "terms"), self.terms)

    def test_longest_multi_cue_surface(self):
        cues = [line(2, "a self"), line(4, "attention and"), line(5, "self\nattention")]
        names = catalog.lexicon(self.terms)
        mentions = catalog.occurrences(cues, names)
        self.assertEqual([x["term"] for x in mentions], ["self_attention"] * 2)
        self.assertEqual((mentions[0]["start_char"], mentions[0]["end_char"]), (2, 9))
        packets = list(
            catalog.packets(1, self.file, cues, self.terms, names, store.configuration(), 1)
        )
        self.assertEqual([c["index"] for p in packets for c in p["cues"]], [2, 4, 5])
        self.assertIn(4, [c["index"] for c in packets[0]["cues"]])

    def test_reject_invalid_times(self):
        write_srt([Cue(1, "00:00:02,000", "00:00:01,000", "Bad")], self.file)
        with self.assertRaises(ValueError):
            self.index()

    def test_unsafe_markup_cannot_close_report_data_script(self):
        self.draft["cues"][0]["ko"] = "바이어스 </script>"
        store.save(self.db, self.row()["key"], "draft", self.draft, [])
        page = Path(review.report(self.db, self.work)["report"]).read_text()
        self.assertEqual(page.count("</script>"), 1)

    def test_reviewer_flags_and_corrected_revision(self):
        self.run_job(self.draft, self.clean)
        change = self.edit()
        change["issues"] = [{"id": 4, "reason": "원문과 대조 필요"}]
        review.review(self.db, [change], "reviewer", flag=True)
        self.assertEqual(self.row()["status"], "needs_review")
        with self.assertRaises(ValueError):
            workflow.publish(self.db, self.work)
        review.review(self.db, [{**self.edit(), "reason": "checked recording"}], "human")
        self.assertTrue(self.row()["locked"])
        self.assertIn(
            "checked recording",
            self.db.execute("SELECT data FROM revisions ORDER BY id DESC").fetchone()[0],
        )

    def test_recheck_never_clears_existing_issues(self):
        self.run_job(self.draft, self.clean)
        reply = {"checked": [2, 4], "issues": [{"id": 2, "kind": "source", "reason": "원문 확인"}]}
        self.provider.request.side_effect = [reply]
        runner = workflow.Runner(self.db, self.provider, 1)
        runner.recheck(self.row(), "reviewer")
        runner.recheck(self.row(), "reviewer")
        self.assertEqual(self.row()["status"], "needs_review")
        self.assertEqual(len(json.loads(self.row()["faults"])), 1)

    def test_audit_counts_misses_and_verified_release(self):
        from subtitle_translator.course.audit import audit, verify_release

        ref = [
            {
                "lecture": 1,
                "id": "2.4",
                "term": "bias",
                "sense": "additive",
                "target": 2,
                "span": [0, 4],
            },
            {"lecture": 1, "id": "4.7", "term": "bias", "sense": "human"},
            {"lecture": 1, "id": "4.0", "term": "social", "sense": "adjective"},
        ]
        self.assertEqual(audit(self.db, ref)["reference"]["checked"], 0)
        self.run_job(self.draft, self.clean)
        score = audit(self.db, ref)["reference"]
        self.assertEqual(score["detected"], 2)
        self.assertEqual(score["sense_accuracy_on_checked"], 1)
        self.assertEqual(score["alignment_accuracy_on_checked"], 1)
        dest = workflow.publish(self.db, self.work)
        self.assertEqual(verify_release(dest)["verified"], 1)
        (dest / "Lecture 1.ko.srt").write_text("truncated")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify_release(dest)

    def test_no_implicit_cross_provider_and_agy_defaults(self):
        args = ["--work", str(self.root / "test"), "init", str(self.src), "--model", agy.NEON]
        with self.assertRaisesRegex(ValueError, "cross-provider"):
            execute(parser().parse_args(args + ["--review-model", "gpt-6.1-terra"]))
        execute(parser().parse_args(args))
        with store.project(self.root / "test", readonly=True) as db:
            self.assertEqual(store.setting(db, "options")["review_model"], agy.NEON)

    def test_single_file_project_does_not_include_unrelated_files(self):
        self.file.with_name("Lecture 2.srt").write_bytes(self.file.read_bytes())
        impact = store.index(self.db, self.file, self.terms, self.options, "test")
        self.assertEqual(impact["lectures"], 1)
        self.run_job(self.draft, self.clean)
        out = workflow.publish(self.db, self.work)
        self.assertEqual([p.name for p in out.glob("*.srt")], ["Lecture 1.ko.srt"])
        with self.assertRaisesRegex(ValueError, "No English"):
            catalog.load_sources(out / "Lecture 1.ko.srt")

    def test_grouped_calls_resume_from_draft(self):
        root = self.root / "batch"
        self.file.with_name("Lecture 2.srt").write_bytes(self.file.read_bytes())
        cmd = ["--work", str(root)]
        execute(parser().parse_args(cmd + ["init", str(self.src)]))
        self.provider.request.side_effect = [self.draft, self.draft, self.clean, self.clean]
        with patch("subtitle_translator.course.__main__.Subscriptions", return_value=self.provider):
            for state in ("draft", "validated"):
                result = execute(parser().parse_args(cmd + ["run", "--calls", "2", "--group", "2"]))
                self.assertEqual(result["project"], {state: 2})
        self.assertEqual(self.provider.request.call_count, 4)

    def test_unknown_sense_cannot_be_approved(self):
        self.run_job(self.draft, self.clean)
        self.draft["terms"][0]["sense"] = "?"
        with self.assertRaisesRegex(ValueError, "Resolve"):
            review.review(self.db, [self.edit()], "abc")


class ProvidersTest(unittest.TestCase):
    def test_no_provider_credentials(self):
        with patch.dict(
            os.environ, OPENAI_API_KEY="fake", GEMINI_API_KEY="fake", OPENAI_BASE_URL="fake"
        ):
            self.assertFalse(
                {"OPENAI_API_KEY", "GEMINI_API_KEY", "OPENAI_BASE_URL"}
                & codex._environment().keys()
            )

    def test_codex_events_and_wrong_effort(self):
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}
        end = {"type": "turn.completed", "usage": {"input_tokens": 123}}
        raw = "\n".join(map(json.dumps, [event, end]))
        self.assertEqual(codex._parse(raw, 0), ({}, {"input_tokens": 123}))
        with self.assertRaises(codex.Paused):
            codex._parse(raw, 1)
        with self.assertRaises(codex.Paused):
            codex._parse(raw.replace("agent_message", "command_execution"), 0)
        with patch.object(
            codex, "subscription", return_value={"models": {"gpt-6.3-astra": ["low"]}}
        ):
            with self.assertRaisesRegex(codex.Paused, "effort"):
                codex.Codex().request("gpt-6.3-astra", "", {}, effort="instant")

    def test_agy_must_match_model_and_forbid_tools(self):
        model = "gemini-4-hydrogen-low"
        events = [
            {"event": "init", "init": {"model": model}},
            {"event": "step_update", "step_update": {"step_type": "finish"}},
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "num_turns": 2,
                    "structured_output": {"terms": []},
                    "usage": {"input_tokens": 101, "cache_read_tokens": 90},
                },
            },
        ]
        raw = "\n".join(map(json.dumps, events))
        self.assertEqual(agy._parse(raw, model)[1]["cached_input_tokens"], 90)
        with self.assertRaises(codex.Paused):
            agy._parse(raw, "other")
        with self.assertRaises(codex.Paused):
            agy._parse(raw.replace("finish", "run_command"), model)

    def test_agy_stops_on_either_bucket(self):
        buckets = [
            {"window": "weekly", "remaining_fraction": 0.9},
            {"window": "5h", "remaining_fraction": 0.15},
        ]
        data = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "description": "Gemini 4 Hydrogen",
                            "buckets": buckets,
                        }
                    ]
                }
            },
        }
        with patch.object(agy, "_run", return_value=json.dumps(data)):
            with self.assertRaises(codex.Paused):
                agy.Antigravity(20).request(agy.HYDROGEN, "", {})
            self.assertEqual(agy.quota(10)["5h"]["remaining"], 15)

    def test_cost_does_not_double_count_cache_or_reasoning(self):
        u = {
            "input_tokens": 1000000,
            "cached_input_tokens": 750000,
            "output_tokens": 100000,
            "thinking_tokens": 100,
        }
        self.assertAlmostEqual(estimate.cost("gpt-6.3-astra", u), 6.30)
        self.assertAlmostEqual(estimate.cost("gemini-4-hydrogen", u, False), 1.6875)
        self.assertIsNone(estimate.cost("unlisted", u))
        self.assertIsNone(estimate.cost("gemini-4-hydrogen", u, rates=estimate.RATES))

    def test_agy_separate_cache_counter(self):
        usage = {
            "input_tokens": 4603,
            "cached_input_tokens": 15742,
            "output_tokens": 3928,
            "thinking_tokens": 2925,
        }
        self.assertEqual(estimate.inputs(agy.NEON, usage), 20345)
        self.assertAlmostEqual(
            estimate.cost(agy.NEON, usage), (4603 * 3 + 15742 * 0.15 + 3928 * 15) / 1e6
        )
        self.assertAlmostEqual(estimate.cost(agy.NEON, usage, False), (20345 * 3 + 3928 * 15) / 1e6)

    def test_codex_account_guard(self):
        import io

        for account, windows in [
            ({"type": "apiKey"}, {}),
            ({"type": "chatgpt"}, {}),
            (
                {"type": "chatgpt"},
                {"primary": {"usedPercent": 10}, "secondary": {"usedPercent": 95}},
            ),
        ]:
            with self.subTest(account=account, windows=windows):
                process = Mock()
                process.stdin = io.StringIO()
                process.stdout = io.StringIO(
                    "\n".join(
                        json.dumps({"id": i, "result": obj})
                        for i, obj in [
                            (1, {}),
                            (2, {"account": account}),
                            (3, {"rateLimits": windows}),
                        ]
                    )
                )
                with patch.object(codex.subprocess, "Popen", return_value=process):
                    with self.assertRaises(codex.Paused):
                        codex.subscription(reserve=15)
                    process.terminate.assert_called_once()

    def test_unapproved_cross_provider_stops(self):
        from subtitle_translator.course.__main__ import Subscriptions

        provider = Subscriptions(30)
        with (
            patch.object(provider.google, "request", side_effect=codex.Paused),
            patch.object(provider.openai, "request") as other,
        ):
            with self.assertRaises(codex.Paused):
                provider.request(agy.HYDROGEN, "", {})
            other.assert_not_called()

    def test_legacy_glossary_and_empty_cues(self):
        from subtitle_translator.config import load_runtime_config
        from subtitle_translator.glossary import GlossaryStore
        from subtitle_translator.models import (
            EmittedCue,
            GlossaryEntry,
            TranslationBlock,
        )
        from subtitle_translator.quality import pre_wrap_gate

        terms = GlossaryStore(None)
        terms.entries["neural network"] = GlossaryEntry(
            source="neural network", target="신경망", note="", mode="hard"
        )
        self.assertEqual(len(terms.relevant_terms(["neural\nnetwork"])), 1)
        block = TranslationBlock([line(1, "Intro."), line(2, "Conclusion.")])
        reasons = pre_wrap_gate(
            block, [EmittedCue(1, "도입입니다."), EmittedCue(2, "")], [], load_runtime_config()
        ).repair_reasons
        self.assertIn("cue_empty", reasons)
