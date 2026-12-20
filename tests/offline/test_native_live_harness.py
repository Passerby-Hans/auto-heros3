"""Pure harness/control/source-identity contracts; never starts native media or a game."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import battle_round_livecheck as runner

sys.path.insert(0, str(ROOT / "platform/audio-protocol/python"))
from make_test_framed import make_packet

spec = importlib.util.spec_from_file_location("native_live_harness", ROOT / "tests/live/test_native_recording_e2e.py")
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def args(self, **overrides):
        return SimpleNamespace(**({"default_path": True, "rollover_seconds": None,
                                  "max_segment_gb": None} | overrides))

    def box(self):
        return h.ControlMailbox(self.out)

    def request(self, rid="one", tool="game_act", **arguments):
        return {"id": rid, "tool": tool, "arguments": arguments or
                {"action": "end_turn", "request_id": "action-one"}}

    def test_default_omits_backend_rollover(self):
        self.assertEqual(h.recording_arguments(self.args()), {})

    def test_size_cap_preserves_default_routing(self):
        self.assertEqual(h.recording_arguments(self.args(max_segment_gb=.02)), {"max_segment_gb": .02})

    def test_explicit_mode_compatibility(self):
        self.assertEqual(h.recording_arguments(self.args(default_path=False)),
                         {"backend": "libobs", "rollover_seconds": 10})

    def test_explicit_time_threshold(self):
        self.assertEqual(h.recording_arguments(self.args(rollover_seconds=900)), {"rollover_seconds": 900})

    def test_uninterrupted_recording_requires_explicit_zero_restarts(self):
        h.require_zero_restarts({"restart_count": 0, "checks_ok": True}, "fake stop")
        for count in (1, 2, -1, None, "0", False):
            with self.assertRaises(RuntimeError):
                h.require_zero_restarts({"restart_count": count, "checks_ok": True,
                    "native_checks_ok": True}, "fake successful recovered stop")
        with self.assertRaises(RuntimeError):
            h.require_zero_restarts({"checks_ok": True}, "missing restart count")

    def test_default_strips_all_audio_overrides(self):
        with patch.dict(os.environ, {"AUTO_HEROS3_AUDIO_DRIVER": "disk", "A3_BAD": "1",
                                    "A3CAPTURE_FILE": "bad", "SDL_AUDIODRIVER": "wasapi",
                                    "SDL_DISKAUDIOFILE": "stale.raw"}):
            env = h.isolated_env(self.out, True)
        self.assertNotIn("AUTO_HEROS3_AUDIO_DRIVER", env)
        self.assertFalse(any(k.startswith(("A3_", "A3CAPTURE_", "SDL_AUDIO", "SDL_DISKAUDIO")) for k in env))
        self.assertEqual(env["AUTO_HEROS3_STATE_DIR"], str(self.out / "state"))

    def test_explicit_env(self):
        self.assertEqual(h.isolated_env(self.out)["AUTO_HEROS3_AUDIO_DRIVER"], "a3capture")

    def test_default_session_omits_display(self):
        parser = argparse.ArgumentParser()
        h.add_display_argument(parser)
        args = parser.parse_args([])
        self.assertEqual(h.session_arguments("map", args.display_index), {"map_name": "map"})

    def test_existing_display_argument(self):
        self.assertEqual(h.session_arguments("map", "2"), {"map_name": "map", "display_index": 2})

    def livecheck(self, *args, opening=1, ending=1, losses=2, recorder_states=(),
                  fail_at=None, reject=None):
        """Run the real CLI against a fake stdio session and isolated bridge files."""
        state = self.out / "state"
        state.mkdir()
        seen = {}
        self.calls = []
        statuses = iter(recorder_states)

        async def call(name, arguments):
            self.calls.append(name)
            seen[name] = arguments
            if name == fail_at:
                raise TimeoutError(name)
            reply = {"ok": name != reject}
            if name == "session_start":
                reply["battle_side"] = opening
            elif name == "recording_status":
                reply["recording"] = next(statuses)
            elif name == "battle_actions":
                reply["targets"] = [{"id": 2}]
            elif name == "battle_round":
                result = {"ts": int(time.time() * 1000), "valid": True, "winner": ending,
                          "my_side": ending, "we_won": True, "outcome": "victory", "result": 0,
                          "result_name": "NORMAL", "attacker_losses": 2, "defender_losses": 0}
                ledger = {"ts": result["ts"], "defender": [],
                          "attacker": [{"creature": 1, "count": losses, "ai_value": 50}]}
                h.write_json(state / "state.json", {"battle_result": result})
                h.write_json(state / "battle_casualties.json", ledger)
                reply.update(outcome="victory", battle_result=result)
            return SimpleNamespace(structuredContent=reply)

        session = SimpleNamespace(initialize=AsyncMock(), call_tool=call)
        with (patch.object(sys, "argv", ["livecheck", *args]), redirect_stdout(io.StringIO()),
              patch.object(runner, "ROOT", self.out), patch.object(runner, "tempfile") as tmp,
              patch.object(runner.psutil, "Process"),
              patch.object(runner, "_validate_recording", return_value={"ok": True}),
              patch.object(runner, "_post_process_check", return_value={"ok": True}),
              patch("mcp.client.stdio.stdio_client", return_value=nullcontext(())),
              patch("mcp.client.session.ClientSession", return_value=nullcontext(session)),
              patch.object(asyncio, "sleep", new=AsyncMock())):
            tmp.mkdtemp.return_value = str(self.out)
            rc = runner.main()
        data = json.loads(next(self.out.glob("var/runs/*/result.json")).read_text(encoding="utf-8"))
        return rc, seen, data

    def test_recording_waits_for_mcp_recording_and_stops_before_session(self):
        rc, _, data = self.livecheck("--record", "--side", "defender",
                                     recorder_states=[False, True, True, False])
        self.assertEqual(rc, 0)
        self.assertTrue(data["recording_active_before_orders"])
        self.assertEqual(self.calls.count("recording_status"), 4)
        self.assertEqual(self.calls[-3:], ["recording_stop", "recording_status", "session_stop"])

    def test_recording_rejection_aborts_before_orders(self):
        rc, seen, data = self.livecheck("--record", "--side", "defender", reject="recording_start")
        self.assertNotEqual(rc, 0)
        self.assertEqual(data["aborted"], "recording_start_failed")
        self.assertNotIn("battle_actions", seen)
        self.assertNotIn("recording_stop", seen)
        self.assertEqual(self.calls[-1], "session_stop")

    def test_lost_recording_during_preroll_aborts_before_orders(self):
        rc, seen, data = self.livecheck("--record", "--side", "defender",
                                       recorder_states=[True, False, False])
        self.assertNotEqual(rc, 0)
        self.assertEqual(data["aborted"], "recording_lost_before_orders")
        self.assertNotIn("battle_round", seen)
        self.assertEqual(self.calls[-3:], ["recording_stop", "recording_status", "session_stop"])

    def test_recording_is_stopped_when_battle_raises(self):
        with self.assertRaisesRegex(TimeoutError, "battle_round"):
            self.livecheck("--record", "--side", "defender", fail_at="battle_round",
                           recorder_states=[True, True, False])
        self.assertEqual(self.calls[-3:], ["recording_stop", "recording_status", "session_stop"])

    def test_failed_stop_fails_even_if_clip_decodes(self):
        rc, _, data = self.livecheck("--record", "--side", "defender", reject="recording_stop",
                                     recorder_states=[True, True, False])
        self.assertTrue(data["recording_validation"]["ok"])
        self.assertNotEqual(rc, 0)

    def test_recording_still_active_after_stop_is_a_failure(self):
        rc, _, _ = self.livecheck("--record", "--side", "defender",
                                  recorder_states=[True, True, True])
        self.assertNotEqual(rc, 0)

    def test_livecheck_offscreen_capture_selection(self):
        env = {}
        self.assertEqual(runner._recording_options(env, None, None), "legacy")
        self.assertEqual(env["AUTO_HEROS3_AUDIO_DRIVER"], "disk")
        self.assertEqual(env["AUTO_HEROS3_LEGACY_GDI_BITMAP"], "dib")
        for display, backend in ((0, None), (None, "libobs")):
            env = {}
            self.assertEqual(runner._recording_options(env, display, backend), "libobs")
            self.assertEqual(env, {})

    def test_livecheck_mirror_defender(self):
        rc, seen, data = self.livecheck("--mirror", "--side", "defender")
        self.assertEqual(rc, 0)
        start = seen["session_start"]
        self.assertEqual(start["player_color"], "blue")
        self.assertNotIn("display_index", start)
        attacker, defender = start["battle_only"]["slots"]
        self.assertEqual(attacker, defender)
        self.assertEqual(data["scenario_sha256"], runner.bs.scenario_digest(start["battle_only"]))
        self.assertEqual(data["settlement_summary"]["enemy_loss_value"], 100)

    def test_livecheck_explicit_scenario_rejects_wrong_opening_before_orders(self):
        path = self.out / "scenario.json"
        scenario = runner.bs.roll_scenario(3)["scenario"]
        path.write_text(json.dumps(scenario), encoding="utf-8-sig")
        with patch.object(runner.bs, "roll_scenario", side_effect=AssertionError):
            rc, seen, data = self.livecheck("--scenario", str(path))
        self.assertNotEqual(rc, 0)
        self.assertEqual(seen["session_start"]["battle_only"], scenario)
        self.assertEqual(seen["session_start"]["player_color"], "red")
        self.assertEqual(data["aborted"], "side_mismatch")
        self.assertEqual(set(seen), {"lease_acquire", "session_start", "session_stop"})

    def test_livecheck_rejects_wrong_terminal_side(self):
        rc, _, data = self.livecheck("--side", "defender", ending=0)
        self.assertNotEqual(rc, 0)
        self.assertIn("settlement_error", data)

    def test_livecheck_rejects_inconsistent_casualties(self):
        rc, _, data = self.livecheck("--side", "defender", losses=1)
        self.assertNotEqual(rc, 0)
        self.assertIn("settlement_error", data)

    def test_livecheck_scenario_and_mirror_are_exclusive(self):
        with (patch.object(sys, "argv", ["livecheck", "--scenario", "saved.json", "--mirror"]),
              patch.object(runner, "run", new=AsyncMock()) as run, redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as caught):
            runner.main()
        self.assertEqual(caught.exception.code, 2)
        run.assert_not_called()

    def test_livecheck_ignores_sidebar_and_compression_noise_on_both_backends(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"test")
        probe = {"video": {"codec_name": "h264", "width": 1920, "height": 1080},
                 "audio": {"codec_name": "aac"}, "duration": "90"}
        manifests = [{"listed": [str(clip.resolve())]}]

        def sample(index, moving):
            # Vary the whole sidebar, a few luma levels across the game and one bright pixel.
            bright = bytes([255 * (index % 2)])
            row = bytes([100 + index % 4]) * 144 + bright * 48
            frame = row * 108
            count = 48 if moving else 1
            return SimpleNamespace(returncode=0, stdout=bright * count + frame[count:])

        for backend in ("libobs", "legacy"):
            for moving in (False, True):
                frames = [sample(i, moving) for i in range(8)]
                with (self.subTest(backend=backend, moving=moving),
                      patch.object(runner, "_ffprobe", return_value=probe),
                      patch.object(runner, "_decode_errors", return_value={"exit": 0, "error_lines": 0}),
                      patch.object(runner, "_validate_manifests", return_value=manifests),
                      patch.object(runner, "_validate_legacy_segments", return_value=manifests),
                      patch.object(runner.subprocess, "run", side_effect=frames) as extract):
                    validation = runner._validate_recording(self.out, backend)
                    self.assertEqual(extract.call_count, 8)
                    self.assertEqual(validation["ok"], moving, validation["problems"])
                    motion = validation["files"][0]["game_motion"]
                    self.assertEqual(motion["status"], "changed" if moving else "frozen")

    def test_livecheck_short_segment_and_missing_frame_are_distinct(self):
        clip = self.out / "clip.mp4"
        empty = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        with patch.object(runner.subprocess, "run", return_value=empty) as extract:
            self.assertEqual(runner._game_motion(clip, 5)["status"], "too_short")
            extract.assert_not_called()
            self.assertEqual(runner._game_motion(clip, 120)["status"], "error")

    def test_action_requires_request_id(self):
        with self.assertRaises(ValueError):
            self.box().validate(self.request(action="end_turn"))

    def test_no_cheats_or_session_control(self):
        box = self.box()
        for i, request in enumerate((self.request(tool="session_stop"), self.request(action="debug_cheat", request_id="x"))):
            request["id"] = str(i)
            with self.assertRaises(ValueError):
                box.validate(request)

    def test_duplicate_control_id_is_not_dispatched(self):
        box = self.box()
        box.validate(self.request())
        with self.assertRaises(ValueError):
            box.validate(self.request())

    def test_duplicate_action_request_id_is_not_dispatched(self):
        box = self.box()
        box.validate(self.request())
        with self.assertRaises(ValueError):
            box.validate(self.request("different"))

    def test_partial_line_waits_without_consuming(self):
        box = self.box()
        line = json.dumps(self.request()).encode()
        box.path.write_bytes(line)
        self.assertIsNone(box.next_request())
        self.assertEqual(box.offset, 0)
        with box.path.open("ab") as f:
            f.write(b"\n")
        self.assertEqual(box.next_request(), self.request())

    def test_unknown_fence_allows_reads(self):
        box = self.box()
        box.apply_result("game_act", {"request_id": "a"}, {"status": "unknown", "action_id": "ledger-a"})
        self.assertEqual(box.validate(self.request(tool="game_status", unused=True))[1], "game_status")
        with self.assertRaises(ValueError):
            box.validate(self.request("two"))

    def test_reconcile_must_match_and_prove_completion(self):
        box = self.box()
        box.apply_result("game_act", {"request_id": "a"}, {"status": "submitted"})
        for rid, status in (("wrong", "completed"), ("a", "submitted")):
            box.apply_result("game_reconcile", {"request_id": rid},
                             {"resolved": True, "result": {"status": status}})
            self.assertIsNotNone(box.fence)
        box.apply_result("game_reconcile", {"request_id": "a"},
                         {"resolved": True, "result": {"status": "completed"}})
        self.assertIsNone(box.fence)

    def test_action_status_must_match_ledger(self):
        box = self.box()
        box.apply_result("game_act", {"request_id": "a"}, {"status": "unknown", "action_id": "ledger-a"})
        box.apply_result("game_action_status", {"action_id": "ledger-a"},
                         {"ok": True, "action": {"status": "rejected"}})
        self.assertIsNone(box.fence)

    def test_screenshot_cannot_escape_run(self):
        with self.assertRaises(ValueError):
            self.box().validate(self.request(tool="game_screenshot", path=str(self.out.parent / "escape.png")))

    def test_call_timeout_fences_without_retry(self):
        box = self.box()
        box.path.write_text(json.dumps(self.request()) + "\n", encoding="utf-8")
        calls = []
        async def call(*a, **kw):
            calls.append(a)
            if a[0] == "lease_acquire":
                return {"ok": True}
            raise TimeoutError("lost response")
        asyncio.run(box.dispatch_one(call))
        asyncio.run(box.dispatch_one(call))
        self.assertEqual([row[0] for row in calls], ["lease_acquire", "game_act"])
        self.assertEqual(box.fence["status"], "unknown")
        rows = [json.loads(line) for line in box.results.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["state"] for row in rows], ["dispatching", "lease_checked", "unknown"])

    def dispatch(self, box, request, call):
        with box.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(request) + "\n")
        asyncio.run(box.dispatch_one(call))

    def ack_fixture(self):
        box = self.box()
        original = {"request_id": "move", "action_id": "ledger-move", "status": "submitted",
                    "bridge_status": "COMPLETED", "accepted": True, "sent": True}
        box.apply_result("game_act", {"request_id": "move"}, original)
        async def call(name, args, **kwargs):
            if name == "battle_assess":
                return {"ok": True, "active_stack": 3, "ours": {"units": 50}}
            if name == "game_reconcile":
                self.assertEqual(args, {"request_id": "move"})
                return {"ok": True, "resolved": True, "result": original}
            raise AssertionError("unexpected call: " + name)
        self.dispatch(box, {"id": "fresh-battle", "tool": "battle_assess", "arguments": {}}, call)
        args = {"request_id": "move", "action_id": "ledger-move", "observation_id": "fresh-battle",
                "observed": "Movement opened battle; active stack 3 and 50 friendly units observed."}
        return box, original, args, call

    def test_known_unsent_does_not_fence(self):
        box = self.box()
        box.apply_result("game_act", {"request_id": "a"},
                         {"ok": False, "sent": False, "error": "no lease"})
        self.assertIsNone(box.fence)
        box.validate(self.request("next", request_id="b", action="end_turn"))

    def test_contradictory_unsent_still_fences(self):
        box = self.box()
        for extra in ({"accepted": True}, {"seq": 14}, {"bridge_status": "COMPLETED"},
                      {"status": "submitted"}):
            box.apply_result("game_act", {"request_id": "a"}, {"sent": False, **extra})
            self.assertIsNotNone(box.fence)

    def test_lease_denied_never_dispatches_mutation(self):
        box = self.box()
        calls = []
        async def call(name, args, **kwargs):
            calls.append((name, args))
            return {"ok": False, "error": "lease_held"}
        self.dispatch(box, self.request(), call)
        self.assertEqual(calls, [("lease_acquire", {"force": False})])
        self.assertIsNone(box.fence)
        result = json.loads(box.results.read_text(encoding="utf-8").splitlines()[-1])["result"]
        self.assertIs(result["sent"], False)

    def test_lease_timeout_is_known_unsent(self):
        box = self.box()
        async def call(name, args, **kwargs):
            self.assertEqual(name, "lease_acquire")
            raise TimeoutError("lease response lost; game_act was not called")
        self.dispatch(box, self.request(), call)
        self.assertIsNone(box.fence)

    def test_lease_success_precedes_action(self):
        box = self.box()
        calls = []
        async def call(name, args, **kwargs):
            calls.append(name)
            return {"ok": True, "status": "completed"}
        self.dispatch(box, self.request(), call)
        self.assertEqual(calls, ["lease_acquire", "game_act"])

    def test_controller_cannot_force_lease_takeover(self):
        box = self.box()
        with self.assertRaises(ValueError):
            box.validate(self.request(tool="lease_acquire", force=True))
        self.assertEqual(box.validate(self.request("lease", tool="lease_acquire", force=False))[2],
                         {"force": False})

    def test_observed_ack_preserves_submitted_and_records_evidence(self):
        box, original, args, call = self.ack_fixture()
        self.assertIsNotNone(box.fence)
        self.dispatch(box, self.request("ack", tool="control_ack_observed", **args), call)
        self.assertIsNone(box.fence)
        self.assertEqual(original["status"], "submitted")
        rows = [json.loads(row) for row in box.results.read_text(encoding="utf-8").splitlines()]
        ack = next(row for row in rows if row["state"] == "acknowledged_after_observation")
        self.assertEqual(ack["original_result"], original)
        self.assertEqual(ack["observation"]["result"]["active_stack"], 3)
        self.assertEqual(ack["result"]["action_status"], "submitted")

    def test_ack_mismatched_identity_rejected_before_reconcile(self):
        box, _, args, _ = self.ack_fixture()
        async def forbidden(*args, **kwargs):
            raise AssertionError("mismatched ack must not query")
        for field in ("request_id", "action_id"):
            with self.assertRaises(ValueError):
                asyncio.run(box.acknowledge_observed({**args, field: "wrong"}, forbidden))
            self.assertIsNotNone(box.fence)

    def test_ack_requires_fresh_observation_and_explicit_description(self):
        box, _, args, call = self.ack_fixture()
        for field, value in (("observation_id", "missing"), ("observed", ""), ("observed", "two\nlines")):
            with self.assertRaises(ValueError):
                asyncio.run(box.acknowledge_observed({**args, field: value}, call))
        box.observations["fresh-battle"]["monotonic"] -= 121
        with self.assertRaises(ValueError):
            asyncio.run(box.acknowledge_observed(args, call))
        self.assertIsNotNone(box.fence)

    def test_ack_rejects_unknown_or_unmatched_reconciliation(self):
        box, original, args, _ = self.ack_fixture()
        for extra in ({"status": "unknown"}, {"bridge_status": "UNKNOWN"}, {"sent": False},
                      {"accepted": False}, {"action_id": "wrong"}, {"request_id": "wrong"}):
            async def call(*pos, **kw):
                return {"ok": True, "resolved": True, "result": {**original, **extra}}
            with self.assertRaises(ValueError):
                asyncio.run(box.acknowledge_observed(args, call))
            self.assertIsNotNone(box.fence)

    def test_ack_failed_durable_write_preserves_fence(self):
        box, _, args, call = self.ack_fixture()
        with patch.object(box, "append", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                asyncio.run(box.acknowledge_observed(args, call))
        self.assertIsNotNone(box.fence)

    def test_ack_reconcile_timeout_preserves_fence(self):
        box, _, args, _ = self.ack_fixture()
        async def call(*pos, **kw):
            raise TimeoutError("reconcile unavailable")
        self.dispatch(box, self.request("ack", tool="control_ack_observed", **args), call)
        self.assertIsNotNone(box.fence)

    def test_observation_before_fence_cannot_ack(self):
        box = self.box()
        async def call(*args, **kwargs):
            return {"ok": True, "active_stack": 3}
        self.dispatch(box, {"id": "before", "tool": "battle_assess", "arguments": {}}, call)
        self.assertFalse(box.observations)
        box.apply_result("game_act", {"request_id": "move"}, {"status": "submitted", "action_id": "a"})
        with self.assertRaises(ValueError):
            asyncio.run(box.acknowledge_observed({"request_id": "move", "action_id": "a",
                "observation_id": "before", "observed": "Old battle observation."}, call))

    def test_size_reason_not_inferred_from_clip_count(self):
        with self.assertRaises(RuntimeError):
            h.rollover_events({"clips": [{}, {}]}, "SIZE")

    def test_explicit_rollover_event(self):
        report = {"output_events": [{"name": "output_rollover", "t_ns": 123,
            "detail": "reason=SIZE; start_pts_usec=0; boundary_pts_usec=10000000; closed_bytes=20000000"}]}
        self.assertEqual(h.rollover_events(report, "SIZE")[0]["closed_bytes"], 20000000)
        with self.assertRaises(RuntimeError):
            h.rollover_events(report, "TIME")

    def source_fixture(self):
        state = self.out / "state"
        state.mkdir()
        source = state / "a3capture.raw"
        source.write_bytes(make_packet(0, 0, 2, bytes(8), 1000000000, 1, 1234))
        Path(str(source) + ".ready").write_text("ready", encoding="utf-8")
        h.write_json(state / "session.json", {"notes": ["audio_sink=a3capture raw=test"]})
        h.write_json(state / "recording.json", {"config": {"audio_framed": str(source), "audio_framed_live": True}})
        return source

    def test_actual_framed_identity(self):
        self.source_fixture()
        self.assertEqual(h.framed_identity(self.out)["first_header"]["capture_id"], 1234)

    def test_corrupt_payload_is_not_accepted(self):
        path = self.source_fixture()
        path.write_bytes(path.read_bytes()[:-1] + b"x")
        with self.assertRaises(RuntimeError):
            h.framed_identity(self.out)

    def test_missing_ready_is_not_raw_fallback(self):
        path = self.source_fixture()
        Path(str(path) + ".ready").unlink()
        with self.assertRaises(RuntimeError):
            h.framed_identity(self.out)


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(HarnessTests))
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures}/{result.testsRun} checks passed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
