from __future__ import annotations

import curses
import io
import json
import os
import re
import sys
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from visual_test import ANSI, ScreenBuffer  # noqa: E402

from hysmi_top import cli, collect  # noqa: E402
from hysmi_top.ui import MIX_OWNER, HySmiTop, _init_colors, render_overlay  # noqa: E402


class CliAndCollectRemediationTest(unittest.TestCase):
    def test_parse_devices_validation(self) -> None:
        for bad in ("", "   ", "-1", "abc", "5-2", "-1,0", "0,,1", "1-2-3"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cli._parse_devices(bad)
        self.assertEqual(cli._parse_devices("0,2-3,2"), [0, 2, 3])
        huge = cli._parse_devices("0-999999")
        self.assertEqual(len(huge), 256)
        self.assertEqual(huge[0], 0)
        self.assertEqual(huge[-1], 255)

    def test_invalid_devices_cli_exits_nonzero_with_stderr(self) -> None:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli.main(["-d", "foo", "--once"])
        self.assertEqual(rc, 2)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("invalid device", err_buf.getvalue().lower())

        err_buf2 = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_buf2):
            rc2 = cli.main(["-d", "5-2", "--once"])
        self.assertEqual(rc2, 2)
        self.assertIn("invalid device range", err_buf2.getvalue().lower())

    def test_json_without_once_exits_2_with_stderr(self) -> None:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli.main(["--json"])
        self.assertEqual(rc, 2)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("--json requires --once", err_buf.getvalue())

    def test_hysmi_bin_resolved_lazily_per_call(self) -> None:
        with (
            mock.patch.dict(os.environ, {"HYSMI_BIN": "/custom/hy-smi-v2"}, clear=False),
            mock.patch.object(
                collect.subprocess,
                "run",
                return_value=mock.Mock(stdout="No KFD PIDs currently running!"),
            ) as run_mock,
        ):
            self.assertEqual(collect.read_processes(), [])
        self.assertEqual(run_mock.call_args.args[0], ["/custom/hy-smi-v2", "--showpids"])

    def test_multi_gpu_hcu_index_regex_and_read_processes(self) -> None:
        out = (
            "PIDs for KFD processes:\n\n"
            "PID: 24680\n"
            "\tPASID: 1\n"
            "\tHCU Index: ['0', '1']\n"
            "\tVRAM USED(MiB): 2048\n"
        )
        with (
            mock.patch.object(collect.subprocess, "run", return_value=mock.Mock(stdout=out)),
            mock.patch("hysmi_top.collect._proc_name", return_value="torchrun"),
        ):
            procs = collect.read_processes()
        self.assertEqual(len(procs), 1)
        self.assertEqual(procs[0].pid, 24680)
        self.assertEqual(procs[0].device, 0)
        self.assertEqual(procs[0].name, "torchrun")
        self.assertEqual(procs[0].memory, 2048 * 1024**2)

    def test_power1_input_fallback_and_driver_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            drm = tmp / "sys" / "class" / "drm"
            dev = drm / "card1" / "device"
            dev.mkdir(parents=True)
            (dev / "driver").symlink_to(
                "../../../../../bus/pci/drivers/hydcu", target_is_directory=False
            )
            (dev / "gpu_busy_percent").write_text("55")
            (dev / "mem_info_vram_used").write_text(str(4 * 1024**3))
            (dev / "mem_info_vram_total").write_text(str(32 * 1024**3))
            hw = dev / "hwmon" / "hwmon0"
            hw.mkdir(parents=True)
            (hw / "temp1_input").write_text("52000")
            # No power1_average file; only power1_input is present
            (hw / "power1_input").write_text("145000000")
            (hw / "freq1_input").write_text("1200000000")
            (hw / "freq2_input").write_text("1600000000")

            with mock.patch.object(collect, "DRM_DIR", drm):
                cards = collect.discover_devices()
                self.assertEqual(len(cards), 1)
                stats = collect.read_device(0)
                self.assertTrue(stats.ok)
                self.assertAlmostEqual(stats.power_w, 145.0)
                self.assertAlmostEqual(stats.sclk_mhz, 1200.0)

    def test_snapshot_end_to_end_read_processes_bytes_to_mib(self) -> None:
        fake_stats = [
            collect.HcuStats(
                hcu_id=0,
                util_percent=25.0,
                vram_used=1024**3,
                vram_total=32 * 1024**3,
                temp_milli=40000,
                power_uw=100_000_000,
                sclk_hz=1000_000_000,
                mclk_hz=1600_000_000,
            )
        ]
        hy_smi_out = (
            "PIDs for KFD processes:\n\n"
            "PID: 4321\n"
            "\tPASID: 1\n"
            "\tHCU Index: ['1']\n"
            "\tVRAM USED(MiB): 2048\n"
        )
        with (
            mock.patch("hysmi_top.cli.collect_all", return_value=fake_stats),
            mock.patch.object(collect.subprocess, "run", return_value=mock.Mock(stdout=hy_smi_out)),
            mock.patch("hysmi_top.collect._proc_name", return_value="python3"),
        ):
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = cli._snapshot([0], as_json=True, demo=False)
            self.assertEqual(rc, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(len(payload["processes"]), 1)
            proc_obj = payload["processes"][0]
            self.assertEqual(proc_obj["pid"], 4321)
            self.assertEqual(proc_obj["name"], "python3")
            self.assertEqual(proc_obj["device"], 1)
            self.assertEqual(proc_obj["memory_mib"], 2048.0)

            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                rc_txt = cli._snapshot([0], as_json=False, demo=False)
            self.assertEqual(rc_txt, 0)
            txt_out = buf_txt.getvalue()
            self.assertIn("proc 4321: python3 (HCU 1, 2048 MiB)", txt_out)

    def test_snapshot_kfd_fallback_bytes_to_mib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            kfd_proc = Path(tmp_str) / "proc"
            pdir = kfd_proc / "9876"
            pdir.mkdir(parents=True)
            (pdir / "vram_2").write_text(str(1536 * 1024**2))

            fake_stats = [collect.HcuStats(hcu_id=0, vram_total=64 * 1024**3)]
            with (
                mock.patch("hysmi_top.cli.collect_all", return_value=fake_stats),
                mock.patch.object(collect.subprocess, "run", side_effect=OSError("missing hy-smi")),
                mock.patch.object(collect, "KFD_PROC_DIR", kfd_proc),
                mock.patch("hysmi_top.collect._proc_name", return_value="vllm"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli._snapshot([0], as_json=True, demo=False)
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["processes"][0]["memory_mib"], 1536.0)

    def test_demo_snapshot_does_not_touch_curses_ui(self) -> None:
        with mock.patch("hysmi_top.ui.HySmiTop", side_effect=AssertionError("UI must not run")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--demo", "--once", "--json", "-d", "0,6,7"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual([d["hcu_id"] for d in payload["devices"]], [0, 6, 7])
        self.assertEqual(payload["devices"][1]["vram_percent"], 25.0)
        self.assertEqual(payload["devices"][2]["util_percent"], 0.0)


class UiRemediationTest(unittest.TestCase):
    def test_overlapping_braille_curve_bitmask_continuity(self) -> None:
        s1 = deque([50.0, 50.0, 50.0, 50.0])
        s2 = deque([50.0, 50.0, 50.0, 50.0])
        rows = render_overlay([s1, s2], width=4, height=4, utf8=True)
        mix_cells = [
            (c, ch) for r in range(4) for c, (ch, owner) in enumerate(rows[r]) if owner == MIX_OWNER
        ]
        self.assertEqual(len(mix_cells), 4)
        for _c, ch in mix_cells:
            bits = ord(ch) - 0x2800
            # Both left and right sub-column bits must be set for a continuous line
            self.assertTrue(bits & (1 | 2 | 4 | 64), "left sub-column bit missing")
            self.assertTrue(bits & (8 | 16 | 32 | 128), "right sub-column bit missing")

    def test_short_series_right_alignment(self) -> None:
        s = deque([100.0, 100.0])
        rows = render_overlay([s], width=5, height=4, utf8=True)
        # First 3 columns must be empty; last 2 columns must have the curve
        for c in range(3):
            self.assertEqual(rows[0][c], (" ", None))
        for c in (3, 4):
            ch, owner = rows[0][c]
            self.assertEqual(owner, 0)
            bits = ord(ch) - 0x2800
            self.assertEqual(bin(bits).count("1"), 2)

    def test_layout_zero_devices_and_linear_stepping(self) -> None:
        top = HySmiTop([], refresh_ms=10, chart_h=0)
        self.assertEqual(top.refresh_ms, 100)
        self.assertEqual(top.chart_h, 1)
        self.assertEqual(top._layout(20, 80, 0), (1, 1, 18, 0))
        # 8 devices in 14x80 should step per_row from 2 to 3 (not jump to 4)
        per_row, nrows, base, _extra = top._layout(14, 80, 8)
        self.assertEqual((per_row, nrows, base), (3, 3, 4))

    def test_status_line_surfaces_sclk_and_visual_ansi_mix(self) -> None:
        top = HySmiTop([0], refresh_ms=50000, chart_h=-5)
        self.assertEqual(top.refresh_ms, 10000)
        self.assertEqual(top.chart_h, 1)
        top.last_stats[0] = collect.HcuStats(
            hcu_id=0,
            util_percent=50.0,
            vram_used=32 * 1024**3,
            vram_total=64 * 1024**3,
            temp_milli=45000,
            power_uw=120_000_000,
            sclk_hz=1250_000_000,
        )
        top.util[0] = deque([50.0] * 10, maxlen=512)
        top.vram[0] = deque([50.0] * 10, maxlen=512)

        scr = ScreenBuffer(10, 60)
        colors = {"title": 1, "header": 2, "util": 3, "vram": 4, "status": 5, "dim": 7, "mix": 9}
        old_color_pair = getattr(curses, "color_pair", None)
        curses.color_pair = lambda p: p
        try:
            top._draw(scr, True, colors)
        finally:
            if old_color_pair is not None:
                curses.color_pair = old_color_pair

        buf = io.StringIO()
        with redirect_stdout(buf):
            scr.print_ansi(colors)
        ansi_out = buf.getvalue()
        self.assertIn("1250MHz", ansi_out)
        self.assertIn(ANSI["mix"], ansi_out)

    def test_narrow_terminal_draw_does_not_crash(self) -> None:
        top = HySmiTop([0], refresh_ms=1000, demo=True)
        for maxy, maxx in ((1, 1), (5, 10), (5, 18), (10, 11), (4, 15)):
            with self.subTest(size=(maxy, maxx)):
                scr = mock.Mock()
                scr.getmaxyx.return_value = (maxy, maxx)

                def strict_addstr(
                    y: int, x: int, text: str, _attr: int = 0, _my: int = maxy, _mx: int = maxx
                ) -> None:
                    if y < 0 or y >= _my or x < 0 or x + len(text) > _mx:
                        raise curses.error("addstr out of bounds")

                scr.addstr.side_effect = strict_addstr
                top._draw(scr, True, {})

    def test_init_colors_dim_uses_default_fg_not_black(self) -> None:
        recorded: list[tuple[int, int, int]] = []
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": ""}, clear=False),
            mock.patch.object(curses, "has_colors", return_value=True),
            mock.patch.object(curses, "start_color"),
            mock.patch.object(curses, "use_default_colors"),
            mock.patch.object(
                curses,
                "init_pair",
                side_effect=lambda pair, fg, bg: recorded.append((pair, fg, bg)),
            ),
        ):
            pairs = _init_colors()
        dim_entry = [entry for entry in recorded if entry[0] == pairs["dim"]]
        self.assertEqual(dim_entry, [(pairs["dim"], -1, -1)])

    def test_init_colors_respects_no_color(self) -> None:
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False),
            mock.patch.object(curses, "has_colors", return_value=True),
            mock.patch.object(curses, "start_color") as start_mock,
        ):
            self.assertEqual(_init_colors(), {})
        start_mock.assert_not_called()

    def test_repo_metadata_and_agent_hygiene(self) -> None:
        root = Path(__file__).resolve().parent.parent
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r'^version\s*=\s*"[^"]+"', pyproject, re.M))
        self.assertRegex(pyproject, re.compile(r'^dynamic\s*=\s*\[\s*"version"\s*\]', re.M))
        self.assertRegex(pyproject, re.compile(r"^dependencies\s*=\s*\[\s*\]", re.M))
        agents = root / "AGENTS.md"
        self.assertTrue(agents.exists())
        self.assertLessEqual(len(agents.read_bytes()), 2048)
        claude = root / "CLAUDE.md"
        if os.name == "posix":
            self.assertTrue(claude.is_symlink())
            self.assertEqual(os.readlink(claude), "AGENTS.md")

    def test_run_uses_monotonic_clock(self) -> None:
        top = HySmiTop([0], refresh_ms=1000, demo=True)
        scr = mock.Mock()
        scr.getmaxyx.return_value = (24, 80)
        scr.getch.side_effect = [-1, ord("q")]
        with (
            mock.patch.object(curses, "curs_set"),
            mock.patch("hysmi_top.ui._init_colors", return_value={}),
            mock.patch("hysmi_top.ui.time.monotonic", side_effect=[100.0, 100.05]) as mono_mock,
            mock.patch("hysmi_top.ui.time.time", side_effect=AssertionError("must use monotonic")),
            mock.patch("hysmi_top.ui.time.sleep"),
        ):
            rc = top.run(scr)
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(mono_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
