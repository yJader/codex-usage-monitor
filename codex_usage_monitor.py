#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


DEFAULT_DATA_DIR = Path.home() / ".codex" / "usage-monitor"
DEFAULT_SESSIONS_DIR = Path.home() / ".codex" / "sessions"
DEFAULT_CONFIG = {
    "plus_multiplier": 20.0,
    "refresh_window_seconds": 900,
    "scan_recent_files": 30,
    "report_history_limit": 10,
}
WINDOW_NAMES = ("primary", "secondary")


@dataclass
class LatestRateLimits:
    rate_limits: dict[str, Any]
    source_event_timestamp: str


def utc_now(now_epoch: int | None = None) -> datetime:
    if now_epoch is None:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(now_epoch, tz=timezone.utc)


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def isoformat_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_local_timestamp(value: str | int | float | None) -> str:
    if value is None:
        return "-"
    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        dt = parse_timestamp(value)
        if dt is None:
            return str(value)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def format_local_clock(value: str | int | float | None) -> str:
    if value is None:
        return "--:--"
    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        dt = parse_timestamp(value)
        if dt is None:
            return str(value)
    return dt.astimezone().strftime("%H:%M")


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def load_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default.copy()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default.copy()
    if not isinstance(data, dict):
        return default.copy()
    merged = default.copy()
    merged.update(data)
    return merged


def read_codex_version() -> str:
    version_path = Path.home() / ".codex" / "version.json"
    payload = load_json_file(version_path, {"latest_version": "unknown"})
    version = payload.get("latest_version")
    return str(version) if version else "unknown"


