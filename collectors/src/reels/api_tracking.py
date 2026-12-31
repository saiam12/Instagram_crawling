"""Dedicated mode: API discovery (100/day x 7d) + existing crawler tracking (2h x 7d per reel)."""

from __future__ import annotations

import json
import math
import os
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .fashion_beauty_scheduler import FASHION_KEYWORDS, _normalize_reel_url, _parse_timestamp
from .process_lock import AtomicProcessLock
from .reel_store import replace_file_with_retry


STATE_FILENAME = "api_tracking_state.json"
TRACKED_URLS_FILENAME = "tracked_urls.txt"
DUE_URLS_FILENAME = "due_tracking_urls.txt"
API_KEYS_ENV_PATH = Path(__file__).resolve().parents[3] / "api_keys" / ".env"
DEEPMINE_ACTOR_ID = "deepmine~instagram-reels-search"

PROVIDER_ENV_KEYS: dict[str, str] = {
    "apify": "APIFY_TOKEN",
    "hikerapi": "HIKERAPI_KEY",
    "rocketapi": "ROCKETAPI_KEY",
}
SUPPORTED_PROVIDERS = tuple(PROVIDER_ENV_KEYS)


@dataclass(frozen=True)
class ApiTrackConfig:
    data_dir: Path
    provider: str = "apify"
    collector_mode: str = "web"
    daily_new_limit: int = 100
    discovery_days: int = 1
    max_tracked_reels: int = 100
    track_days: int = 7
    track_interval_hours: float = 2.0
    analysis_model: str = "gemini-3.6-flash"
    hashtags: tuple[str, ...] = ()
    max_age_days: int | None = 1
    only_posts_newer_than: str | None = None
    dry_run: bool = False


