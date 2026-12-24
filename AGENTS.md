# hysmi-top — Agent Guide

Zero-dependency Python 3.9+ Braille-curve TUI and one-shot snapshot CLI for Hygon DCU (`hy-smi`) accelerators (`hysmi_top/{__init__,__main__,cli,collect,ui}.py`).

## Upward Workspace Check

Before cross-repo integration or release work inside a nested checkout, check for an umbrella `AGENTS.md` via `git rev-parse --show-superproject-working-tree` (or inspect ancestor directories).

## Non-Negotiable Invariants

1. **Zero third-party runtime dependencies**: `hysmi_top/` imports Python stdlib (`curses`, `json`, `subprocess`, etc.) only (`dependencies = []`).
2. **Sysfs-first live polling**: Live TUI reads `/sys/class/drm/cardN/device/` directly with zero subprocess polling. Process queries (`read_processes()`) run only for snapshots, resolve `HYSMI_BIN` lazily on each call, and fall back to KFD sysfs (`/sys/class/kfd/kfd/proc`).
3. **Braille `MIX_OWNER` & `NO_COLOR`**: In `ui.render_overlay()`, exact pixel overlap or curve crossing merges dots under `MIX_OWNER` (`-1`, bold blue); adjacent non-overlapping curves alternate columns to preserve true curve colors (`util` green, `vram` magenta). Disable curses color pairs when `NO_COLOR` is non-empty.
4. **CLI `--once --json` contract**: `--once --json` outputs `{"devices": [...], "processes": [...]}` on `stdout`; `--json` without `--once` exits `2` with an error on `stderr`; invalid flags exit `2` on `stderr`.
5. **Hardware-free `--demo` & offline tests**: `--demo` uses `DemoCollector` without touching physical DCUs or `curses` in `--once` mode; all tests run offline.
6. **Single version source**: Update `__version__` only in `hysmi_top/__init__.py` (`pyproject.toml` reads it dynamically via setuptools).

## Verification

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy hysmi_top tests
uv run --no-dev python -m unittest discover -s tests
```
