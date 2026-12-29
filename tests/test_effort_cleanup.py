"""Tests for thinking-level effort selection, daemon cleanup, and Python fallback."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from agy_at_home import bridge, commands, config, runner


class _MenuBrowser:
    """State-machine fake Browser modeling nested mode/thinking menus and Escape."""

    def __init__(
        self,
        *,
        mode: str = "Neon",
        has_thinking: bool = True,
        levels: tuple[str, ...] = ("Low", "Medium", "High"),
        selected_level: str = "Low",
        submenu_delay_polls: int = 0,
        submenu_trigger_label: str = "Thinking level",
        show_upgrade_on_level: str | None = None,
        picker_visible: bool = True,
        drop_suffix_after_pick: bool = False,
    ) -> None:
        self.mode = mode
        self.has_thinking = has_thinking
        self.levels = levels
        self.selected_level = selected_level
        self.submenu_delay_polls = submenu_delay_polls
        self.submenu_trigger_label = submenu_trigger_label
        self.show_upgrade_on_level = show_upgrade_on_level
        self.picker_visible = picker_visible
        self.drop_suffix_after_pick = drop_suffix_after_pick
        self.menu_open = False
        self.submenu_open = False
        self.submenu_polls = 0
        self.upgrade_open = False
        self.commands: list[tuple[str, ...]] = []

    def _snapshot(self) -> str:
        if not self.picker_visible:
            return 'textbox "Ask Gemini" [ref=e1]'
        lines = [
            f'button "Open mode picker, currently {self.mode}" '
            f'[expanded={str(self.menu_open).lower()}, ref=e10]'
        ]
        if self.upgrade_open:
            lines += [
                'heading "Unlock deeper thinking" [ref=e90]',
                'button "Upgrade" [ref=e91]',
                'button "Not now" [ref=e92]',
            ]
        if self.menu_open:
            lines.append('menuitemradio "Selected Deeper analysis Neon" [checked=true, ref=e11]')
            if self.has_thinking:
                lines.append(
                    f'menuitem "{self.submenu_trigger_label}" '
                    f'[expanded={str(self.submenu_open).lower()}, ref=e12]'
                )
        if self.submenu_open and self.submenu_polls >= self.submenu_delay_polls:
            for idx, lvl in enumerate(self.levels, start=13):
                sel = "Selected " if lvl == self.selected_level else ""
                chk = str(lvl == self.selected_level).lower()
                lines.append(f'menuitemradio "{sel}{lvl} desc" [checked={chk}, ref=e{idx}]')
        return "\n".join(lines)

    def ref(self, pattern: str, tries: int = 10) -> str:
        m = re.search(pattern + r'[^\n]*?\bref=(e\d+)', self._snapshot())
        if not m:
            raise RuntimeError(f"missing ref for {pattern}")
        return "@" + m.group(1)

    def try_ref(self, pattern: str, tries: int = 2, delay: float = 0.5) -> str | None:
        try:
            return self.ref(pattern, tries=tries)
        except RuntimeError:
            return None

    def eval(self, js: str):
        if self.upgrade_open:
            return {"heading": "Unlock deeper thinking", "text": "Upgrade Now Not now"}
        return None

    def run(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        self.commands.append(args)
        if args[:2] == ("snapshot", "-i"):
            if self.submenu_open:
                self.submenu_polls += 1
            return self._snapshot()
        if args[:2] == ("press", "Escape"):
            if self.submenu_open:
                self.submenu_open = False
            elif self.menu_open:
                self.menu_open = False
            elif self.upgrade_open:
                self.upgrade_open = False
            return ""
        if args[0] == "click":
            target = args[1]
            if target == "@e10":
                self.menu_open = not self.menu_open
            elif target == "@e12":
                self.submenu_open = True
                self.submenu_polls = 0
            elif target == "@e92":
                self.upgrade_open = False
            elif target.startswith("@e"):
                idx = int(target[2:]) - 13
                if 0 <= idx < len(self.levels):
                    lvl = self.levels[idx]
                    self.submenu_open = False
                    self.menu_open = False
                    if self.show_upgrade_on_level and lvl.lower() == self.show_upgrade_on_level.lower():
                        self.upgrade_open = True
                    else:
                        self.selected_level = lvl
                        if not self.drop_suffix_after_pick:
                            self.mode = f"Neon {lvl}"
            return ""
        return ""


class TestThinkingSuffixAndModeMatch(unittest.TestCase):
    def test_strip_thinking_level(self) -> None:
        self.assertEqual(bridge._strip_thinking_level("Neon Low"), "Neon")
        self.assertEqual(bridge._strip_thinking_level("Neon Medium"), "Neon")
        self.assertEqual(bridge._strip_thinking_level("Neon HIGH"), "Neon")
        self.assertEqual(bridge._strip_thinking_level("Deeper analysis medium"), "Deeper analysis")
        self.assertEqual(bridge._strip_thinking_level("Neon"), "Neon")
        self.assertEqual(bridge._strip_thinking_level("Auto"), "Auto")
        self.assertEqual(bridge._strip_thinking_level(""), "")

    def test_mode_matches_with_thinking_suffix_and_codenames(self) -> None:
        self.assertTrue(bridge._mode_matches("Neon Low", "Deeper analysis"))
        self.assertTrue(bridge._mode_matches("Neon Medium", "Deeper analysis"))
        self.assertTrue(bridge._mode_matches("Neon High", "Deeper analysis"))
        self.assertTrue(bridge._mode_matches("Gemini Neon Medium", "Deeper analysis"))
        self.assertTrue(bridge._mode_matches("Deeper analysis", "Deeper analysis"))
        self.assertTrue(bridge._mode_matches("Helium High", "Everyday help"))
        self.assertTrue(bridge._mode_matches("Carbon Medium", "Code & complex work"))
        self.assertTrue(bridge._mode_matches("Code and complex work", "Code & complex work", alias="Carbon"))
        self.assertTrue(bridge._mode_matches("Auto", "Auto"))
        self.assertFalse(bridge._mode_matches("Auto", "Deeper analysis"))
        self.assertFalse(bridge._mode_matches("Neon Medium", "Everyday help"))
        self.assertFalse(bridge._mode_matches("", "Deeper analysis"))

    def test_warn_if_mode_switched_ignores_thinking_suffix_only_change(self) -> None:
        logs: list[str] = []
        old_picked = bridge._PICKED_LABEL
        try:
            bridge._PICKED_LABEL = "Neon Medium"
            br_same = _MenuBrowser(mode="Neon")
            with mock.patch.object(bridge, "log", side_effect=logs.append):
                bridge._warn_if_mode_switched(br_same, "deep")
            self.assertEqual(logs, [])

            br_switched = _MenuBrowser(mode="Auto")
            with mock.patch.object(bridge, "log", side_effect=logs.append):
                bridge._warn_if_mode_switched(br_switched, "deep")
            self.assertEqual(len(logs), 1)
            self.assertIn("Auto", logs[0])
        finally:
            bridge._PICKED_LABEL = old_picked


class TestSelectAndProbeThinkingLevel(unittest.TestCase):
    def test_select_medium_from_low_closes_menus(self) -> None:
        br = _MenuBrowser(selected_level="Low")
        self.assertEqual(bridge._select_thinking_level(br, "medium"), "Medium")
        self.assertEqual(br.selected_level, "Medium")
        self.assertFalse(br.menu_open)
        self.assertFalse(br.submenu_open)

    def test_select_when_button_omits_suffix_still_succeeds(self) -> None:
        br = _MenuBrowser(selected_level="Low", drop_suffix_after_pick=True)
        self.assertEqual(bridge._select_thinking_level(br, "high"), "High")
        self.assertEqual(br.selected_level, "High")
        self.assertFalse(br.menu_open)

    def test_already_selected_closes_both_nested_menus(self) -> None:
        br = _MenuBrowser(selected_level="High")
        self.assertEqual(bridge._select_thinking_level(br, "high"), "High")
        self.assertNotIn(("click", "@e15"), br.commands)
        self.assertFalse(br.submenu_open)
        self.assertFalse(br.menu_open)
        self.assertGreaterEqual(br.commands.count(("press", "Escape")), 2)

    def test_submenu_missing_closes_parent_menu(self) -> None:
        br = _MenuBrowser(mode="Auto", has_thinking=False)
        self.assertIsNone(bridge._select_thinking_level(br, "high"))
        self.assertFalse(br.menu_open)

    def test_submenu_with_suffix_in_accessible_name(self) -> None:
        br = _MenuBrowser(submenu_trigger_label="Thinking level, Low", selected_level="Low")
        self.assertEqual(bridge._select_thinking_level(br, "high"), "High")
        self.assertFalse(br.menu_open)

    def test_submenu_slow_load_succeeds(self) -> None:
        br = _MenuBrowser(submenu_delay_polls=2, selected_level="Low")
        self.assertEqual(bridge._select_thinking_level(br, "medium"), "Medium")

    def test_submenu_never_loads_returns_none_and_closes_menus(self) -> None:
        br = _MenuBrowser(submenu_delay_polls=10)
        self.assertIsNone(bridge._select_thinking_level(br, "medium"))
        self.assertFalse(br.submenu_open)
        self.assertFalse(br.menu_open)

    def test_upgrade_modal_raises_plan_error_and_dismisses(self) -> None:
        br = _MenuBrowser(selected_level="Low", show_upgrade_on_level="High")
        with self.assertRaises(bridge.PlanError):
            bridge._select_thinking_level(br, "high")
        self.assertFalse(br.upgrade_open)
        self.assertFalse(br.menu_open)

    def test_invalid_effort_raises_plan_error(self) -> None:
        br = _MenuBrowser()
        with self.assertRaises(bridge.PlanError):
            bridge._select_thinking_level(br, "ultra")

    def test_missing_picker_returns_none(self) -> None:
        br = _MenuBrowser(picker_visible=False)
        self.assertIsNone(bridge._select_thinking_level(br, "low"))

    def test_probe_thinking_levels_closes_nested_menus(self) -> None:
        br = _MenuBrowser(levels=("Low", "Medium"))
        self.assertEqual(bridge._probe_thinking_levels(br), ["low", "medium"])
        self.assertFalse(br.submenu_open)
        self.assertFalse(br.menu_open)

        br_none = _MenuBrowser(has_thinking=False)
        self.assertEqual(bridge._probe_thinking_levels(br_none), [])
        self.assertFalse(br_none.menu_open)

    def test_default_effort_ignores_invalid_env_value(self) -> None:
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_EFFORT": "ultra"}):
            self.assertIsNone(bridge._default_effort())
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_EFFORT": " HIGH "}):
            self.assertEqual(bridge._default_effort(), "high")


class TestDaemonCleanup(unittest.TestCase):
    def test_browser_close_daemon_runs_close_command(self) -> None:
        br = bridge.Browser(session="agyh-deadbeef")
        br.ardia = False
        with mock.patch.object(bridge.subprocess, "run") as mrun:
            mrun.return_value = subprocess.CompletedProcess([], 0, "", "")
            br.close_daemon()
        mrun.assert_called_once()
        cmd = mrun.call_args[0][0]
        self.assertIn("--session", cmd)
        self.assertIn("agyh-deadbeef", cmd)
        self.assertEqual(cmd[-1], "close")
        self.assertNotIn("--pin-tab", cmd)

    def test_browser_close_daemon_skips_ardia(self) -> None:
        br = bridge.Browser(session="agyh-deadbeef")
        br.ardia = True
        with mock.patch.object(bridge.subprocess, "run") as mrun:
            br.close_daemon()
        mrun.assert_not_called()

    def test_browser_close_daemon_logs_errors(self) -> None:
        br = bridge.Browser(session="agyh-deadbeef")
        br.ardia = False
        logs: list[str] = []
        with mock.patch.object(bridge.subprocess, "run", side_effect=OSError("gone")), \
             mock.patch.object(bridge, "log", side_effect=logs.append):
            br.close_daemon()
        self.assertEqual(len(logs), 1)
        self.assertIn("close_daemon failed", logs[0])

    def test_runner_close_tab_always_stops_daemon_after_cdp_close(self) -> None:
        sess = runner.Session(
            id="agyh-test1234",
            cwd="/tmp/proj",
            chat="https://gemini.google.com/app/abc123def",
        )
        fake_tabs = json.dumps([
            {"id": "T1", "type": "page", "url": "https://gemini.google.com/app/abc123def"}
        ]).encode()

        class _Resp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self) -> bytes:
                return self._data

        class _Opener:
            def open(self, url: str, timeout: int = 3) -> _Resp:
                return _Resp(fake_tabs if url.endswith("/list") else b"ok")

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(runner.config, "child_env", return_value={"AGY_AT_HOME_CDP_PORT": "9555"}), \
             mock.patch.object(runner.config, "ACTIVE_DIR", Path(td) / "active"), \
             mock.patch.object(runner.urllib.request, "build_opener", return_value=_Opener()), \
             mock.patch.object(runner.subprocess, "run") as mrun:
            runner.close_tab(sess)

        self.assertEqual(mrun.call_count, 1)
        cmd = mrun.call_args[0][0]
        self.assertIn("9555", cmd)
        self.assertEqual(cmd[-1], "close")
        self.assertNotIn("--pin-tab", cmd)

    def test_runner_close_tab_partial_cdp_failure_falls_back_to_pinned_tab(self) -> None:
        sess = runner.Session(
            id="agyh-partial",
            cwd="/tmp/proj",
            chat="https://gemini.google.com/app/abc123def",
        )
        fake_tabs = json.dumps([
            {"id": "T1", "type": "page", "url": "https://gemini.google.com/app/abc123def"}
        ]).encode()

        class _Resp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self) -> bytes:
                return self._data

        class _Opener:
            def open(self, url: str, timeout: int = 3) -> _Resp:
                if url.endswith("/list"):
                    return _Resp(fake_tabs)
                raise OSError("close failed")

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(runner.config, "child_env", return_value={}), \
             mock.patch.object(runner.config, "ACTIVE_DIR", Path(td) / "active"), \
             mock.patch.object(runner.urllib.request, "build_opener", return_value=_Opener()), \
             mock.patch.object(runner.subprocess, "run") as mrun:
            runner.close_tab(sess)

        self.assertEqual(mrun.call_count, 2)
        self.assertEqual(mrun.call_args_list[0][0][0][-3:], ["--pin-tab", "tab", "close"])
        self.assertEqual(mrun.call_args_list[1][0][0][-1], "close")

    def test_runner_close_tab_skips_daemon_kill_when_another_turn_shares_cwd(self) -> None:
        sess = runner.Session(id="agyh-shared1", cwd="/tmp/proj", chat=None)
        sess.run_key = "100-agyh-shared1"
        with tempfile.TemporaryDirectory() as td:
            active = Path(td) / "active"
            active.mkdir()
            (active / "200-agyh-shared2").write_text("/tmp/proj")
            with mock.patch.object(runner.config, "child_env", return_value={}), \
                 mock.patch.object(runner.config, "ACTIVE_DIR", active), \
                 mock.patch.object(runner.subprocess, "run") as mrun:
                runner.close_tab(sess)

        self.assertEqual(mrun.call_count, 1)
        self.assertEqual(mrun.call_args_list[0][0][0][-3:], ["--pin-tab", "tab", "close"])

    def test_runner_close_tab_handles_bad_agent_browser_quotes(self) -> None:
        sess = runner.Session(id="agyh-badquote", cwd="/tmp/proj", chat=None)
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(runner.config, "child_env", return_value={"AGY_AT_HOME_AGENT_BROWSER": '"unterminated'}), \
             mock.patch.object(runner.config, "ACTIVE_DIR", Path(td) / "active"), \
             mock.patch.object(runner.subprocess, "run") as mrun:
            runner.close_tab(sess)
        self.assertEqual(mrun.call_count, 2)


class TestEffortConfigAndCLI(unittest.TestCase):
    def test_session_persists_and_validates_effort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sess_dir = Path(td) / "sessions"
            with mock.patch.object(runner.config, "SESS_DIR", sess_dir):
                s = runner.Session(id="agyh-eff123", cwd=td, model="deep", effort="high", started=True)
                s.save()
                self.assertEqual(runner.Session.load("agyh-eff123", td).effort, "high")

                bad_path = sess_dir / "agyh-bad123.json"
                bad_path.write_text(json.dumps({"cwd": td, "model": "deep", "effort": "ultra", "started": True}))
                self.assertIsNone(runner.Session.load("agyh-bad123", td).effort)

    def test_cmd_config_validates_effort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config"
            old_cfg = config.CONFIG
            old_env = os.environ.get("AGY_AT_HOME_EFFORT")
            old_def = config.DEFAULT_EFFORT
            try:
                config.CONFIG = cfg
                os.environ.pop("AGY_AT_HOME_EFFORT", None)
                self.assertEqual(commands.cmd_config(["set", "AGY_AT_HOME_EFFORT", "ultra"]), 2)
                self.assertEqual(commands.cmd_config(["set", "AGY_AT_HOME_EFFORT", "MEDIUM"]), 0)
                self.assertEqual(config.DEFAULT_EFFORT, "medium")
                self.assertEqual(config.current_default_effort(), "medium")
                self.assertEqual(commands.cmd_config(["set", "AGY_AT_HOME_EFFORT", ""]), 0)
                self.assertEqual(config.DEFAULT_EFFORT, "")
                self.assertIsNone(config.current_default_effort())
            finally:
                config.CONFIG = old_cfg
                if old_env is None:
                    os.environ.pop("AGY_AT_HOME_EFFORT", None)
                else:
                    os.environ["AGY_AT_HOME_EFFORT"] = old_env
                config.DEFAULT_EFFORT = old_def

    def test_cli_passes_preserves_and_overrides_effort(self) -> None:
        cli = Path(__file__).resolve().parent.parent / "bin" / "agy-at-home"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proj = tmp / "proj"
            proj.mkdir()
            fake = tmp / "fake-bridge"
            fake.write_text(textwrap.dedent("""\
                #!/bin/bash
                echo "[agy-at-home] args: $*" >&2
                cat > /dev/null
                echo "ok"
            """))
            fake.chmod(0o755)
            browser = tmp / "fake-browser"
            browser.write_text("#!/bin/bash\nexit 0\n")
            browser.chmod(0o755)
            env = dict(
                os.environ,
                AGY_AT_HOME_BRIDGE=str(fake),
                AGY_AT_HOME_ACTIVITY=str(tmp / "activity.jsonl"),
                AGY_AT_HOME_CACHE=str(tmp / "cache"),
                AGY_AT_HOME_AGENT_BROWSER=str(browser),
                AGY_AT_HOME_CDP_PORT="1",
                AGY_AT_HOME_CONFIG=str(tmp / "no-config"),
                AGY_AT_HOME_SERVER_UNIT="agyh-test-no-such-unit",
                AGY_AT_HOME_SERVER_ENV="/nonexistent/agy-at-home-test/server.env",
            )
            r = subprocess.run(
                [str(cli), "ask", "-C", str(proj), "-m", "deep", "-e", "high", "hi"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("--effort high", r.stderr)

            r2 = subprocess.run(
                [str(cli), "ask", "-C", str(proj), "-c", "follow up"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("--effort high", r2.stderr)

            r3 = subprocess.run(
                [str(cli), "ask", "-C", str(proj), "-c", "-e", "low", "override"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("--effort low", r3.stderr)

            r4 = subprocess.run(
                [str(cli), "ask", "-C", str(proj), "-e", "ultra", "hi"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(r4.returncode, 2)

    def test_install_sh_syntax_and_no_gnu_sed_i(self) -> None:
        inst = Path(__file__).resolve().parent.parent / "install.sh"
        r = subprocess.run(["sh", "-n", str(inst)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("sed -i", inst.read_text())


if __name__ == "__main__":
    unittest.main()
