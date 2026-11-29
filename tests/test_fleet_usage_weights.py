import json

import pytest

from backend.models import AccountProfile
from backend.nlm import usage as usage_mod


@pytest.mark.asyncio
async def test_fetch_profile_usage_preserves_standard_tier(monkeypatch):
    async def fake_run_nlm_cmd(args, timeout=25):
        return {
            "success": True,
            "stdout": json.dumps(
                {
                    "tier": "NOTEBOOKLM_TIER_PRO_CONSUMER_USER",
                    "windows": [
                        {"window": "rolling", "percent_used": 10.0, "percent_remaining": 90.0},
                    ],
                }
            ),
            "stderr": "",
        }

    import backend.nlm_client as facade

    monkeypatch.setattr(facade, "run_nlm_cmd", fake_run_nlm_cmd)

    std_profile = AccountProfile(
        id="tertiary",
        displayName="tertiary",
        email="tertiary@example.com",
        tier="standard",
    )
    res = await usage_mod.fetch_profile_usage(std_profile)
    assert res.tier == "standard"


@pytest.mark.asyncio
async def test_fetch_fleet_usage_weights_pro_4x_standard(monkeypatch):
    payloads = {
        "pro1": {"windows": [{"window": "rolling", "percent_used": 0.0, "percent_remaining": 100.0}]},
        "std1": {"windows": [{"window": "rolling", "percent_used": 50.0, "percent_remaining": 50.0}]},
    }

    async def fake_run_nlm_cmd(args, timeout=25):
        prof_id = args[args.index("--profile") + 1]
        return {"success": True, "stdout": json.dumps(payloads[prof_id]), "stderr": ""}

    import backend.nlm_client as facade

    monkeypatch.setattr(facade, "run_nlm_cmd", fake_run_nlm_cmd)

    profiles = [
        AccountProfile(id="pro1", displayName="Pro 1", email="p1@example.com", tier="pro"),
        AccountProfile(id="std1", displayName="Std 1", email="s1@example.com", tier="standard"),
    ]
    fleet = await usage_mod.fetch_fleet_usage(profiles)

    # Weights: pro1=4.0 (0% used), std1=1.0 (50% used) -> weighted avg = 50 / 5 = 10.0%
    assert fleet.pro_accounts == 1
    assert fleet.standard_accounts == 1
    assert fleet.total_relative_capacity == 5.0
    assert fleet.remaining_relative_capacity == 4.5
    assert fleet.average_rolling_used == 10.0
