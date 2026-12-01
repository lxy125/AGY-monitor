"""Telemetry parsing, TPS/TTFT calculation, context breakdown, and quota aggregation."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .daemon import LanguageServerClient, RpcError, connect_active_hub

_DURATION_PART_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|μs|ms|s|m|h)", re.IGNORECASE)
_MIN_SETTLED_STREAM_SEC = 0.45
_MIN_SETTLED_STREAM_TOKENS = 12


def parse_duration_sec(raw: Any) -> float | None:
    """Parse Go/Protobuf duration strings like '4.112708s' or '841ms' into seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val >= 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if val >= 0 else None
    except ValueError:
        pass

    total = 0.0
    matched = False
    for num_str, unit in _DURATION_PART_RE.findall(text):
        matched = True
        num = float(num_str)
        u = unit.lower()
        if u == "h":
            total += num * 3600.0
        elif u == "m":
            total += num * 60.0
        elif u == "s":
            total += num
        elif u == "ms":
            total += num / 1000.0
        elif u in ("us", "µs", "μs"):
            total += num / 1_000_000.0
        elif u == "ns":
            total += num / 1_000_000_000.0
    return total if matched else None


def _to_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return max(0, int(float(val)))
    except (TypeError, ValueError):
        return 0


def format_tokens(num: int | None) -> str:
    """Format token count concisely (e.g. 133.1k, 1.2M, 854)."""
    if num is None:
        return "--"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num / 1_000:.1f}k"
    return str(num)


