"""Account usage and quota polling helpers."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging

from backend.config import (
    NOTEBOOKLM_PRO_QUOTA_WEIGHT,
    NOTEBOOKLM_STANDARD_QUOTA_WEIGHT,
    SUPER_NLM_FLEET_CONCURRENCY,
)
from backend.models import AccountProfile, FleetUsageResponse, ProfileUsage, UsageWindow
from backend.nlm.worker import NlmWorkerError, get_nlm_worker, should_use_worker

logger = logging.getLogger("backend.nlm_client")


def _facade():
    import backend.nlm_client as facade

    return facade


def _build_profile_usage_from_data(profile: AccountProfile, data: dict, now_iso: str) -> ProfileUsage:
    windows_data = data.get("windows", [])
    windows = [
        UsageWindow(
            window=w.get("window", "unknown"),
            percent_used=round(float(w.get("percent_used", 0.0)), 2),
            percent_remaining=round(float(w.get("percent_remaining", 100.0)), 2),
            resets_at=w.get("resets_at"),
        )
        for w in windows_data
    ]
    # nlm usage reports NOTEBOOKLM_TIER_PRO_CONSUMER_USER even for standard accounts;
    # preserve configured profile.tier unless profile.tier is unset.
    tier_label = profile.tier or ("pro" if "PRO" in str(data.get("tier", "")).upper() else "standard")
    return ProfileUsage(
        profile_id=profile.id,
        display_name=profile.displayName,
        email=profile.email,
        tier=tier_label,
        color=profile.color,
        is_default_pro=bool(getattr(profile, "isDefaultPro", False)),
        status="connected",
        windows=windows,
        error=None,
        fetched_at=now_iso,
    )


async def fetch_profile_usage(profile: AccountProfile, timeout: int = 25) -> ProfileUsage:
    """
    Fetches live plan usage limits for a profile.
    Uses the persistent notebooklm_tools worker when available, falling back to 'nlm usage'.
    Returns a ProfileUsage model with rolling and weekly quotas and reset timestamps.
    """
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    facade = _facade()
    if should_use_worker(facade):
        try:
            data = await get_nlm_worker().call(
                "get_usage",
                {"profile_id": profile.id},
                timeout=float(timeout),
            )
            if isinstance(data, dict):
                return _build_profile_usage_from_data(profile, data, now_iso)
        except NlmWorkerError as exc:
            logger.debug("Worker get_usage failed for '%s', falling back to CLI: %s", profile.id, exc)

    res = await facade.run_nlm_cmd(["usage", "--profile", profile.id, "--json"], timeout=timeout)
    if not res["success"]:
        err_msg = (res.get("stderr") or "").strip() or (res.get("stdout") or "").strip() or "Failed to fetch usage limits"
        return ProfileUsage(
            profile_id=profile.id,
            display_name=profile.displayName,
            email=profile.email,
            tier=profile.tier,
            color=profile.color,
            is_default_pro=bool(getattr(profile, "isDefaultPro", False)),
            status="error",
            windows=[],
            error=err_msg,
            fetched_at=now_iso,
        )

    try:
        data = json.loads(res["stdout"])
        return _build_profile_usage_from_data(profile, data, now_iso)
    except Exception as e:
        logger.error(f"Error parsing usage JSON for profile {profile.id}: {e}")
        return ProfileUsage(
            profile_id=profile.id,
            display_name=profile.displayName,
            email=profile.email,
            tier=profile.tier,
            color=profile.color,
            is_default_pro=bool(getattr(profile, "isDefaultPro", False)),
            status="error",
            windows=[],
            error=f"JSON parse error: {e}",
            fetched_at=now_iso,
        )


async def fetch_fleet_usage(profiles: list[AccountProfile]) -> FleetUsageResponse:
    """
    Concurrently fetches usage limits for all profiles with bounded concurrency (SUPER_NLM_FLEET_CONCURRENCY).
    Computes aggregate metrics (average rolling usage, healthy/warning/critical counts).
    """
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    sem = asyncio.Semaphore(SUPER_NLM_FLEET_CONCURRENCY)
    facade = _facade()

    async def _fetch_with_sem(p: AccountProfile) -> ProfileUsage:
        async with sem:
            return await facade.fetch_profile_usage(p)

    tasks = [_fetch_with_sem(p) for p in profiles]
    results: list[ProfileUsage] = await asyncio.gather(*tasks)

    connected_count = sum(1 for r in results if r.status == "connected")
    weighted_used_sum = 0.0
    total_weight = 0.0
    remaining_weight = 0.0
    pro_accounts = 0
    standard_accounts = 0
    healthy_count = 0
    warning_count = 0
    critical_count = 0

    for r in results:
        is_pro = str(r.tier).lower() == "pro"
        weight = NOTEBOOKLM_PRO_QUOTA_WEIGHT if is_pro else NOTEBOOKLM_STANDARD_QUOTA_WEIGHT
        if r.status == "connected":
            if is_pro:
                pro_accounts += 1
            else:
                standard_accounts += 1

        rolling_win = next((w for w in r.windows if w.window == "rolling"), None)
        if rolling_win:
            used = rolling_win.percent_used
            if r.status == "connected":
                weighted_used_sum += weight * used
                total_weight += weight
                remaining_weight += weight * max(0.0, 100.0 - used) / 100.0
            if used >= 90.0:
                critical_count += 1
            elif used >= 70.0:
                warning_count += 1
            else:
                healthy_count += 1
        elif r.status == "connected":
            total_weight += weight
            remaining_weight += weight
            healthy_count += 1

    avg_used = (weighted_used_sum / total_weight) if total_weight > 0 else 0.0

    return FleetUsageResponse(
        total_accounts=len(profiles),
        connected_accounts=connected_count,
        average_rolling_used=round(avg_used, 1),
        total_relative_capacity=round(total_weight, 1),
        remaining_relative_capacity=round(remaining_weight, 2),
        pro_accounts=pro_accounts,
        standard_accounts=standard_accounts,
        healthy_count=healthy_count,
        warning_count=warning_count,
        critical_count=critical_count,
        profiles=results,
        fetched_at=now_iso,
    )