def load_config(data_dir: Path, *, create: bool) -> dict[str, Any]:
    config_path = data_dir / "config.json"
    config = load_json_file(config_path, DEFAULT_CONFIG)
    if create:
        ensure_directory(data_dir)
    if create and not config_path.exists():
        config_path.write_text(
            json.dumps(config, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return config


def load_state(data_dir: Path) -> dict[str, Any]:
    state = load_json_file(
        data_dir / "state.json",
        {
            "recorded_snapshots": {},
            "last_seen_rate_limits": None,
            "last_seen_source_event_timestamp": None,
            "plus_multiplier": DEFAULT_CONFIG["plus_multiplier"],
            "updated_at": None,
        },
    )
    if not isinstance(state.get("recorded_snapshots"), dict):
        state["recorded_snapshots"] = {}
    return state


def save_state(data_dir: Path, state: dict[str, Any]) -> None:
    ensure_directory(data_dir)
    (data_dir / "state.json").write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def prune_recorded_snapshots(recorded_snapshots: dict[str, Any], now_epoch: int) -> dict[str, Any]:
    pruned: dict[str, Any] = {}
    for key, captured_at in recorded_snapshots.items():
        try:
            _, reset_value = key.split(":", 1)
            reset_epoch = int(reset_value)
        except (ValueError, AttributeError):
            continue
        if reset_epoch >= now_epoch - 60 * 60 * 24 * 30:
            pruned[key] = captured_at
    return pruned


def iter_recent_session_files(sessions_dir: Path, limit: int) -> list[Path]:
    if not sessions_dir.exists():
        return []
    files = [path for path in sessions_dir.rglob("*.jsonl") if path.is_file()]
    files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return files[:limit]


def extract_latest_rate_limits(sessions_dir: Path, scan_recent_files: int) -> LatestRateLimits | None:
    latest_payload: dict[str, Any] | None = None
    latest_timestamp: datetime | None = None
    latest_timestamp_str: str | None = None

    for path in iter_recent_session_files(sessions_dir, scan_recent_files):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if payload.get("type") != "token_count":
                continue
            rate_limits = payload.get("rate_limits")
            if not isinstance(rate_limits, dict):
                continue
            timestamp_str = record.get("timestamp")
            timestamp = parse_timestamp(timestamp_str)
            if timestamp is None:
                continue
            if latest_timestamp is None or timestamp > latest_timestamp:
                latest_timestamp = timestamp
                latest_timestamp_str = timestamp_str
                latest_payload = rate_limits

    if latest_payload is None or latest_timestamp_str is None:
        return None
    return LatestRateLimits(
        rate_limits=latest_payload,
        source_event_timestamp=latest_timestamp_str,
    )


def round_plus_units(value: float) -> float:
    return round(value, 2)


def clamp_percent(value: float) -> float:
    return max(0.0, min(100.0, value))


def build_snapshot(
    window_name: str,
    window_data: dict[str, Any],
    rate_limits: dict[str, Any],
    source_event_timestamp: str,
    now: datetime,
    plus_multiplier: float,
    refresh_window_seconds: int | None,
    capture_reason: str,
) -> dict[str, Any] | None:
    used_percent_raw = window_data.get("used_percent")
    resets_at_raw = window_data.get("resets_at")
    window_minutes_raw = window_data.get("window_minutes")
    if used_percent_raw is None or resets_at_raw is None or window_minutes_raw is None:
        return None

    try:
        used_percent = clamp_percent(float(used_percent_raw))
        resets_at = int(resets_at_raw)
        window_minutes = int(window_minutes_raw)
    except (TypeError, ValueError):
        return None

    if refresh_window_seconds is not None:
        seconds_until_reset = resets_at - int(now.timestamp())
        if not 0 < seconds_until_reset <= refresh_window_seconds:
            return None

    remaining_percent = clamp_percent(100.0 - used_percent)
    return {
        "captured_at": isoformat_z(now),
        "capture_reason": capture_reason,
        "window": window_name,
        "used_percent": used_percent,
        "window_minutes": window_minutes,
        "resets_at": resets_at,
        "plan_type": rate_limits.get("plan_type"),
        "source_event_timestamp": source_event_timestamp,
        "plus_multiplier": plus_multiplier,
        "used_plus_units": round_plus_units(used_percent / 100.0 * plus_multiplier),
        "remaining_plus_units": round_plus_units(remaining_percent / 100.0 * plus_multiplier),
    }


def append_snapshots(data_dir: Path, snapshots: Iterable[dict[str, Any]]) -> None:
    ensure_directory(data_dir)
    snapshots_path = data_dir / "snapshots.ndjson"
    with snapshots_path.open("a", encoding="utf-8") as handle:
        for snapshot in snapshots:
            handle.write(json.dumps(snapshot, sort_keys=True) + "\n")


def load_snapshots(data_dir: Path) -> list[dict[str, Any]]:
    snapshots_path = data_dir / "snapshots.ndjson"
    if not snapshots_path.exists():
        return []
    items: list[dict[str, Any]] = []
    try:
        lines = snapshots_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            items.append(record)
    return items


def run_check(
    sessions_dir: Path,
    data_dir: Path,
    *,
    now_epoch: int | None = None,
    plus_multiplier_override: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    now = utc_now(now_epoch)
    config = load_config(data_dir, create=not dry_run)
    plus_multiplier = float(
        plus_multiplier_override
        if plus_multiplier_override is not None
        else config.get("plus_multiplier", DEFAULT_CONFIG["plus_multiplier"])
    )
    refresh_window_seconds = int(
        config.get("refresh_window_seconds", DEFAULT_CONFIG["refresh_window_seconds"])
    )
    scan_recent_files = int(config.get("scan_recent_files", DEFAULT_CONFIG["scan_recent_files"]))
    latest = extract_latest_rate_limits(sessions_dir, scan_recent_files)
    state = load_state(data_dir)
    state["recorded_snapshots"] = prune_recorded_snapshots(
        state.get("recorded_snapshots", {}),
        int(now.timestamp()),
    )
    state["plus_multiplier"] = plus_multiplier
    state["updated_at"] = isoformat_z(now)

    if latest is None:
        if not dry_run:
            save_state(data_dir, state)
        return {"status": "no_rate_limits", "new_snapshots": [], "latest_rate_limits": None}

    state["last_seen_rate_limits"] = latest.rate_limits
    state["last_seen_source_event_timestamp"] = latest.source_event_timestamp

    recorded_snapshots = state.setdefault("recorded_snapshots", {})
    trigger_keys: list[str] = []
    trigger_windows: list[str] = []
    for window_name in WINDOW_NAMES:
        window_data = latest.rate_limits.get(window_name)
        if not isinstance(window_data, dict):
            continue
        trigger_snapshot = build_snapshot(
            window_name=window_name,
            window_data=window_data,
            rate_limits=latest.rate_limits,
            source_event_timestamp=latest.source_event_timestamp,
            now=now,
            plus_multiplier=plus_multiplier,
            refresh_window_seconds=refresh_window_seconds,
            capture_reason="pre_reset",
        )
        if trigger_snapshot is None:
            continue
        snapshot_key = f"{window_name}:{trigger_snapshot['resets_at']}"
        if snapshot_key in recorded_snapshots:
            continue
        trigger_keys.append(snapshot_key)
        trigger_windows.append(window_name)

    new_snapshots: list[dict[str, Any]] = []
    if trigger_keys:
        for window_name in WINDOW_NAMES:
            window_data = latest.rate_limits.get(window_name)
            if not isinstance(window_data, dict):
                continue
            snapshot = build_snapshot(
                window_name=window_name,
                window_data=window_data,
                rate_limits=latest.rate_limits,
                source_event_timestamp=latest.source_event_timestamp,
                now=now,
                plus_multiplier=plus_multiplier,
                refresh_window_seconds=None,
                capture_reason="pre_reset",
            )
            if snapshot is None:
                continue
            snapshot["trigger_windows"] = trigger_windows
            new_snapshots.append(snapshot)

        if not dry_run:
            captured_at = isoformat_z(now)
            for snapshot_key in trigger_keys:
                recorded_snapshots[snapshot_key] = captured_at

    if not dry_run:
        if new_snapshots:
            append_snapshots(data_dir, new_snapshots)
        save_state(data_dir, state)

    return {
        "status": "ok",
        "new_snapshots": new_snapshots,
        "latest_rate_limits": latest.rate_limits,
        "source_event_timestamp": latest.source_event_timestamp,
        "plus_multiplier": plus_multiplier,
    }


def run_bootstrap(
    sessions_dir: Path,
    data_dir: Path,
    *,
    now_epoch: int | None = None,
    plus_multiplier_override: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    now = utc_now(now_epoch)
    config = load_config(data_dir, create=True)
    plus_multiplier = float(
        plus_multiplier_override
        if plus_multiplier_override is not None
        else config.get("plus_multiplier", DEFAULT_CONFIG["plus_multiplier"])
    )
    scan_recent_files = int(config.get("scan_recent_files", DEFAULT_CONFIG["scan_recent_files"]))
    latest = extract_latest_rate_limits(sessions_dir, scan_recent_files)
    state = load_state(data_dir)
    state["plus_multiplier"] = plus_multiplier
    state["updated_at"] = isoformat_z(now)

    existing_snapshots = load_snapshots(data_dir)
    if existing_snapshots and not force:
        save_state(data_dir, state)
        return {
            "status": "skipped_existing_snapshots",
            "new_snapshots": [],
            "latest_rate_limits": state.get("last_seen_rate_limits"),
            "plus_multiplier": plus_multiplier,
        }

    if latest is None:
        save_state(data_dir, state)
        return {"status": "no_rate_limits", "new_snapshots": [], "latest_rate_limits": None}

    state["last_seen_rate_limits"] = latest.rate_limits
    state["last_seen_source_event_timestamp"] = latest.source_event_timestamp

    new_snapshots: list[dict[str, Any]] = []
    for window_name in WINDOW_NAMES:
        window_data = latest.rate_limits.get(window_name)
        if not isinstance(window_data, dict):
            continue
        snapshot = build_snapshot(
            window_name=window_name,
            window_data=window_data,
            rate_limits=latest.rate_limits,
            source_event_timestamp=latest.source_event_timestamp,
            now=now,
            plus_multiplier=plus_multiplier,
            refresh_window_seconds=None,
            capture_reason="install",
        )
        if snapshot is None:
            continue
        new_snapshots.append(snapshot)

    if new_snapshots:
        append_snapshots(data_dir, new_snapshots)
    save_state(data_dir, state)

    return {
        "status": "ok",
        "new_snapshots": new_snapshots,
        "latest_rate_limits": latest.rate_limits,
        "source_event_timestamp": latest.source_event_timestamp,
        "plus_multiplier": plus_multiplier,
    }


def sort_snapshots_desc(snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def sort_key(item: dict[str, Any]) -> tuple[str, str]:
        captured_at = str(item.get("captured_at", ""))
        window = str(item.get("window", ""))
        return (captured_at, window)

    return sorted(snapshots, key=sort_key, reverse=True)


def build_live_summary_items(
    latest: LatestRateLimits,
    plus_multiplier: float,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for window_name in WINDOW_NAMES:
        window_data = latest.rate_limits.get(window_name)
        if not isinstance(window_data, dict):
            continue
        snapshot = build_snapshot(
            window_name=window_name,
            window_data=window_data,
            rate_limits=latest.rate_limits,
            source_event_timestamp=latest.source_event_timestamp,
            now=parse_timestamp(latest.source_event_timestamp) or utc_now(),
            plus_multiplier=plus_multiplier,
            refresh_window_seconds=None,
            capture_reason="live",
        )
        if snapshot is not None:
            items.append(snapshot)
    return items


def latest_snapshot_items(snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest_by_window: list[dict[str, Any]] = []
    seen_windows: set[str] = set()
    for item in snapshots:
        window_name = str(item.get("window", ""))
        if window_name in seen_windows:
            continue
        seen_windows.add(window_name)
        latest_by_window.append(item)
        if len(seen_windows) == len(WINDOW_NAMES):
            break
    return sorted(latest_by_window, key=lambda item: str(item.get("window", "")))


def render_progress_bar(left_percent: float, width: int = 20) -> str:
    clamped = clamp_percent(left_percent)
    filled = int(round(clamped / 100.0 * width))
    filled = max(0, min(width, filled))
    return "[" + ("█" * filled) + ("░" * (width - filled)) + "]"


def window_display_name(window_name: str) -> str:
    if window_name == "primary":
        return "5h limit"
    if window_name == "secondary":
        return "Weekly limit"
    return window_name


def capture_reason_display_name(value: str) -> str:
    if value == "install":
        return "install"
    if value == "pre_reset":
        return "pre-reset"
    if value == "live":
        return "live"
    return value


def pad_box_line(content: str, width: int) -> str:
    return f"│ {content.ljust(width - 4)} │"


def build_summary_line(label: str, value: str, width: int) -> str:
    return pad_box_line(f" {label:<28} {value}", width)


def format_limit_line(item: dict[str, Any]) -> str:
    used_percent = float(item.get("used_percent", 0.0))
    left_percent = clamp_percent(100.0 - used_percent)
    remaining_plus = float(item.get("remaining_plus_units", 0.0))
    return (
        f"{render_progress_bar(left_percent)} "
        f"{left_percent:.0f}% left, {remaining_plus:.1f} Plus left "
        f"(resets {format_local_clock(item.get('resets_at'))})"
    )


def format_history_cell(item: dict[str, Any] | None) -> str:
    if item is None:
        return "-"
    used_percent = float(item.get("used_percent", 0.0))
    left_percent = clamp_percent(100.0 - used_percent)
    remaining_plus = float(item.get("remaining_plus_units", 0.0))
    return f"{left_percent:.0f}% left / {remaining_plus:.1f}+ / {format_local_clock(item.get('resets_at'))}"


def grouped_history_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    for item in items:
        captured_at = str(item.get("captured_at", ""))
        if not captured_at:
            continue
        if captured_at not in groups:
            ordered_keys.append(captured_at)
            groups[captured_at] = {
                "captured_at": captured_at,
                "capture_reason": item.get("capture_reason", "-"),
                "plan_type": item.get("plan_type", "-"),
                "windows": {},
            }
        window_name = str(item.get("window", ""))
        groups[captured_at]["windows"][window_name] = item
    return [groups[key] for key in ordered_keys]


def format_history_table(items: list[dict[str, Any]], limit: int) -> str:
    header = "captured_at   reason     5h limit                  Weekly limit              plan"
    rows = [header, "-" * len(header)]
    for group in grouped_history_items(items)[:limit]:
        windows = group.get("windows", {})
        rows.append(
            f"{format_local_clock(group.get('captured_at')):<13}"
            f"{capture_reason_display_name(str(group.get('capture_reason', '-'))):<11}"
            f"{format_history_cell(windows.get('primary')):<26}"
            f"{format_history_cell(windows.get('secondary')):<26}"
            f"{str(group.get('plan_type', '-'))}"
        )
    return "\n".join(rows)


def render_codex_style_summary(latest_by_window: list[dict[str, Any]]) -> str:
    width = min(max(shutil.get_terminal_size(fallback=(96, 24)).columns, 76), 110)
    version = read_codex_version()
    plan_type = next((str(item.get("plan_type", "-")) for item in latest_by_window if item.get("plan_type")), "-")
    plus_multiplier = next(
        (float(item.get("plus_multiplier", 0.0)) for item in latest_by_window if item.get("plus_multiplier") is not None),
        20.0,
    )
    latest_capture = max(
        (str(item.get("captured_at", "")) for item in latest_by_window if item.get("captured_at")),
        default="",
    )

    rows = [
        "╭" + ("─" * (width - 2)) + "╮",
        pad_box_line(f" >_ OpenAI Codex Usage (v{version})", width),
        pad_box_line("", width),
        pad_box_line(" Latest local rate_limits from Codex session logs", width),
        pad_box_line("", width),
        build_summary_line("Plan:", f"{plan_type} ({plus_multiplier:.0f}x Plus)", width),
        build_summary_line("Latest local event:", format_local_timestamp(latest_capture), width),
    ]

    latest_map = {str(item.get("window", "")): item for item in latest_by_window}
    for window_name in WINDOW_NAMES:
        item = latest_map.get(window_name)
        if item is None:
            continue
        rows.append(build_summary_line(f"{window_display_name(window_name)}:", format_limit_line(item), width))

    rows.append("╰" + ("─" * (width - 2)) + "╯")
    return "\n".join(rows)


def render_report(
    data_dir: Path,
    history_limit: int | None = None,
    sessions_dir: Path = DEFAULT_SESSIONS_DIR,
) -> str:
    config = load_config(data_dir, create=False)
    limit = history_limit or int(
        config.get("report_history_limit", DEFAULT_CONFIG["report_history_limit"])
    )
    plus_multiplier = float(config.get("plus_multiplier", DEFAULT_CONFIG["plus_multiplier"]))
    scan_recent_files = int(config.get("scan_recent_files", DEFAULT_CONFIG["scan_recent_files"]))
    snapshots = sort_snapshots_desc(load_snapshots(data_dir))
    latest = extract_latest_rate_limits(sessions_dir, scan_recent_files)
    if latest is not None:
        latest_by_window = build_live_summary_items(latest, plus_multiplier)
    else:
        state = load_state(data_dir)
        last_seen_rate_limits = state.get("last_seen_rate_limits")
        last_seen_timestamp = state.get("last_seen_source_event_timestamp")
        if isinstance(last_seen_rate_limits, dict) and isinstance(last_seen_timestamp, str):
            latest_by_window = build_live_summary_items(
                LatestRateLimits(
                    rate_limits=last_seen_rate_limits,
                    source_event_timestamp=last_seen_timestamp,
                ),
                plus_multiplier,
            )
        else:
            latest_by_window = latest_snapshot_items(snapshots)

    if not latest_by_window:
        snapshots_path = data_dir / "snapshots.ndjson"
        width = min(max(shutil.get_terminal_size(fallback=(96, 24)).columns, 76), 110)
        summary = "\n".join(
            [
                "╭" + ("─" * (width - 2)) + "╮",
                pad_box_line(f" >_ OpenAI Codex Usage (v{read_codex_version()})", width),
                pad_box_line("", width),
                pad_box_line(" No local rate_limits found yet.", width),
                pad_box_line(f" Expected snapshot file: {snapshots_path}", width),
                pad_box_line(" Run `python3 codex_usage_monitor.py bootstrap` to create the first snapshot.", width),
                "╰" + ("─" * (width - 2)) + "╯",
            ]
        )
    else:
        summary = render_codex_style_summary(latest_by_window)

    sections = [
        summary,
        "",
        "Recent history",
        format_history_table(snapshots, limit) if snapshots else "No stored snapshots yet.",
    ]
    return "\n".join(sections)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Capture Codex rate limit snapshots before reset.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check", help="Scan Codex session logs and append snapshots.")
    check_parser.add_argument("--sessions-dir", type=Path, default=DEFAULT_SESSIONS_DIR)
    check_parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    check_parser.add_argument("--now-epoch", type=int, default=None)
    check_parser.add_argument("--plus-multiplier", type=float, default=None)
    check_parser.add_argument("--dry-run", action="store_true")

    bootstrap_parser = subparsers.add_parser(
        "bootstrap",
        help="Capture an initial snapshot immediately, without waiting for the reset window.",
    )
    bootstrap_parser.add_argument("--sessions-dir", type=Path, default=DEFAULT_SESSIONS_DIR)
    bootstrap_parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    bootstrap_parser.add_argument("--now-epoch", type=int, default=None)
    bootstrap_parser.add_argument("--plus-multiplier", type=float, default=None)
    bootstrap_parser.add_argument("--force", action="store_true")

    report_parser = subparsers.add_parser("report", help="Show the latest snapshots and recent history.")
    report_parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    report_parser.add_argument("--sessions-dir", type=Path, default=DEFAULT_SESSIONS_DIR)
    report_parser.add_argument("--history-limit", type=int, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        result = run_check(
            sessions_dir=args.sessions_dir,
            data_dir=args.data_dir,
            now_epoch=args.now_epoch,
            plus_multiplier_override=args.plus_multiplier,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    if args.command == "report":
        print(render_report(args.data_dir, args.history_limit, args.sessions_dir))
        return 0

    if args.command == "bootstrap":
        result = run_bootstrap(
            sessions_dir=args.sessions_dir,
            data_dir=args.data_dir,
            now_epoch=args.now_epoch,
            plus_multiplier_override=args.plus_multiplier,
            force=args.force,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    parser.error(f"unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
