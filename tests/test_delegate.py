"""Unit tests for delegate.py routing, .env loading, model/effort tiers, and prompt engineering."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DEFAULT_LIMITS, load_dotenv
from db import UsageDB
import delegate
from delegate import (
    _compose_worker_prompt,
    build_agy_cmd,
    build_codex_cmd,
    build_codex_resume_cmd,
    choose_worker,
    ensure_project_plans,
    find_agy_bin,
    find_codex_bin,
    norm_steer_cwd,
    register_steer_agent,
    resolve_worker_model_and_effort,
    run_delegated_task,
)

STEER_INBOX_SCRIPT = Path.home() / ".claude" / "hooks" / "steer-inbox.mjs"


class TestDelegate(unittest.TestCase):
    def test_load_dotenv_parsing_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# Comment line\n"
                "TEST_PORTABLE_A=hello_world\n"
                'TEST_PORTABLE_B="quoted value"\n'
                "TEST_PORTABLE_EMPTY=\n",
                encoding="utf-8",
            )
            os.environ["TEST_PORTABLE_A"] = "preexisting"
            os.environ.pop("TEST_PORTABLE_B", None)
            try:
                parsed = load_dotenv(env_file)
                self.assertEqual(parsed["TEST_PORTABLE_A"], "hello_world")
                self.assertEqual(parsed["TEST_PORTABLE_B"], "quoted value")
                # Existing non-empty env var takes precedence
                self.assertEqual(os.environ["TEST_PORTABLE_A"], "preexisting")
                self.assertEqual(os.environ["TEST_PORTABLE_B"], "quoted value")
            finally:
                os.environ.pop("TEST_PORTABLE_A", None)
                os.environ.pop("TEST_PORTABLE_B", None)
                os.environ.pop("TEST_PORTABLE_EMPTY", None)

    def test_binary_discovery_on_machine(self) -> None:
        codex = find_codex_bin()
        agy = find_agy_bin()
        self.assertIsNotNone(codex, "Expected bundled VS Code codex.exe on this machine")
        self.assertTrue(Path(codex).exists())
        self.assertIsNotNone(agy, "Expected agy.exe under .gemini/bin on this machine")
        self.assertTrue(Path(agy).exists())

    def test_ensure_project_plans_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "_plans"
            paths = ensure_project_plans("ai-tutor-god", plans_root=root)
            self.assertTrue(paths["project_dir"].is_dir())
            self.assertTrue(paths["plans"].is_dir())
            self.assertTrue(paths["done"].is_dir())
            self.assertTrue(paths["handoff"].is_file())
            txt = paths["handoff"].read_text(encoding="utf-8")
            self.assertIn("ai-tutor-god Handoff", txt)

    def test_resolve_worker_model_and_effort_tiers(self) -> None:
        m_cs, e_cs = resolve_worker_model_and_effort("codex", tier="standard")
        self.assertEqual(m_cs, "gpt-6.2-sol")
        self.assertEqual(e_cs, "medium")

        m_cd, e_cd = resolve_worker_model_and_effort("codex", tier="deep", effort="high")
        self.assertEqual(m_cd, "gpt-6.2-astra")
        self.assertEqual(e_cd, "high")

        m_gs, e_gs = resolve_worker_model_and_effort("gemini", tier="standard")
        self.assertEqual(m_gs, "gemini-4-hydrogen-medium")
        self.assertEqual(e_gs, "medium")

        m_gd, e_gd = resolve_worker_model_and_effort("gemini", tier="deep", effort="high")
        self.assertEqual(m_gd, "gemini-4-neon-high")
        self.assertEqual(e_gd, "high")

        with patch.dict(os.environ, {"DELEGATE_CLAUDE_MODEL": "sonnet", "DELEGATE_CLAUDE_EFFORT": "low"}):
            self.assertEqual(resolve_worker_model_and_effort("claude"), ("sonnet", "low"))
            self.assertEqual(
                resolve_worker_model_and_effort("claude", model="opus", effort="high"),
                ("opus", "high"),
            )

    def test_choose_worker_by_usage_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            now = int(time.time())
            db.upsert_events(
                [
                    {
                        "event_id": "cl1",
                        "provider": "claude_code",
                        "session_id": "s",
                        "timestamp": now - 600,
                        "model": "claude-opus-5-5",
                        "input_tokens": 9_000_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 9_000_000,
                        "source_file": "c.jsonl",
                    },
                    {
                        "event_id": "ag1",
                        "provider": "antigravity_gemini",
                        "session_id": "s",
                        "timestamp": now - 600,
                        "model": "gemini-4-neon-high",
                        "input_tokens": 4_000_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 4_000_000,
                        "source_file": "a.jsonl",
                    },
                ]
            )
            db.upsert_rate_limit(
                {
                    "provider": "codex",
                    "captured_at": now - 60,
                    "plan_type": "plus",
                    "primary_used_pct": 10.0,
                    "primary_window_min": 300,
                    "primary_resets_at": now + 14400,
                    "secondary_used_pct": 10.0,
                    "secondary_window_min": 10080,
                    "secondary_resets_at": now + 500000,
                    "credits_balance": None,
                    "credits_unlimited": False,
                }
            )
            cfg = {
                "limits": {
                    "claude_code": {"5h": 10_000_000, "7d": 50_000_000},
                    "antigravity_gemini": {"5h": 10_000_000, "7d": 50_000_000},
                    "antigravity_partner": DEFAULT_LIMITS["antigravity_partner"],
                },
                "reset_anchors": {},
            }

            with patch.object(delegate, "find_claude_bin", return_value="claude.exe"):
                res = choose_worker(db, cfg, do_sync=False, codex_bin="codex.exe", agy_bin="agy.exe")
            self.assertEqual(res["binaries"]["claude"], "claude.exe")
            self.assertTrue(res["offload_recommended"])
            self.assertEqual(res["recommended_worker"], "codex")

            db.upsert_rate_limit(
                {
                    "provider": "codex",
                    "captured_at": now - 10,
                    "plan_type": "plus",
                    "primary_used_pct": 95.0,
                    "primary_window_min": 300,
                    "primary_resets_at": now + 14400,
                    "secondary_used_pct": 90.0,
                    "secondary_window_min": 10080,
                    "secondary_resets_at": now + 500000,
                    "credits_balance": None,
                    "credits_unlimited": False,
                }
            )
            res2 = choose_worker(db, cfg, do_sync=False, codex_bin="codex.exe", agy_bin="agy.exe")
            self.assertEqual(res2["recommended_worker"], "gemini")

    def test_command_builders_and_prompt_engineering(self) -> None:
        plans = Path("C:\\plans")
        c_write = build_codex_cmd(
            "C:\\codex.exe",
            "C:\\repo",
            Path("C:\\tmp\\out.txt"),
            mode="write",
            model="gpt-6.2-sol",
            effort="medium",
            plans_root=plans,
        )
        self.assertIn("workspace-write", c_write)
        self.assertIn("-m", c_write)
        self.assertIn('model_reasoning_effort="medium"', c_write)
        self.assertEqual(c_write[-1], "-")

        c_rev = build_codex_cmd(
            "C:\\codex.exe",
            "C:\\repo",
            Path("C:\\tmp\\out.txt"),
            mode="review",
            effort="high",
            plans_root=plans,
        )
        self.assertIn("read-only", c_rev)
        self.assertIn('model_reasoning_effort="high"', c_rev)

        a_write = build_agy_cmd(
            "C:\\agy.exe",
            Path("C:\\plans\\p\\.last_brief.md"),
            mode="write",
            model="gemini-4-neon-medium",
            effort="medium",
            plans_root=plans,
        )
        self.assertIn("--print", a_write)
        self.assertIn("auto", a_write)
        self.assertIn("--model", a_write)
        self.assertIn("--effort", a_write)

        a_rev = build_agy_cmd(
            "C:\\agy.exe",
            Path("C:\\plans\\p\\.last_brief.md"),
            mode="review",
            effort="low",
            plans_root=plans,
        )
        self.assertIn("plan", a_rev)

        p_write = _compose_worker_prompt(
            task="Add widget",
            cwd="C:\\repo",
            handoff_path=Path("C:\\plans\\p\\HANDOFF.md"),
            plan_path=None,
            mode="write",
            worker="codex",
            model="gpt-6.2-astra",
            effort="medium",
            tier="deep",
        )
        self.assertIn("principal software engineer", p_write)
        self.assertIn("Subagents & Parallelism", p_write)
        self.assertIn("Verification", p_write)
        self.assertIn("HANDOFF.md", p_write)

        p_rev = _compose_worker_prompt(
            task="Review auth",
            cwd="C:\\repo",
            handoff_path=Path("C:\\plans\\p\\HANDOFF.md"),
            plan_path="C:\\plans\\p\\plans\\01.md",
            mode="review",
            worker="gemini",
            model="gemini-4-hydrogen-medium",
            effort="medium",
            tier="standard",
        )
        self.assertIn("do NOT modify any source files", p_rev)
        self.assertIn("file:line", p_rev)

    def test_steer_cwd_normalization_parity_with_node(self) -> None:
        self.assertTrue(STEER_INBOX_SCRIPT.exists(), f"Missing {STEER_INBOX_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            env = os.environ.copy()
            env["STEER_INBOX_DIR"] = str(inbox)
            sample_win = str(Path(tmp) / "MyRepo") + "\\"
            msys_path = "/c/Users/iF3LL/Documents/code grind/vibe/ai-usage-tracker/"

            for idx, raw_cwd in enumerate((sample_win, msys_path)):
                res = subprocess.run(
                    ["node", str(STEER_INBOX_SCRIPT), "send", "--cwd", raw_cwd, f"msg-{idx}"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(res.returncode, 0)

            msgs = sorted((inbox / "messages").glob("*.json"))
            self.assertEqual(len(msgs), 2)
            node_cwds = [json.loads(p.read_text(encoding="utf-8"))["cwd"] for p in msgs]
            self.assertEqual(node_cwds[0], norm_steer_cwd(sample_win))
            self.assertEqual(node_cwds[1], norm_steer_cwd(msys_path))

    def test_command_builders_with_images_resume_and_agy_steer_tag(self) -> None:
        plans = Path("C:\\plans")
        c_img = build_codex_cmd(
            "C:\\codex.exe",
            "C:\\repo",
            Path("C:\\tmp\\out.txt"),
            mode="write",
            model="gpt-6.2-sol",
            effort="medium",
            plans_root=plans,
            images=["C:\\imgs\\shot.png"],
            extra_dirs=["C:\\imgs", "C:\\repo"],
        )
        self.assertIn("-i", c_img)
        self.assertLess(c_img.index("-i"), c_img.index("-o"))
        self.assertEqual(c_img.count("--add-dir"), 2)  # plans + C:\imgs (C:\repo excluded)
        self.assertEqual(c_img[-1], "-")

        c_res = build_codex_resume_cmd(
            "C:\\codex.exe",
            "11111111-2222-3333-4444-555555555555",
            Path("C:\\tmp\\out.txt"),
            model="gpt-6.2-sol",
            effort="high",
            images=["C:\\imgs\\shot.png"],
        )
        self.assertEqual(c_res[1:3], ["exec", "resume"])
        self.assertNotIn("-C", c_res)
        self.assertNotIn("--add-dir", c_res)
        self.assertNotIn("-s", c_res)
        self.assertLess(c_res.index("-i"), c_res.index("-o"))
        self.assertEqual(c_res[-2:], ["11111111-2222-3333-4444-555555555555", "-"])

        a_cmd = build_agy_cmd(
            "C:\\agy.exe",
            Path("C:\\plans\\p\\.last_brief.md"),
            mode="write",
            model="gemini-4-neon-medium",
            effort="medium",
            plans_root=plans,
            agent_id="gemini-42-ab12",
            conversation_id="conv-xyz",
            extra_dirs=["C:\\imgs"],
        )
        print_idx = a_cmd.index("--print")
        self.assertIn("[steer:gemini-42-ab12]", a_cmd[print_idx + 1])
        self.assertIn("--conversation", a_cmd)
        self.assertIn("conv-xyz", a_cmd)
        self.assertIn("C:\\imgs", a_cmd)

    def test_claude_worker_resumes_queued_followup(self) -> None:
        session_id = "11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            agent_id = "claude-test"
            handoff = root / "HANDOFF.md"
            worker_script = root / "fake_claude.py"
            worker_script.write_text(
                "import json, os, sys\n"
                "assert 'CLAUDECODE' not in os.environ\n"
                "assert sys.argv[sys.argv.index('--permission-mode') + 1] == 'plan'\n"
                f"session_id = {session_id!r}\n"
                "prompt = sys.stdin.read()\n"
                "if '--resume' in sys.argv:\n"
                "    assert sys.argv[sys.argv.index('--resume') + 1] == session_id\n"
                "    assert 'Run final check' in prompt\n"
                "    result = 'Follow-up complete'\n"
                "else:\n"
                "    assert 'Initial review' in prompt\n"
                "    result = 'Review complete'\n"
                "print(json.dumps(dict(type='system', subtype='init', session_id=session_id)))\n"
                "print(json.dumps(dict(type='result', result=result, session_id=session_id)))\n",
                encoding="utf-8",
            )
            messages = inbox / "messages"
            messages.mkdir(parents=True)
            (messages / "queue.json").write_text(json.dumps({
                "id": "queue", "agent_id": agent_id, "mode": "queue", "text": "Run final check",
            }), encoding="utf-8")

            build_command = delegate.build_claude_cmd

            def fake_claude_cmd(**kwargs):
                cmd = build_command(**kwargs)
                return [cmd[0], str(worker_script), *cmd[1:]]

            with (
                patch.object(delegate, "build_claude_cmd", side_effect=fake_claude_cmd),
                patch.dict(os.environ, {"CLAUDECODE": "1"}),
            ):
                result = run_delegated_task(
                    worker="claude", binary=sys.executable, cwd_path=root, handoff_path=handoff,
                    brief_path=root / ".last_brief.md", task="Initial review", mode="review",
                    inbox_dir=inbox, agent_id=agent_id, native_hooks=False, poll_interval=0.05,
                )

            self.assertEqual(result["rc"], 0, result["output_text"])
            self.assertEqual(result["passes"], 2)
            self.assertEqual(result["output_text"], "Follow-up complete")

    def test_run_delegated_task_registers_and_handles_post_run_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            repo = root / "repo"
            repo.mkdir()
            handoff = root / "HANDOFF.md"
            handoff.write_text("# Handoff\n", encoding="utf-8")
            brief = root / ".last_brief.md"

            worker_script = root / "fake_worker.py"
            state_file = root / "worker_state.json"
            worker_script.write_text(
                "import json, os, pathlib, subprocess, sys\n"
                "prompt = sys.stdin.read()\n"
                "state_path = pathlib.Path(sys.argv[1])\n"
                "steer_js = sys.argv[2]\n"
                "out_path = pathlib.Path(sys.argv[3])\n"
                "pass_num = 1 if not state_path.exists() else json.loads(state_path.read_text())['pass'] + 1\n"
                "list_out = subprocess.check_output(['node', steer_js, 'list'], text=True)\n"
                "state_path.write_text(json.dumps({'pass': pass_num, 'list': list_out, 'prompt': prompt}))\n"
                "if pass_num == 1:\n"
                "    subprocess.check_call(['node', steer_js, 'send', '--queue', 'Run final check'])\n"
                "    out_path.write_text('Pass 1 complete', encoding='utf-8')\n"
                "else:\n"
                "    out_path.write_text('Pass 2 complete', encoding='utf-8')\n",
                encoding="utf-8",
            )

            def fake_codex_cmd(codex_bin, cwd, last_msg_path, **kwargs):
                return [sys.executable, str(worker_script), str(state_file), str(STEER_INBOX_SCRIPT), str(last_msg_path)]

            with patch.object(delegate, "build_codex_cmd", side_effect=fake_codex_cmd):
                res = run_delegated_task(
                    worker="codex",
                    binary=sys.executable,
                    cwd_path=repo,
                    handoff_path=handoff,
                    brief_path=brief,
                    task="Initial task",
                    inbox_dir=inbox,
                    agent_id="codex-test-01",
                    native_hooks=False,
                    poll_interval=0.05,
                )

            self.assertEqual(res["rc"], 0)
            self.assertEqual(res["passes"], 2)
            self.assertEqual(res["continuations"], 1)
            self.assertEqual(res["output_text"], "Pass 2 complete")
            state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("codex-test-01", state["list"])
            self.assertIn("Run final check", state["prompt"])
            self.assertFalse((inbox / "agents" / "codex-test-01.json").exists())
            self.assertEqual(list((inbox / "messages").glob("*.json")), [])
            self.assertEqual(len(list((inbox / "consumed").glob("*.json"))), 1)

    def test_run_delegated_task_mid_run_brake_interrupts_and_forwards_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            repo = root / "repo"
            repo.mkdir()
            img_dir = root / "screens"
            img_dir.mkdir()
            img_file = img_dir / "mockup.png"
            img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
            handoff = root / "HANDOFF.md"
            handoff.write_text("# Handoff\n", encoding="utf-8")
            brief = root / ".last_brief.md"
            started_flag = root / "pass1_started.txt"
            pass2_args_file = root / "pass2_args.json"

            worker_script = root / "brake_worker.py"
            worker_script.write_text(
                "import json, pathlib, sys, time\n"
                "started = pathlib.Path(sys.argv[1])\n"
                "args_out = pathlib.Path(sys.argv[2])\n"
                "last_msg = pathlib.Path(sys.argv[3])\n"
                "prompt = sys.stdin.read()\n"
                "if not started.exists():\n"
                "    started.write_text('1')\n"
                "    time.sleep(30)\n"
                "else:\n"
                "    args_out.write_text(json.dumps({'argv': sys.argv[4:], 'prompt': prompt}))\n"
                "    last_msg.write_text('Braked pass done', encoding='utf-8')\n",
                encoding="utf-8",
            )

            def fake_codex_cmd(codex_bin, cwd, last_msg_path, images=None, extra_dirs=None, **kwargs):
                cmd = [sys.executable, str(worker_script), str(started_flag), str(pass2_args_file), str(last_msg_path)]
                for d in extra_dirs or []:
                    cmd.extend(["--add-dir", d])
                for im in images or []:
                    cmd.extend(["-i", im])
                return cmd

            holder: dict[str, object] = {}

            def runner() -> None:
                with patch.object(delegate, "build_codex_cmd", side_effect=fake_codex_cmd):
                    holder["res"] = run_delegated_task(
                        worker="codex",
                        binary=sys.executable,
                        cwd_path=repo,
                        handoff_path=handoff,
                        brief_path=brief,
                        task="Slow task",
                        inbox_dir=inbox,
                        agent_id="codex-brake-01",
                        native_hooks=False,
                        poll_interval=0.05,
                        timeout=30,
                    )

            t0 = time.monotonic()
            th = threading.Thread(target=runner, daemon=True)
            th.start()

            deadline = time.monotonic() + 5.0
            while not started_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "Pass 1 did not start in time")

            env = os.environ.copy()
            env["STEER_INBOX_DIR"] = str(inbox)
            subprocess.run(
                [
                    "node",
                    str(STEER_INBOX_SCRIPT),
                    "send",
                    "--cwd",
                    str(repo),
                    "--brake",
                    "--image",
                    str(img_file),
                    "Switch to mockup layout",
                ],
                env=env,
                check=True,
                capture_output=True,
            )

            th.join(timeout=10.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(th.is_alive())
            self.assertLess(elapsed, 6.0, "Brake should interrupt long worker quickly")
            res = holder["res"]
            assert isinstance(res, dict)
            self.assertEqual(res["rc"], 0)
            self.assertEqual(res["passes"], 2)
            self.assertEqual(res["output_text"], "Braked pass done")
            p2 = json.loads(pass2_args_file.read_text(encoding="utf-8"))
            self.assertIn("-i", p2["argv"])
            self.assertIn(str(img_file.resolve()), p2["argv"])
            self.assertIn("Switch to mockup layout", p2["prompt"])
            self.assertFalse((inbox / "agents" / "codex-brake-01.json").exists())

    def test_run_delegated_task_native_hook_brake_grace_does_not_kill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            repo = root / "repo"
            repo.mkdir()
            handoff = root / "HANDOFF.md"
            handoff.write_text("# Handoff\n", encoding="utf-8")
            brief = root / ".last_brief.md"

            env = os.environ.copy()
            env["STEER_INBOX_DIR"] = str(inbox)
            subprocess.run(
                ["node", str(STEER_INBOX_SCRIPT), "send", "--cwd", str(repo), "--brake", "Use helper"],
                env=env,
                check=True,
                capture_output=True,
            )

            worker_script = root / "hook_sim_worker.py"
            worker_script.write_text(
                "import json, pathlib, subprocess, sys, time\n"
                "steer_js = sys.argv[1]\n"
                "out_path = pathlib.Path(sys.argv[2])\n"
                "time.sleep(0.15)\n"
                "hook_in = json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'exec_command', 'cwd': sys.argv[3]})\n"
                "subprocess.run(['node', steer_js, 'hook-codex'], input=hook_in, text=True, check=True)\n"
                "time.sleep(0.15)\n"
                "out_path.write_text('Handled natively', encoding='utf-8')\n",
                encoding="utf-8",
            )

            def fake_codex_cmd(codex_bin, cwd, last_msg_path, **kwargs):
                return [sys.executable, str(worker_script), str(STEER_INBOX_SCRIPT), str(last_msg_path), str(repo)]

            with patch.object(delegate, "build_codex_cmd", side_effect=fake_codex_cmd):
                res = run_delegated_task(
                    worker="codex",
                    binary=sys.executable,
                    cwd_path=repo,
                    handoff_path=handoff,
                    brief_path=brief,
                    task="Task",
                    inbox_dir=inbox,
                    agent_id="codex-native-01",
                    native_hooks=True,
                    poll_interval=0.05,
                    brake_grace_sec=3.0,
                )

            self.assertEqual(res["rc"], 0)
            self.assertEqual(res["passes"], 1)
            self.assertEqual(res["output_text"], "Handled natively")

    def test_steer_inbox_hook_codex_and_hook_agy_and_claude_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            repo = root / "repo"
            repo.mkdir()
            base_env = os.environ.copy()
            base_env["STEER_INBOX_DIR"] = str(inbox)
            base_env.pop("STEER_AGENT_ID", None)

            def send_msg(*extra_args: str) -> None:
                subprocess.run(
                    ["node", str(STEER_INBOX_SCRIPT), "send", "--cwd", str(repo), *extra_args],
                    env=base_env,
                    check=True,
                    capture_output=True,
                )

            def run_hook(subcmd: str, payload: dict, agent_id: str | None = None) -> subprocess.CompletedProcess:
                env = base_env.copy()
                if agent_id is not None:
                    env["STEER_AGENT_ID"] = agent_id
                return subprocess.run(
                    ["node", str(STEER_INBOX_SCRIPT), subcmd],
                    input=json.dumps(payload),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )

            # 1. Interactive sessions (no STEER_AGENT_ID and no [steer:...]) must no-op and leave messages untouched.
            send_msg("Pending msg")
            noop_codex = run_hook("hook-codex", {"hook_event_name": "PreToolUse", "tool_name": "exec_command", "cwd": str(repo)})
            self.assertEqual(noop_codex.stdout, "")
            noop_agy = run_hook("hook-agy", {"hookEventName": "PreInvocation", "cwd": str(repo), "lastUserInput": "normal chat"})
            self.assertEqual(noop_agy.stdout, "")
            self.assertEqual(len(list((inbox / "messages").glob("*.json"))), 1)
            subprocess.run(["node", str(STEER_INBOX_SCRIPT), "clear"], env=base_env, check=True, capture_output=True)

            # 2. Codex hooks: PreToolUse brake, PostToolUse steer, Stop queue.
            codex_agent_file = register_steer_agent(inbox, "codex-h1", "codex", repo, native_hooks=True)
            send_msg("--brake", "Stop before editing")
            c_pre = run_hook(
                "hook-codex",
                {"hook_event_name": "PreToolUse", "tool_name": "exec_command", "session_id": "sess-123", "cwd": str(repo)},
                agent_id="codex-h1",
            )
            c_pre_json = json.loads(c_pre.stdout)
            self.assertEqual(c_pre_json["hookSpecificOutput"]["hookEventName"], "PreToolUse")
            self.assertEqual(c_pre_json["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("Stop before editing", c_pre_json["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(json.loads(codex_agent_file.read_text(encoding="utf-8"))["session_id"], "sess-123")

            send_msg("Add unit test")
            c_post = run_hook(
                "hook-codex",
                {"hook_event_name": "PostToolUse", "tool_name": "apply_patch", "session_id": "sess-123", "cwd": str(repo)},
                agent_id="codex-h1",
            )
            c_post_json = json.loads(c_post.stdout)
            self.assertEqual(c_post_json["hookSpecificOutput"]["hookEventName"], "PostToolUse")
            self.assertIn("Add unit test", c_post_json["hookSpecificOutput"]["additionalContext"])

            send_msg("--queue", "Verify git status")
            c_stop = run_hook(
                "hook-codex",
                {"hook_event_name": "Stop", "session_id": "sess-123", "cwd": str(repo)},
                agent_id="codex-h1",
            )
            c_stop_json = json.loads(c_stop.stdout)
            self.assertEqual(c_stop_json["decision"], "block")
            self.assertIn("Verify git status", c_stop_json["reason"])

            # 3. Antigravity hooks: PreToolUse brake (with [steer:...] fallback), PreInvocation steer, Stop queue.
            agy_agent_file = register_steer_agent(inbox, "gemini-h1", "gemini", repo, native_hooks=True)
            a_pre_empty = run_hook(
                "hook-agy",
                {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command"}, "cwd": str(repo), "lastUserInput": "hi [steer:gemini-h1]"},
            )
            self.assertEqual(a_pre_empty.stdout, "")

            send_msg("--brake", "Do not delete config")
            a_pre_deny = run_hook(
                "hook-agy",
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command"},
                    "conversationId": "conv-abc",
                    "cwd": str(repo),
                    "lastUserInput": "Task [steer:gemini-h1]",
                },
            )
            a_pre_json = json.loads(a_pre_deny.stdout)
            self.assertEqual(set(a_pre_json.keys()), {"decision", "reason"})
            self.assertEqual(a_pre_json["decision"], "deny")
            self.assertIn("Do not delete config", a_pre_json["reason"])
            self.assertEqual(json.loads(agy_agent_file.read_text(encoding="utf-8"))["conversation_id"], "conv-abc")

            a_inv_empty = run_hook("hook-agy", {"hookEventName": "PreInvocation", "cwd": str(repo)}, agent_id="gemini-h1")
            self.assertEqual(json.loads(a_inv_empty.stdout), {})

            send_msg("Use camelCase keys")
            a_inv_steer = run_hook("hook-agy", {"hookEventName": "PreInvocation", "cwd": str(repo)}, agent_id="gemini-h1")
            a_inv_json = json.loads(a_inv_steer.stdout)
            self.assertIn("Use camelCase keys", a_inv_json["injectSteps"][0]["systemMessage"]["systemMessage"])

            send_msg("--queue", "Summarize diff")
            a_stop_cont = run_hook(
                "hook-agy",
                {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "cwd": str(repo)},
                agent_id="gemini-h1",
            )
            a_stop_json = json.loads(a_stop_cont.stdout)
            self.assertEqual(a_stop_json["decision"], "continue")
            self.assertIn("Summarize diff", a_stop_json["reason"])

            a_stop_done = run_hook(
                "hook-agy",
                {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "cwd": str(repo)},
                agent_id="gemini-h1",
            )
            self.assertEqual(json.loads(a_stop_done.stdout), {"decision": "stop"})

            # 4. Regression check: Claude Code hook flow still works identically.
            run_hook("hook", {"hook_event_name": "SubagentStart", "agent_id": "claude-sub-1", "agent_type": "Explore", "cwd": str(repo)})
            self.assertTrue((inbox / "agents" / "claude-sub-1.json").exists())
            send_msg("--agent", "claude-sub-1", "--queue", "Check tests too")
            cl_stop = run_hook("hook", {"hook_event_name": "SubagentStop", "agent_id": "claude-sub-1", "cwd": str(repo)})
            self.assertEqual(json.loads(cl_stop.stdout)["decision"], "block")
            run_hook("hook", {"hook_event_name": "SubagentStop", "agent_id": "claude-sub-1", "cwd": str(repo)})
            self.assertFalse((inbox / "agents" / "claude-sub-1.json").exists())


if __name__ == "__main__":
    unittest.main()
