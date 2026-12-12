"""Exercise the same CLI an agent sees, with no external subscriptions."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from subtitle_translator.course.__main__ import execute, main, parser
from subtitle_translator.course.catalog import digest
from subtitle_translator.course.codex import Paused
from subtitle_translator.course.store import project
from subtitle_translator.models import Cue
from subtitle_translator.srt_io import read_srt, write_srt


def line(n, text, time):
    return Cue(n, f"00:00:{time:02d},000", f"00:00:{time + 3:02d},000", text)


def issue(n, kind="fix"):
    return {"id": n, "kind": kind, "reason": f"check cue {n}"}


def draft(*items):
    return {"cues": [{"id": n, "ko": text} for n, text in items], "terms": []}


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "source"
        self.src.mkdir()
        self.work = self.root / "work"
        self.file = self.src / "Lecture 1.srt"
        self.en = [line(7, "How many?", 2), line(19, "Just two.", 9)]
        write_srt(self.en, self.file)
        self.terms = self.root / "terms.json"
        self.terms.write_text("{}", encoding="utf-8")
        self.provider = Mock(last={"input_tokens": 15, "output_tokens": 12})
        mock = patch(
            "subtitle_translator.course.__main__.Subscriptions", return_value=self.provider
        )
        mock.start()
        self.addCleanup(mock.stop)
        self.draft = draft((7, "몇 개인가요?"), (19, "단 두 개입니다."))
        self.clean = {"checked": [7, 19], "issues": []}

    def cli(self, *args, data=None):
        with patch("sys.stdin", io.StringIO(json.dumps(data, ensure_ascii=False))):
            return execute(parser().parse_args(["--work", str(self.work), *map(str, args)]))

    def init(self, *args):
        return self.cli("init", self.src, "--terms", self.terms, *args)

    def inspect(self, n=7, *args):
        return self.cli("inspect", "--lecture", 1, "--cue", n, *args)

    def counts(self):
        with project(self.work, readonly=True) as db:
            return [
                db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                for name in ("calls", "revisions")
            ]


class CommandTests(Workspace):
    def invoke(self, *args, data=b"", code=0):
        tool = Path(__file__).resolve().parents[1]
        command = [
            sys.executable,
            "-S",
            "-B",
            str(tool),
            "--work",
            str(self.work),
            "--json",
            *map(str, args),
        ]
        result = subprocess.run(command, cwd=self.root, input=data, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertNotIn(b"Traceback", result.stderr)
        return json.loads(result.stdout.decode("utf-8"))

    def test_external_directory_entrypoint_with_utf8_and_json_failures(self):
        self.assertEqual(self.invoke("inspect", code=2)["error"]["code"], "arguments")
        self.invoke("init", self.file, "--model", "agent", "--no-terms")
        task = self.invoke("next")["agents"][0]["task"]
        malformed = self.invoke("submit", task, "-", data=b'{"terms":[],"terms":[]}', code=1)
        self.assertIn("Duplicate JSON field", malformed["error"]["message"])
        bad = self.invoke("submit", task, "-", data=b"{}", code=1)
        self.assertEqual(bad["error"]["code"], "invalid_reply")
        reply = json.dumps(self.draft, ensure_ascii=False).encode("utf-8-sig")
        self.assertEqual(self.invoke("submit", task, "-", data=reply)["state"], "draft")
        self.assertEqual(self.invoke("next")["input"]["draft"], self.draft)

    def test_json_pause_keeps_actual_progress_and_exit_code(self):
        self.init()
        self.provider.request.side_effect = [self.draft, Paused("quota limit")]
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", ["tool", "--json", "--work", str(self.work), "run"]),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(main(), 3)
        result = json.loads(out.getvalue())
        self.assertEqual(result["error"]["code"], "paused")
        self.assertEqual(result["progress"]["calls"], 2)
        self.assertEqual(result["progress"]["interrupted"]["state"], "paused")
        self.assertEqual(self.cli("status")["states"], {"paused": 1})
        self.assertEqual(self.cli("next")["stage"], "review")


class TriageTests(Workspace):
    def held(self):
        self.init("--repairs", 0)
        self.provider.request.side_effect = [
            self.draft,
            {**self.clean, "issues": [issue(7), issue(7, "source"), issue(19)]},
        ]
        self.cli("run")

    def test_queue_groups_by_cue_and_inspect_stays_bounded(self):
        self.held()
        before = self.counts()
        page = self.cli("queue", "--limit", 1)
        self.assertEqual((page["total"], page["next_offset"]), (2, 1))
        self.assertEqual(page["items"][0]["issues"], 2)
        last = self.cli("queue", "--limit", 1, "--offset", 1)
        self.assertEqual(last["items"][0]["cue"], 19)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(self.cli("queue", "--kind", "source")["total"], 1)
        view = self.inspect(7, "--context", 0)
        self.assertEqual(len(view["context"]), 1)
        self.assertEqual(view["other_issue_ids"], [19])
        self.assertEqual(view["initial"], "몇 개인가요?")
        with self.assertRaises(ValueError):
            self.inspect(8)
        with self.assertRaises(ValueError):
            self.cli("queue", "--limit", 101)
        self.assertEqual(self.counts(), before)

    def test_dry_run_partial_resolution_staleness_and_release(self):
        self.held()
        before = self.counts()
        edit = {
            **self.inspect()["resolution"],
            "reason": "checked recording",
            "cues": [{"id": 7, "ko": "몇 개죠?"}],
        }
        probe = self.cli("resolve", "-", "--dry-run", data=edit)
        self.assertEqual(self.counts(), before)
        self.assertEqual(probe["decisions"][0]["remaining_ids"], [19])
        result = self.cli("resolve", "-", data=edit)
        self.assertEqual(result["decisions"][0]["closed"], 2)
        self.assertEqual(self.cli("queue")["total"], 1)
        self.assertEqual(self.cli("queue", "--kind", "changed")["items"][0]["cue"], 7)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.cli("resolve", "-", data=edit)
        with self.assertRaisesRegex(ValueError, "needs_review"):
            self.cli("publish")
        self.cli("resolve", "-", data={**self.inspect(19)["resolution"], "reason": "checked"})
        self.assertTrue(self.inspect()["locked"])
        self.assertNotIn("resolution", self.inspect())
        history = self.cli("history")
        self.assertEqual(history[0]["resolved"], [19])
        output = Path(self.cli("publish")["release"])
        self.assertEqual(read_srt(output / "Lecture 1.ko.srt")[0].text, "몇 개죠?")
        self.assertEqual(self.provider.request.call_count, 2)

    def test_refuse_wrong_cue_invalid_edits_and_duplicate_resolution(self):
        self.held()
        before = self.counts()
        edit = {**self.inspect()["resolution"], "reason": "checked"}
        for bad in [
            {"ids": [True]},
            {"ids": [7, 7]},
            {"ids": [7, 12]},
            {"reason": " "},
            {"cues": [{"id": 19, "ko": "다른 자막"}]},
            {"cues": [{"id": 7, "ko": " "}]},
            {"extra": "unexpected"},
            {"terms": [{}]},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.cli("resolve", "-", data={**edit, **bad})
        with self.assertRaises(ValueError):
            self.cli("resolve", "-", data=[edit, edit])
        self.assertEqual(before, self.counts())

    def test_external_edit_and_boundary_ignore_other_lectures(self):
        self.file.with_name("Lecture 2.srt").write_bytes(self.file.read_bytes())
        self.init("--pack", 1)
        self.provider.request.side_effect = [
            draft((7, "반복입니다.")),
            {"checked": [7], "issues": []},
            draft((19, "입니다. 다음입니다.")),
            {"checked": [19], "issues": []},
        ]
        self.cli("run", "--lecture", 1)
        view = self.inspect(19, "--context", 12)
        self.assertEqual(len(view["context"]), 2)
        self.assertTrue(view["context"][0]["adjacent_packet"])
        self.assertEqual(self.cli("queue", "--kind", "boundary")["total"], 1)
        path = self.root / "corrected.srt"
        write_srt([line(7, "반복입니다.", 2), line(19, "다음입니다.", 9)], path)
        comparison = ("--against", path, "--lecture", 1)
        self.assertEqual(self.cli("queue", *comparison)["items"][0]["cue"], 19)
        self.assertEqual(self.cli("queue", "--kind", "boundary", *comparison)["total"], 0)
        self.assertEqual(
            self.inspect(19, "--against", path)["context"][1]["external"], "다음입니다."
        )
        with self.assertRaises(ValueError):
            self.cli("queue", "--against", path)
        write_srt([line(7, "반복입니다.", 2), line(19, "다음입니다.", 10)], path)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.cli("queue", *comparison)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.inspect(7, "--against", path)

    def test_changed_source_prevents_calls_and_stale_sign_off(self):
        self.held()
        edit = {**self.inspect()["resolution"], "reason": "checked"}
        self.file.write_text(
            self.file.read_text(encoding="utf-8").replace("two", "three"), encoding="utf-8"
        )
        for action in [("resolve", "-"), ("run",), ("recheck", "--lecture", 1, "--cue", 7)]:
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Changed source"):
                self.cli(*action, data=edit)
        self.assertEqual(self.provider.request.call_count, 2)

    def test_history_filters_and_atomic_multi_packet_decisions(self):
        self.init("--pack", 1, "--repairs", 0)
        self.provider.request.side_effect = [
            draft((7, "몇 개죠?")),
            {"checked": [7], "issues": [issue(7)]},
            draft((19, "두 개요.")),
            {"checked": [19], "issues": [issue(19)]},
        ]
        self.cli("run")
        edits = [{**self.inspect(n)["resolution"], "reason": "checked"} for n in (7, 19)]
        before = self.counts()
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.cli("resolve", "-", data=[edits[0], {**edits[1], "checksum": "stale"}])
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.cli("queue")["total"], 2)
        self.cli("resolve", "-", data=edits)
        filtered = self.cli("history", "--lecture", 1, "--cue", 7, "--limit", 2)
        self.assertEqual(len(filtered), 2)
        self.assertTrue(all(row["first"] == 7 and row["can_rollback"] for row in filtered))
        self.assertEqual(filtered[0]["resolved"], [7])
        self.cli("rollback", filtered[1]["id"])
        self.assertEqual(self.cli("queue")["total"], 1)
        self.assertTrue(self.inspect(19)["locked"])

    def test_advisories_also_work_directly_on_an_external_srt(self):
        write_srt([line(7, "About 5 million.", 2), line(19, "Use ResNet-50.", 9)], self.file)
        self.init("--model", "agent")
        ko = self.root / "translated.srt"
        write_srt([line(7, "약 5억입니다.", 2), line(19, "VGG-50을 쓰세요.", 9)], ko)
        before = self.counts()
        numbers = self.cli("queue", "--kind", "number", "--against", ko)
        self.assertEqual(numbers["total"], 1)
        self.assertIn("5억", numbers["items"][0]["advisory"])
        self.assertIn("number", self.inspect(7, "--against", ko)["external_advisories"])
        self.assertEqual(
            self.cli("queue", "--kind", "identifier", "--against", ko)["items"][0]["cue"], 19
        )
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.cli("queue")["total"], 0)
        self.provider.request.assert_not_called()


class HandoffTests(Workspace):
    def next(self, *args):
        return self.cli("next", *args)

    def send(self, response, *, task=None, dry=False):
        if not task:
            task = self.next()["agents"][0]["task"]
        return self.cli("submit", task, "-", *(["--dry-run"] if dry else []), data=response)

    def test_offline_project_through_verified_release(self):
        self.init("--model", "agent", "--second-review-model", "agent:linguist")
        before = self.counts()
        task = self.next()
        self.assertEqual(task["action"], "submit")
        self.assertEqual(task["stage"], "translate")
        self.assertIn("instructions", task)
        self.assertEqual([c["id"] for c in task["input"]["cues"]], [7, 19])
        self.assertNotIn("input", self.next("--brief"))
        self.assertEqual(self.next(), task)
        ticket = task["agents"][0]["task"]
        self.assertEqual(self.send(self.draft, dry=True)["state"], "draft")
        self.assertEqual(before, self.counts())
        drafted = self.send(self.draft)
        self.assertEqual(drafted["state"], "draft")
        self.assertEqual(drafted["lecture_submissions"][1]["total"], 1)
        self.assertEqual(drafted["lecture_usage"], {1: {}})
        counts = self.counts()
        self.assertTrue(self.send(self.draft, task=ticket)["duplicate"])
        self.assertEqual(counts, self.counts())
        with self.assertRaisesRegex(ValueError, "different response"):
            self.send(draft((7, "다른 답"), (19, "입니다.")), task=ticket)
        review = self.next()
        a, b = review["agents"]
        self.assertEqual(review["stage"], "review")
        self.assertNotIn("lecture_usage", self.send(self.clean, task=b["task"]))
        remaining = self.next()
        self.assertEqual(remaining["agents"], [a])
        self.assertEqual(remaining["input"], review["input"])
        completed = self.send(self.clean, task=a["task"])
        self.assertEqual(completed["state"], "validated")
        self.assertEqual(completed["lecture_submissions"][1]["total"], 3)
        self.assertIsNone(completed["lecture_review_active_seconds"][1])
        self.assertEqual(self.next()["action"], "publish")
        output = Path(self.cli("publish")["release"])
        self.assertEqual(self.next(), {"action": "done", "release": str(output)})
        self.assertEqual(self.cli("verify", output)["verified"], 1)
        self.assertEqual(self.cli("status")["agent_submissions"], 3)
        self.assertEqual(self.counts()[0], 0)
        activity = self.cli("usage")
        self.assertEqual(activity["providers"], {})
        self.assertEqual(activity["agent_submissions"]["by_stage"], {"translate": 1, "review": 2})
        self.assertIsNone(activity["review_active_seconds"])
        self.provider.request.assert_not_called()
        (output / "Lecture 1.ko.srt").write_bytes(b"modified")
        self.assertNotEqual(self.next()["action"], "done")

    def test_partial_reviews_do_not_leak_or_skip_rereview_after_edit(self):
        self.init("--model", "agent:author", "--second-review-model", "agent:qa")
        self.send(self.draft)
        issues = {**self.clean, "issues": [issue(7)]}
        self.send(issues)
        self.assertNotIn("check cue 7", json.dumps(self.next()))
        self.send(self.clean)
        step = self.next()
        self.assertEqual(step["stage"], "repair")
        self.assertEqual(step["agents"][0]["agent"], "agent:author")
        fix = {**draft((7, "몇 개죠?")), "base": step["input"]["base"]}
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.send({**fix, "base": "bad"})
        self.assertEqual(step, self.next())
        self.assertEqual(self.send(fix, dry=True)["next"]["stage"], "rereview")
        self.assertEqual(step, self.next())
        self.send(fix)
        pending = self.next()
        self.assertEqual(pending["stage"], "rereview")
        self.assertEqual(len(pending["agents"]), 2)
        self.assertNotIn("fix", pending["input"])
        self.assertEqual(pending["input"]["draft"]["cues"][0]["ko"], "몇 개죠?")
        before = self.counts()
        self.next()
        self.next()
        self.assertEqual(before, self.counts())
        self.send(self.clean)
        self.assertEqual(
            self.send({**self.clean, "issues": [issue(7, "source")]})["state"], "needs_review"
        )
        self.assertEqual(self.next()["action"], "inspect")
        view = self.inspect()
        self.assertEqual(view["initial"], view["context"][0]["ko"])
        self.assertEqual(view["candidates"][0]["ko"], "몇 개죠?")
        self.assertEqual(view["candidates"][0]["decision"], "rejected")
        self.assertEqual(self.cli("queue", "--kind", "rejected")["total"], 1)
        with self.assertRaisesRegex(ValueError, "needs_review"):
            self.cli("publish")

    def test_draft_pass_and_stale_context_between_tasks(self):
        self.init("--model", "agent", "--pack", 1)
        first = draft((7, "몇 개인가요?"))
        second = draft((19, "단 두 개입니다."))
        self.send(first)
        early = self.next()
        self.assertEqual(early["stage"], "review")
        self.assertNotIn("after_ko", early["input"])
        self.assertEqual(self.next("--draft-only")["cue"], 19)
        self.send(second, task=self.next("--draft-only")["agents"][0]["task"])
        self.assertEqual(self.next("--draft-only")["action"], "review")
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.send({"checked": [7], "issues": []}, task=early["agents"][0]["task"])
        self.assertEqual(self.next()["input"]["after_ko"], second["cues"])
        self.send({"checked": [7], "issues": []})
        self.assertEqual(self.next()["input"]["before_ko"], first["cues"])

    def test_agent_cannot_submit_as_provider_or_for_archived_packet(self):
        self.init("--model", "agent")
        ticket = self.next()["agents"][0]["task"]
        self.init("--model", "gpt-6.3-astra")
        remote = self.next()
        self.assertEqual(remote["action"], "run")
        self.assertEqual(remote["agents"], [])
        self.assertNotIn("input", remote)
        with self.assertRaisesRegex(ValueError, "Inactive"):
            self.send(self.draft, task=ticket)
        self.assertEqual(self.cli("run", "--cache-only")["uncached_packets"], 1)
        self.assertEqual(self.counts()[0], 0)
        self.provider.request.assert_not_called()

    def test_hybrid_agent_author_paid_reviewer_has_no_implicit_call(self):
        args = ["--model", "agent", "--review-model", "gpt-6.1-terra"]
        with self.assertRaisesRegex(ValueError, "cross-provider"):
            self.init(*args)
        self.init(*args, "--cross-provider")
        self.assertEqual(self.cli("run")["next"]["action"], "submit")
        self.send(self.draft)
        self.assertEqual(self.next()["providers"], [{"model": "gpt-6.1-terra", "effort": "low"}])
        self.assertEqual(self.counts()[0], 0)
        self.provider.request.side_effect = [self.clean]
        finished = self.cli("run")
        self.assertEqual(finished["calls"], 1)
        self.assertEqual(finished["lecture_usage"][1]["codex"]["observed_input"], 15)
        self.assertIsNotNone(finished["lecture_review_active_seconds"][1])
        self.assertEqual(finished["lecture_submissions"][1]["total"], 1)
        self.assertEqual(self.cli("usage")["providers"]["codex"]["attempts"], 1)
        self.assertEqual(self.cli("usage")["agent_submissions"]["total"], 1)
        self.assertEqual(self.provider.request.call_args.args[0], "gpt-6.1-terra")
        self.assertEqual(self.next()["action"], "publish")

    def test_hybrid_paid_draft_agent_review_and_cache_only(self):
        self.init("--review-model", "agent:reader")
        self.provider.request.side_effect = [self.draft]
        done = self.cli("run")
        self.assertEqual(done["calls"], 1)
        self.assertEqual(done["next"]["stage"], "review")
        self.assertEqual(done["next"]["state"], "draft")
        self.assertEqual(done["processed"], {"draft": 1})
        self.send(self.clean)
        self.assertEqual(self.next()["action"], "publish")
        self.init("--review-model", "agent:second")
        before = self.counts()
        self.assertEqual(self.next("--draft-only")["action"], "cache")
        self.assertEqual(self.counts(), before)
        done = self.cli("run", "--draft-only", "--cache-only")
        self.assertEqual(done["calls"], 0)
        self.assertEqual(done["processed"], {"draft": 1})
        self.assertEqual(self.next()["agents"][0]["agent"], "agent:second")
        self.assertEqual(self.provider.request.call_count, 1)

    def test_reject_malformed_or_edited_source_without_persisting_submission(self):
        self.init("--model", "agent")
        before = self.counts()
        with self.assertRaisesRegex(ValueError, "cue ids"):
            self.send(draft((7, "누락")))
        task = self.next()
        write_srt(self.en[:1], self.file)
        with self.assertRaisesRegex(ValueError, "Changed source"):
            self.send(self.draft, task=task["agents"][0]["task"])
        self.assertEqual(self.counts(), before)

    def test_submission_and_checkpoint_are_atomic(self):
        self.init("--model", "agent")
        before = self.counts()
        with patch("subtitle_translator.course.workflow.save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.send(self.draft)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.next()["stage"], "translate")

    def test_published_course_covers_one_lecture_and_detects_matching_fake_manifest(self):
        self.file.with_name("Lecture 2.srt").write_bytes(self.file.read_bytes())
        self.init("--model", "agent")
        for _ in (1, 2):
            self.send(self.draft)
            self.send(self.clean)
        root = Path(self.cli("publish")["release"])
        self.assertEqual(self.next("--lecture", 1), {"action": "done", "release": str(root)})
        self.cli("publish", "--lecture", 2)
        self.assertEqual(self.next()["action"], "done")
        manifest = root / "complete.json"
        info = json.loads(manifest.read_text(encoding="utf-8"))
        name = "Lecture 1.ko.srt"
        (root / name).write_bytes(b"other revision")
        info["files"][name] = digest(b"other revision".hex())
        manifest.write_text(json.dumps(info), encoding="utf-8")
        self.assertEqual(self.next("--lecture", 1)["action"], "publish")
        self.assertEqual(self.next()["action"], "publish")
        manifest.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid release manifest"):
            self.cli("verify", root)
        self.assertEqual(self.next()["action"], "publish")
        write_srt(self.en[:1], self.file)
        with self.assertRaisesRegex(ValueError, "Changed source"):
            self.next("--lecture", 1, "--cue", 7)

    def test_hybrid_pair_waits_for_explicit_provider_run_without_leaking_peer_issue(self):
        self.init(
            "--model",
            "agent",
            "--second-review-model",
            "gpt-6.1-terra",
            "--cross-provider",
            "--repairs",
            0,
        )
        self.send(self.draft)
        pending = self.next()
        self.assertEqual(pending["action"], "submit")
        self.assertTrue(pending["providers"])
        self.send({**self.clean, "issues": [issue(19, "source")]})
        self.assertEqual(self.next()["action"], "run")
        self.cli("run", "--cache-only")
        self.provider.request.assert_not_called()
        self.provider.request.side_effect = [self.clean]
        self.assertEqual(self.cli("run")["calls"], 1)
        self.assertNotIn("check cue 19", self.provider.request.call_args.args[1])
        self.assertEqual(self.next()["cue"], 19)

    def test_local_response_reports_json_path_and_leaves_task_open(self):
        self.init("--model", "agent")
        before = self.counts()
        for item, message in [
            ({"id": True, "ko": "잘못됨"}, r"cues\[1\].id: expected integer"),
            ({"id": 19, "text": "잘못됨"}, r"cues\[1\]: missing fields .*ko"),
            ({"id": 19, "ko": " \n"}, r"cues\[1\].ko: empty translation for cue 19"),
            ({"id": 7, "ko": "잘못됨"}, r"cues\[1\].*expected 19, got 7"),
        ]:
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, message):
                self.send({"cues": [self.draft["cues"][0], item], "terms": []})
        self.assertEqual(before, self.counts())
        self.send(self.draft)
        with self.assertRaisesRegex(ValueError, r"checked\[1\].*expected 19"):
            self.send({"checked": [7], "issues": []})
        self.assertEqual(self.next()["stage"], "review")


class ImportTests(Workspace):
    def setUp(self):
        super().setUp()
        self.ko = self.root / "ko"
        self.ko.mkdir()
        self.translation = self.ko / "Lecture 1.ko.srt"
        self.korean = [line(7, "몇 개인가요?", 2), line(19, "단 두 개입니다.", 9)]
        write_srt(self.korean, self.translation)

    def test_import_skips_translation_and_waits_for_review(self):
        self.cli("init", self.file, "--no-terms", "--model", "agent")
        self.assertEqual(self.cli("next")["stage"], "translate")
        original = self.counts()
        dry = self.cli("import-srt", self.ko, "--dry-run")
        self.assertEqual((dry["packets"], dry["cues"]), (1, 2))
        self.assertEqual(original, self.counts())
        self.assertEqual(self.cli("import-srt", self.ko)["need_alignment"], 0)
        task = self.cli("next")
        self.assertEqual(task["stage"], "review")
        self.assertEqual(task["input"]["draft"], self.draft)
        self.assertEqual(self.cli("queue", "--against", self.translation)["total"], 0)
        self.assertEqual(self.cli("status")["states"], {"draft": 1})
        with self.assertRaisesRegex(ValueError, "still draft"):
            self.cli("publish")
        self.cli("submit", task["agents"][0]["task"], "-", data=self.clean)
        self.assertEqual(self.cli("next")["action"], "publish")
        before = self.counts()
        self.assertEqual(self.cli("import-srt", self.translation)["existing"], 1)
        self.assertEqual(before, self.counts())
        write_srt([line(7, "바뀐 번역", 2), self.korean[1]], self.translation)
        with self.assertRaisesRegex(ValueError, "Cannot replace"):
            self.cli("import-srt", self.translation)
        self.assertEqual(before, self.counts())
        self.provider.request.assert_not_called()

    def test_only_term_choices_requested_for_supplied_translation(self):
        write_srt([line(7, "The bias term.", 2), self.en[1]], self.file)
        write_srt([line(7, "바이어스 항입니다.", 2), self.korean[1]], self.translation)
        self.cli("init", self.src, "--model", "agent")
        ticket = self.cli("next")["agents"][0]["task"]
        result = self.cli("import-srt", self.ko)
        self.assertEqual(result["need_alignment"], 1)
        self.assertTrue(self.inspect()["awaiting_alignment"])
        self.assertEqual(self.inspect()["context"][0]["ko"], "바이어스 항입니다.")
        self.assertEqual(self.cli("queue", "--against", self.ko)["total"], 0)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.cli("submit", ticket, "-", data=self.draft)
        step = self.cli("next", "--draft-only")
        self.assertEqual(step["stage"], "align")
        self.assertEqual(list(step["schema"]["properties"]), ["terms"])
        self.assertEqual(step["input"]["translation"][0]["ko"], "바이어스 항입니다.")
        send = ("submit", step["agents"][0]["task"], "-")
        with self.assertRaisesRegex(ValueError, "occurrence"):
            self.cli(*send, data={"terms": []})
        self.cli(
            *send,
            data={
                "terms": [
                    {
                        "id": "7.4",
                        "sense": "additive",
                        "target": 7,
                        "form": "바이어스",
                        "evidence": "bias",
                    },
                ]
            },
        )
        r = self.cli("next")
        self.assertEqual(r["stage"], "review")
        self.assertEqual(r["input"]["draft"]["cues"], step["input"]["translation"])
        self.assertEqual(self.inspect()["terms"][0]["concept"], "bias.additive")
        self.assertEqual(self.counts()[0], 0)

    def test_import_checks_all_files_before_writing(self):
        self.file.with_name("Lecture 2.srt").write_bytes(self.file.read_bytes())
        self.init("--model", "agent")
        original = self.counts()
        wrong = self.ko / "Lecture 2.ko.srt"
        for sample in (
            [self.korean[0]],
            [line(8, "첫째", 2), self.korean[1]],
            [line(7, "첫째", 3), self.korean[1]],
        ):
            write_srt(sample, wrong)
            with self.assertRaises(ValueError):
                self.cli("import-srt", self.ko)
            self.assertEqual(original, self.counts())
        self.assertEqual(self.cli("status")["states"], {"pending": 2})

    def test_import_refuses_provider_draft_and_original_file(self):
        self.init()
        with self.assertRaisesRegex(ValueError, "agent"):
            self.cli("import-srt", self.ko)
        self.init("--model", "agent")
        with self.assertRaisesRegex(ValueError, "Korean draft"):
            self.cli("import-srt", self.file)

    def test_unknown_term_can_be_resolved_without_dropping_unrelated_issues(self):
        write_srt([line(7, "The bias term.", 2), self.en[1]], self.file)
        write_srt([line(7, "바이어스 항입니다.", 2), self.korean[1]], self.translation)
        self.cli("init", self.src, "--model", "agent", "--repairs", 0)
        self.cli("import-srt", self.ko)
        unknown = {"id": "7.4", "sense": "?", "target": 7, "form": "바이어스", "evidence": "bias"}
        check = self.cli(
            "submit",
            self.cli("next")["agents"][0]["task"],
            "-",
            "--dry-run",
            data={"terms": [unknown]},
        )
        self.assertEqual(check["validation"][0]["kind"], "source")
        self.cli("submit", self.cli("next")["agents"][0]["task"], "-", data={"terms": [unknown]})
        self.cli(
            "submit",
            self.cli("next")["agents"][0]["task"],
            "-",
            data={**self.clean, "issues": [issue(19, "source")]},
        )
        item = {**self.inspect()["resolution"], "reason": "checked the equation"}
        with self.assertRaisesRegex(ValueError, "unknown_sense"):
            self.cli("resolve", "-", data=item)
        item["terms"] = [{**unknown, "sense": "additive"}]
        outcome = self.cli("resolve", "-", data=item)
        self.assertEqual(outcome["decisions"][0]["remaining_ids"], [19])
        self.assertEqual(self.inspect()["terms"][0]["concept"], "bias.additive")
        self.assertEqual(self.cli("next")["cue"], 19)