def format_reset_countdown(reset_iso: str | None, now_ts: float | None = None) -> str:
    """Format an ISO-8601 UTC reset timestamp into a concise countdown string."""
    if not reset_iso:
        return "--"
    try:
        dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        now_dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=timezone.utc)
        delta_sec = int((dt - now_dt).total_seconds())
        if delta_sec <= 0:
            return "即将重置"
        days, rem = divmod(delta_sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {mins:02d}m"
        return f"{max(1, mins)}m"
    except ValueError:
        return "--"


def _classify_model_pool(label: str, model_id: str) -> str:
    low = f"{label} {model_id}".lower()
    if "gemini" in low:
        return "Gemini"
    if "claude" in low or "gpt" in low or "opus" in low or "sonnet" in low or "o3" in low or "o4" in low:
        return "Claude / GPT"
    return "Other"


@dataclass
class CallSpeedMetrics:
    model_name: str
    model_id: str
    tps: float | None
    streaming_tps: float | None
    display_tps: float | None
    phase: str
    ttft_sec: float | None
    streaming_sec: float | None
    duration_sec: float | None
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    total_input_tokens: int
    cache_hit_pct: float | None
    output_tokens: int
    thinking_tokens: int
    response_tokens: int
    context_used: int | None
    context_estimated: int | None
    context_max: int | None
    context_pct: float | None
    breakdown_groups: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def summarize_generator_call(
    meta: dict[str, Any],
    model_caps: dict[str, int] | None = None,
) -> CallSpeedMetrics | None:
    """Extract TPS, TTFT, token breakdown, and context window usage from generator metadata."""
    cm = meta.get("chatModel") if isinstance(meta, dict) else None
    if not isinstance(cm, dict):
        return None

    retries = cm.get("retryInfos") or []
    last_retry = retries[-1] if isinstance(retries, list) and retries else None
    error = str((last_retry or {}).get("error") or cm.get("error") or "").strip() or None

    usage = (last_retry or {}).get("usage") if isinstance(last_retry, dict) and last_retry.get("usage") else cm.get("usage")
    usage = usage if isinstance(usage, dict) else {}

    model_id = str(usage.get("model") or cm.get("model") or "").strip()
    model_name = str(cm.get("modelDisplayName") or cm.get("responseModel") or cm.get("model") or model_id or "Unknown").strip()

    inp = _to_int(usage.get("inputTokens"))
    cache_write = _to_int(
        usage.get("cacheCreationInputTokens")
        or usage.get("cacheWriteTokens")
        or usage.get("cacheWriteInputTokens")
    )
    cache_read = _to_int(usage.get("cacheReadTokens"))
    out = _to_int(usage.get("outputTokens"))
    thinking = _to_int(usage.get("thinkingOutputTokens"))
    resp_tokens = _to_int(usage.get("responseOutputTokens")) or out

    total_input = inp + cache_write + cache_read
    cache_hit_pct = round((cache_read / total_input) * 100.0, 1) if total_input > 0 else None

    ttft = parse_duration_sec(cm.get("timeToFirstToken"))
    streaming_sec = parse_duration_sec(cm.get("streamingDuration"))
    if ttft is not None and streaming_sec is not None:
        duration = ttft + streaming_sec
    else:
        duration = ttft if ttft is not None else streaming_sec

    tps = round(out / duration, 1) if out > 0 and duration and duration > 0 else None
    streaming_tps = round(out / streaming_sec, 1) if out > 0 and streaming_sec and streaming_sec > 0 else None

    is_settled = bool(
        out > 0
        and streaming_sec is not None
        and (
            streaming_sec >= _MIN_SETTLED_STREAM_SEC
            or (streaming_sec > 0.05 and out >= _MIN_SETTLED_STREAM_TOKENS)
        )
    )
    is_warming = bool(out > 0 and not is_settled and (streaming_sec is None or streaming_sec < _MIN_SETTLED_STREAM_SEC))
    phase = "warming" if is_warming else ("settled" if (is_settled or tps is not None) else "idle")
    display_tps = None if phase == "warming" else (streaming_tps if streaming_tps is not None else tps)

    ctx_meta = (cm.get("chatStartMetadata") or {}).get("contextWindowMetadata") or {}
    estimated = _to_int(ctx_meta.get("estimatedTokensUsed")) or None
    actual = (total_input + out) if (total_input > 0 and not error) else None
    context_used = actual if actual is not None else estimated

    context_max = _to_int(ctx_meta.get("maxContextTokens")) or None
    if not context_max and model_caps:
        context_max = model_caps.get(model_id) or model_caps.get(model_name)

    context_pct = None
    if context_used is not None and context_max and context_max > 0:
        context_pct = round(min(100.0, (context_used / context_max) * 100.0), 1)

    groups_raw = ((ctx_meta.get("tokenBreakdown") or {}).get("groups")) or []
    breakdown_groups: list[dict[str, Any]] = []
    if isinstance(groups_raw, list):
        for g in groups_raw:
            if isinstance(g, dict) and g.get("name"):
                breakdown_groups.append(
                    {
                        "name": str(g["name"]),
                        "tokens": _to_int(g.get("numTokens")),
                    }
                )

    return CallSpeedMetrics(
        model_name=model_name,
        model_id=model_id,
        tps=tps,
        streaming_tps=streaming_tps,
        display_tps=display_tps,
        phase=phase,
        ttft_sec=round(ttft, 2) if ttft is not None else None,
        streaming_sec=round(streaming_sec, 2) if streaming_sec is not None else None,
        duration_sec=round(duration, 2) if duration is not None else None,
        input_tokens=inp,
        cache_write_tokens=cache_write,
        cache_read_tokens=cache_read,
        total_input_tokens=total_input,
        cache_hit_pct=cache_hit_pct,
        output_tokens=out,
        thinking_tokens=thinking,
        response_tokens=resp_tokens,
        context_used=context_used,
        context_estimated=estimated,
        context_max=context_max,
        context_pct=context_pct,
        breakdown_groups=breakdown_groups,
        error=error,
    )


@dataclass
class QuotaItem:
    label: str
    model_id: str
    pool_group: str
    remaining_pct: float | None
    reset_time: str | None
    reset_countdown: str
    is_active: bool = False


def summarize_quotas(
    user_status_res: dict[str, Any] | None,
    active_model_id: str | None = None,
    active_model_name: str | None = None,
    now_ts: float | None = None,
) -> tuple[list[QuotaItem], dict[str, int]]:
    """Extract deduplicated quota pools and model max-token capabilities from GetUserStatus."""
    if not isinstance(user_status_res, dict):
        return [], {}

    root = user_status_res.get("userStatus") if isinstance(user_status_res.get("userStatus"), dict) else user_status_res
    cfg_data = root.get("cascadeModelConfigData") if isinstance(root, dict) else None
    configs = (cfg_data or {}).get("clientModelConfigs") or []

    items: list[QuotaItem] = []
    model_caps: dict[str, int] = {}
    for cfg in configs:
        if not isinstance(cfg, dict):
            continue
        label = str(cfg.get("label") or "").strip()
        model_id = str((cfg.get("modelOrAlias") or {}).get("model") or "").strip()
        max_tok = _to_int(cfg.get("maxTokens"))
        if max_tok > 0:
            if model_id:
                model_caps[model_id] = max_tok
            if label:
                model_caps[label] = max_tok

        quota_info = cfg.get("quotaInfo")
        if not isinstance(quota_info, dict):
            continue
        frac = quota_info.get("remainingFraction")
        rem_pct = round(max(0.0, min(1.0, float(frac))) * 100.0, 1) if frac is not None else None
        reset_time = str(quota_info.get("resetTime") or "").strip() or None
        is_active = bool(
            (active_model_id and model_id == active_model_id)
            or (active_model_name and label.lower() == active_model_name.lower())
        )
        items.append(
            QuotaItem(
                label=label or model_id or "Unknown",
                model_id=model_id,
                pool_group=_classify_model_pool(label, model_id),
                remaining_pct=rem_pct,
                reset_time=reset_time,
                reset_countdown=format_reset_countdown(reset_time, now_ts=now_ts),
                is_active=is_active,
            )
        )

    return items, model_caps


def collapse_quota_pools(items: list[QuotaItem]) -> list[dict[str, Any]]:
    """Collapse models sharing identical quota pool & reset window into clean pool rows."""
    pools: list[dict[str, Any]] = []
    seen: dict[tuple[str, float | None, str | None], dict[str, Any]] = {}

    for item in items:
        key = (item.pool_group, item.remaining_pct, item.reset_time)
        if key not in seen:
            entry = {
                "pool_group": item.pool_group,
                "label": item.label,
                "models": [item.label],
                "remaining_pct": item.remaining_pct,
                "reset_time": item.reset_time,
                "reset_countdown": item.reset_countdown,
                "is_active": item.is_active,
            }
            seen[key] = entry
            pools.append(entry)
        else:
            entry = seen[key]
            if item.label not in entry["models"]:
                entry["models"].append(item.label)
            if item.is_active:
                entry["is_active"] = True
                entry["label"] = item.label

    pools.sort(key=lambda p: (not p["is_active"], p["pool_group"], -(p["remaining_pct"] or -1.0)))
    return pools


@dataclass
class SessionSummary:
    cascade_id: str
    title: str
    status: str
    step_count: int
    last_modified: str
    workspace: str | None


@dataclass
class MonitorSnapshot:
    connected: bool
    hub_pid: int | None
    hub_origin: str | None
    error: str | None
    fetched_at: float
    sessions: list[SessionSummary]
    active_session: SessionSummary | None
    latest_call: CallSpeedMetrics | None
    tps_history: list[float]
    avg_tps: float | None
    peak_tps: float | None
    session_call_count: int
    session_total_output: int
    session_total_input: int
    active_quota_pct: float | None
    quota_pools: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_session_title(summary: dict[str, Any], cid: str) -> str:
    raw = str(summary.get("summary") or "").strip()
    if raw:
        return raw[:48] + ("…" if len(raw) > 48 else "")
    return f"Session {cid[:8]}"


def _extract_workspace(summary: dict[str, Any]) -> str | None:
    workspaces = summary.get("workspaces") or []
    if isinstance(workspaces, list) and workspaces:
        first = workspaces[0]
        if isinstance(first, dict):
            uri = str(first.get("workspaceFolderAbsoluteUri") or first.get("gitRootAbsoluteUri") or "")
            if uri:
                return uri.rstrip("/").rsplit("/", 1)[-1]
    return None


class TelemetryCollector:
    """Stateful collector polling Antigravity daemon RPC for live TPS, context, and quotas."""

    def __init__(self, quota_ttl_sec: float = 15.0) -> None:
        self._client: LanguageServerClient | None = None
        self._quota_ttl_sec = quota_ttl_sec
        self._cached_user_status: dict[str, Any] | None = None
        self._cached_user_status_at: float = 0.0
        self._gm_cache: dict[str, list[dict[str, Any]]] = {}

    def _ensure_client(self) -> LanguageServerClient | None:
        if self._client is None:
            self._client = connect_active_hub()
        return self._client

    def invalidate_cache(self) -> None:
        self._cached_user_status_at = 0.0

    def poll(self, pinned_session_id: str | None = None, force_quota: bool = False) -> MonitorSnapshot:
        now_ts = time.time()
        client = self._ensure_client()
        if client is None:
            return MonitorSnapshot(
                connected=False,
                hub_pid=None,
                hub_origin=None,
                error="未检测到运行中的 Antigravity 服务",
                fetched_at=now_ts,
                sessions=[],
                active_session=None,
                latest_call=None,
                tps_history=[],
                avg_tps=None,
                peak_tps=None,
                session_call_count=0,
                session_total_output=0,
                session_total_input=0,
                active_quota_pct=None,
                quota_pools=[],
            )

        try:
            traj_res = client.rpc("GetAllCascadeTrajectories", {}, timeout=3.0)
        except Exception as err:
            # Re-discover hub once in case Antigravity restarted on a new port
            self._client = connect_active_hub()
            if self._client is None:
                return MonitorSnapshot(
                    connected=False,
                    hub_pid=None,
                    hub_origin=None,
                    error=f"连接已断开: {err}",
                    fetched_at=now_ts,
                    sessions=[],
                    active_session=None,
                    latest_call=None,
                    tps_history=[],
                    avg_tps=None,
                    peak_tps=None,
                    session_call_count=0,
                    session_total_output=0,
                    session_total_input=0,
                    active_quota_pct=None,
                    quota_pools=[],
                )
            client = self._client
            traj_res = client.rpc("GetAllCascadeTrajectories", {}, timeout=3.0)

        summaries_map = traj_res.get("trajectorySummaries") or {}
        sessions: list[SessionSummary] = []
        for cid, raw in summaries_map.items():
            if not isinstance(raw, dict):
                continue
            sessions.append(
                SessionSummary(
                    cascade_id=cid,
                    title=_extract_session_title(raw, cid),
                    status=str(raw.get("status") or "UNKNOWN"),
                    step_count=_to_int(raw.get("stepCount")),
                    last_modified=str(raw.get("lastModifiedTime") or ""),
                    workspace=_extract_workspace(raw),
                )
            )
        sessions.sort(
            key=lambda s: (
                s.status == "CASCADE_RUN_STATUS_RUNNING",
                s.last_modified,
            ),
            reverse=True,
        )

        active_session: SessionSummary | None = None
        if pinned_session_id:
            active_session = next((s for s in sessions if s.cascade_id == pinned_session_id), None)
        if active_session is None and sessions:
            active_session = sessions[0]

        if force_quota or self._cached_user_status is None or (now_ts - self._cached_user_status_at) >= self._quota_ttl_sec:
            try:
                self._cached_user_status = client.rpc("GetUserStatus", {}, timeout=3.5)
                self._cached_user_status_at = now_ts
            except RpcError:
                pass

        _, model_caps = summarize_quotas(self._cached_user_status, now_ts=now_ts)

        latest_call: CallSpeedMetrics | None = None
        tps_history: list[float] = []
        session_call_count = 0
        session_total_output = 0
        session_total_input = 0

        if active_session is not None:
            cid = active_session.cascade_id
            cached_gms = self._gm_cache.get(cid, [])
            offset = max(0, len(cached_gms) - 5) if cached_gms else 0
            gm_res = client.rpc(
                "GetCascadeTrajectoryGeneratorMetadata",
                {
                    "cascadeId": cid,
                    "generatorMetadataOffset": offset,
                    "includeMessages": False,
                },
                timeout=4.0,
            )
            fetched = gm_res.get("generatorMetadata") or []
            if offset > 0 and isinstance(fetched, list):
                combined = cached_gms[:offset] + fetched
            else:
                combined = list(fetched) if isinstance(fetched, list) else []
            self._gm_cache[cid] = combined

            parsed_calls: list[CallSpeedMetrics] = []
            for item in combined:
                parsed = summarize_generator_call(item, model_caps=model_caps)
                if parsed is not None:
                    parsed_calls.append(parsed)

            session_call_count = len(parsed_calls)
            for call in parsed_calls:
                session_total_output += call.output_tokens
                session_total_input += call.input_tokens + call.cache_write_tokens
                if call.display_tps is not None and call.display_tps > 0:
                    tps_history.append(call.display_tps)
            if parsed_calls:
                latest_call = parsed_calls[-1]

        quota_items, _ = summarize_quotas(
            self._cached_user_status,
            active_model_id=latest_call.model_id if latest_call else None,
            active_model_name=latest_call.model_name if latest_call else None,
            now_ts=now_ts,
        )
        quota_pools = collapse_quota_pools(quota_items)
        active_quota_pct = next((p["remaining_pct"] for p in quota_pools if p["is_active"]), None)
        if active_quota_pct is None and quota_pools:
            active_quota_pct = quota_pools[0].get("remaining_pct")

        recent_tps = tps_history[-24:]
        avg_tps = round(sum(tps_history) / len(tps_history), 1) if tps_history else None
        peak_tps = round(max(tps_history), 1) if tps_history else None

        return MonitorSnapshot(
            connected=True,
            hub_pid=client.hub.pid,
            hub_origin=client.hub.origin,
            error=None,
            fetched_at=now_ts,
            sessions=sessions[:12],
            active_session=active_session,
            latest_call=latest_call,
            tps_history=recent_tps,
            avg_tps=avg_tps,
            peak_tps=peak_tps,
            session_call_count=session_call_count,
            session_total_output=session_total_output,
            session_total_input=session_total_input,
            active_quota_pct=active_quota_pct,
            quota_pools=quota_pools,
        )