def estimate_api_budget(config: ApiTrackConfig) -> dict[str, int | float]:
    """Return expected API discovery volume and existing-crawler tracking load."""
    api_discovery_reels = min(config.daily_new_limit * config.discovery_days, config.max_tracked_reels)
    snapshots_per_reel = math.floor((config.track_days * 24.0) / config.track_interval_hours)
    crawler_tracking_calls = api_discovery_reels * snapshots_per_reel
    calls_per_reel_per_day = 24.0 / config.track_interval_hours
    crawler_peak_daily_calls = math.ceil(api_discovery_reels * calls_per_reel_per_day)
    return {
        "api_discovery_reels": api_discovery_reels,
        "snapshots_per_reel": snapshots_per_reel,
        "crawler_tracking_calls": crawler_tracking_calls,
        "crawler_peak_daily_calls": crawler_peak_daily_calls,
        "total_span_days": config.discovery_days + config.track_days,
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _date_key(timestamp: datetime) -> str:
    return timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _state_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_FILENAME


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_text(text, encoding="utf-8")
        replace_file_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def load_state(data_dir: Path) -> dict[str, Any]:
    path = _state_path(data_dir)
    if not path.is_file():
        return {"started_at": None, "reels": {}, "daily_discovered": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(data_dir: Path, state: dict[str, Any]) -> Path:
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lock = AtomicProcessLock(directory / ".api_tracking_state.lock.json", wait_seconds=15.0)
    if not lock.acquire():
        raise RuntimeError(f"Timed out waiting for api-track state lock in {directory}")
    try:
        state_path = _atomic_write_text(
            _state_path(directory),
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        )
        tracked = sorted(state.get("reels", {}).keys())
        _atomic_write_text(
            directory / TRACKED_URLS_FILENAME,
            "".join(f"{url}\n" for url in tracked),
        )
        return state_path
    finally:
        lock.release()


def export_due_urls_file(data_dir: Path, due_urls: list[str]) -> Path:
    """Write due URLs to a file consumable by the existing crawler's --urls-file."""
    return _atomic_write_text(
        Path(data_dir) / DUE_URLS_FILENAME,
        "".join(f"{url}\n" for url in due_urls),
    )


def build_crawler_refresh_args(config: ApiTrackConfig, urls_file: Path, due_count: int) -> list[str]:
    """Build existing collector_main arguments to track only API-discovered due URLs."""
    args = [
        "--urls-file",
        str(urls_file),
        "--disable-recollect-cooldown",
        "--max-items",
        str(due_count),
        "--data-dir",
        str(config.data_dir),
    ]
    if config.collector_mode == "web":
        args.append("--no-android-metrics")
    return args


def build_analyzer_args(config: ApiTrackConfig, url: str) -> list[str]:
    """Build reel_analyzer.py arguments pinned to api-track's analysis model."""
    return ["--url", url, "--model", config.analysis_model]


def register_discovered_reels(
    state: dict[str, Any],
    urls: list[str],
    now: datetime,
    config: ApiTrackConfig,
) -> list[str]:
    """Register newly discovered reels up to today's quota and only within discovery_days."""
    quota = remaining_discovery_quota(state, now, config)
    if quota <= 0:
        return []
    if not state.get("started_at"):
        state["started_at"] = now.astimezone(timezone.utc).isoformat()
    reels = state.setdefault("reels", {})
    daily = state.setdefault("daily_discovered", {})
    day_key = _date_key(now)
    added: list[str] = []
    for raw_url in urls:
        if len(added) >= quota:
            break
        url = _normalize_reel_url(raw_url)
        if not url or url in reels:
            continue
        ts = now.astimezone(timezone.utc).isoformat()
        reels[url] = {
            "url": url,
            "discovered_at": ts,
            "last_collected_at": ts,
            "snapshot_count": 1,
            "analysis_status": "pending",
            "analysis_model": config.analysis_model,
        }
        added.append(url)
    if added:
        daily[day_key] = int(daily.get(day_key, 0)) + len(added)
    return added


def remaining_discovery_quota(state: dict[str, Any], now: datetime, config: ApiTrackConfig) -> int:
    total_remaining = max(0, config.max_tracked_reels - len(state.get("reels", {})))
    if total_remaining <= 0:
        return 0
    started_at = _parse_timestamp(state.get("started_at"))
    if started_at is not None:
        discovery_end = started_at + timedelta(days=config.discovery_days)
        if now.astimezone(timezone.utc) >= discovery_end:
            return 0
    used_today = int(state.get("daily_discovered", {}).get(_date_key(now), 0))
    return min(total_remaining, max(0, config.daily_new_limit - used_today))


def is_tracking_active(discovered_at: datetime, now: datetime, track_days: int) -> bool:
    return now.astimezone(timezone.utc) < discovered_at.astimezone(timezone.utc) + timedelta(days=track_days)


def next_due_at(
    discovered_at: datetime,
    last_collected_at: datetime | None,
    interval_hours: float,
) -> datetime:
    base = (last_collected_at or discovered_at).astimezone(timezone.utc)
    return base + timedelta(hours=interval_hours)


def due_tracked_urls(state: dict[str, Any], now: datetime, config: ApiTrackConfig) -> list[str]:
    """Return ONLY reels discovered by this mode that are active and due for crawler tracking."""
    now_utc = now.astimezone(timezone.utc)
    due: list[str] = []
    for url, entry in sorted(state.get("reels", {}).items()):
        discovered = _parse_timestamp(entry.get("discovered_at"))
        if discovered is None:
            continue
        if not is_tracking_active(discovered, now_utc, config.track_days):
            continue
        last_collected = _parse_timestamp(entry.get("last_collected_at"))
        due_time = next_due_at(discovered, last_collected, config.track_interval_hours)
        if now_utc >= due_time:
            due.append(url)
    return due


def record_tracked_snapshot(state: dict[str, Any], url: str, collected_at: datetime) -> None:
    normalized = _normalize_reel_url(url)
    if not normalized or normalized not in state.get("reels", {}):
        raise KeyError(f"Reel is not managed by api-track: {url}")
    entry = state["reels"][normalized]
    entry["last_collected_at"] = collected_at.astimezone(timezone.utc).isoformat()
    entry["snapshot_count"] = int(entry.get("snapshot_count", 0)) + 1


def _read_env_file_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned = value.strip().strip('"').strip("'")
        if key.strip() and cleaned:
            values[key.strip()] = cleaned
    return values


def resolve_provider_api_key(provider: str, *, env_path: Path | None = None) -> str:
    env_name = PROVIDER_ENV_KEYS[provider]
    direct = os.environ.get(env_name, "").strip() or os.environ.get("INSTAGRAM_API_KEY", "").strip()
    if direct:
        return direct
    file_values = _read_env_file_values(env_path if env_path is not None else API_KEYS_ENV_PATH)
    return file_values.get(env_name, "") or file_values.get("INSTAGRAM_API_KEY", "")


def format_plan_summary(config: ApiTrackConfig, state: dict[str, Any], now: datetime) -> str:
    budget = estimate_api_budget(config)
    quota = remaining_discovery_quota(state, now, config)
    due = due_tracked_urls(state, now, config)
    env_name = PROVIDER_ENV_KEYS[config.provider]
    key_status = "configured" if resolve_provider_api_key(config.provider) else f"missing ({env_name})"
    lines = [
        "[API-TRACK] Mode summary (API discovery + existing crawler tracking)",
        f"  discovery_api        : {config.provider} (key: {key_status})",
        f"  tracking_crawler     : existing collector ({config.collector_mode} mode)",
        f"  data_dir             : {config.data_dir}",
        f"  discovery (API only) : max {config.max_tracked_reels} reels ({config.daily_new_limit}/day x {config.discovery_days}d -> {budget['api_discovery_reels']} reels)",
        f"  tracking (crawler)   : every {config.track_interval_hours:g}h for {config.track_days}d ({budget['snapshots_per_reel']} follow-ups/reel, no crawler discovery)",
        f"  estimated_crawler    : {budget['crawler_tracking_calls']:,} visits (peak {budget['crawler_peak_daily_calls']:,}/day, span {budget['total_span_days']}d)",
        f"  current_state        : tracked={len(state.get('reels', {}))}, discovery_quota_today={quota}, due_now={len(due)}",
        f"  hashtags             : {', '.join(config.hashtags) if config.hashtags else '(not set)'}",
        f"  video_analysis       : model={config.analysis_model} (api-track reels only)",
    ]
    return "\n".join(lines)


def build_deepmine_payload(config: ApiTrackConfig, limit: int) -> dict[str, Any]:
    keywords = list(config.hashtags) if config.hashtags else list(FASHION_KEYWORDS[:10])
    payload: dict[str, Any] = {
        "keywords": keywords,
        "maxResults": max(1, int(limit)),
        "sortBy": "newest",
        "includeDetails": True,
        "searchCreatorReels": True,
    }
    if config.only_posts_newer_than:
        payload["onlyPostsNewerThan"] = config.only_posts_newer_than
    elif config.max_age_days is not None:
        payload["maxAgeDays"] = config.max_age_days
    return payload


def discover_reels_via_apify_deepmine(
    config: ApiTrackConfig,
    token: str,
    limit: int,
    *,
    timeout: int = 240,
) -> list[str]:
    """Fetch newest Reel URLs via deepmine/instagram-reels-search on Apify."""
    payload = build_deepmine_payload(config, limit)
    url = f"https://api.apify.com/v2/acts/{DEEPMINE_ACTOR_ID}/run-sync-get-dataset-items?timeout={timeout}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout + 20) as response:
            items = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Apify deepmine HTTP {error.code}: {body[:400]}") from error
    urls: list[str] = []
    for item in items if isinstance(items, list) else []:
        raw_url = item.get("reelUrl") or item.get("url")
        if raw_url:
            urls.append(str(raw_url))
    return urls


def run_api_tracking(config: ApiTrackConfig, *, now: datetime | None = None) -> int:
    current = (now or _utc_now()).astimezone(timezone.utc)
    state = load_state(config.data_dir)
    print(format_plan_summary(config, state, current), flush=True)
    if config.dry_run:
        plan_path = save_state(config.data_dir, state) if state.get("started_at") else _state_path(config.data_dir)
        print(f"[API-TRACK] Dry-run complete. No API or crawler calls made. State file: {plan_path}", flush=True)
        return 0
    token = resolve_provider_api_key(config.provider)
    if not token:
        env_name = PROVIDER_ENV_KEYS[config.provider]
        raise RuntimeError(
            f"Missing API key for discovery provider '{config.provider}'. "
            f"Set {env_name} (in environment or api_keys/.env) before live runs."
        )
    if config.provider != "apify":
        raise NotImplementedError(
            f"Discovery API adapter for '{config.provider}' is not enabled yet. "
            "Use --provider apify or run with --dry-run."
        )
    quota = remaining_discovery_quota(state, current, config)
    added: list[str] = []
    if quota > 0:
        discovered = discover_reels_via_apify_deepmine(config, token, quota)
        added = register_discovered_reels(state, discovered, current, config)
        save_state(config.data_dir, state)
        print(
            f"[API-TRACK] Discovered {len(discovered)} candidates, registered {len(added)} new Reels "
            f"(tracked={len(state.get('reels', {}))}/{config.max_tracked_reels}).",
            flush=True,
        )
    else:
        print("[API-TRACK] Discovery quota reached; skipping API call.", flush=True)
    due = due_tracked_urls(state, current, config)
    due_file = export_due_urls_file(config.data_dir, due)
    print(
        f"[API-TRACK] Saved tracked list ({config.data_dir / TRACKED_URLS_FILENAME}) "
        f"and due list ({due_file}, due_now={len(due)}).",
        flush=True,
    )
    return 0
