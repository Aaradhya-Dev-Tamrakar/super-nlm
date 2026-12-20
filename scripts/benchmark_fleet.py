"""Read-only live fleet latency benchmark for the persistent notebooklm_tools worker.

Usage:
    python scripts/benchmark_fleet.py --profiles pro
    python scripts/benchmark_fleet.py --profiles all --compare-cli
    python scripts/benchmark_fleet.py --profiles pro --json

Never mutates notebooks, shares, or generation quotas.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.nlm.process import run_nlm_cmd
from backend.nlm.worker import get_nlm_worker, shutdown_nlm_worker


def _load_profiles(scope: str) -> list[dict[str, Any]]:
    profiles_path = ROOT / "data" / "profiles.json"
    if not profiles_path.is_file():
        raise FileNotFoundError(f"Profiles file not found: {profiles_path}")
    data = json.loads(profiles_path.read_text(encoding="utf-8"))
    if scope == "pro":
        return [p for p in data if p.get("tier") == "pro" or p.get("isDefaultPro")]
    return list(data)


async def _run_benchmark(scope: str, compare_cli: bool) -> dict[str, Any]:
    profiles = _load_profiles(scope)
    if not profiles:
        return {"error": f"No profiles matched scope '{scope}'", "profiles": []}

    profile_ids = [str(p["id"]) for p in profiles]
    tier_by_id = {str(p["id"]): str(p.get("tier") or "standard") for p in profiles}
    worker = get_nlm_worker()

    try:
        t0 = time.perf_counter()
        await worker.call("ping", timeout=15.0)
        startup_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        t1 = time.perf_counter()
        cli_profiles = await worker.call("list_profiles", timeout=15.0)
        list_profiles_ms = round((time.perf_counter() - t1) * 1000.0, 1)

        t2 = time.perf_counter()
        auth_results = await asyncio.gather(
            *(
                worker.call("check_auth", {"profile_id": pid, "timeout": 15.0}, timeout=20.0)
                for pid in profile_ids
            ),
            return_exceptions=True,
        )
        check_auth_sec = round(time.perf_counter() - t2, 2)

        per_profile: list[dict[str, Any]] = []
        valid_ids: list[str] = []
        for pid, res in zip(profile_ids, auth_results, strict=False):
            if isinstance(res, Exception):
                per_profile.append({"id": pid, "tier": tier_by_id[pid], "valid": False, "error": str(res)})
            else:
                ok = bool(res.get("valid"))
                if ok:
                    valid_ids.append(pid)
                per_profile.append(
                    {
                        "id": pid,
                        "tier": tier_by_id[pid],
                        "valid": ok,
                        "email": res.get("email") or "",
                        "reason": res.get("reason"),
                    }
                )

        nb_cold_ms: float | None = None
        nb_warm_ms: float | None = None
        source_warm_ms: float | None = None
        studio_warm_ms: float | None = None
        sample_profile: str | None = None
        sample_notebook_count: int | None = None
        sample_source_count: int | None = None
        sample_artifact_count: int | None = None

        if valid_ids:
            sample_profile = valid_ids[0]
            t3 = time.perf_counter()
            nbs = await worker.call("list_notebooks", {"profile_id": sample_profile}, timeout=30.0)
            nb_cold_ms = round((time.perf_counter() - t3) * 1000.0, 1)
            sample_notebook_count = len(nbs) if isinstance(nbs, list) else 0

            t4 = time.perf_counter()
            nbs_warm = await worker.call("list_notebooks", {"profile_id": sample_profile}, timeout=30.0)
            nb_warm_ms = round((time.perf_counter() - t4) * 1000.0, 1)
            if isinstance(nbs_warm, list) and nbs_warm:
                sample_nb_id = nbs_warm[0].get("id")
                if sample_nb_id:
                    ts0 = time.perf_counter()
                    sources = await worker.call(
                        "source_list",
                        {"profile_id": sample_profile, "notebook_id": sample_nb_id},
                        timeout=30.0,
                    )
                    source_warm_ms = round((time.perf_counter() - ts0) * 1000.0, 1)
                    sample_source_count = len(sources) if isinstance(sources, list) else 0

                    t5 = time.perf_counter()
                    artifacts = await worker.call(
                        "studio_status",
                        {"profile_id": sample_profile, "notebook_id": sample_nb_id},
                        timeout=30.0,
                    )
                    studio_warm_ms = round((time.perf_counter() - t5) * 1000.0, 1)
                    sample_artifact_count = len(artifacts) if isinstance(artifacts, list) else 0

        usage_sec: float | None = None
        usage_ok_count = 0
        if valid_ids:
            tu0 = time.perf_counter()
            usage_results = await asyncio.gather(
                *(worker.call("get_usage", {"profile_id": pid}, timeout=25.0) for pid in valid_ids),
                return_exceptions=True,
            )
            usage_sec = round(time.perf_counter() - tu0, 2)
            usage_ok_count = sum(1 for r in usage_results if isinstance(r, dict) and "windows" in r)

        cli_check_auth_sec: float | None = None
        speedup: float | None = None
        if compare_cli:
            tc0 = time.perf_counter()
            await asyncio.gather(
                *(run_nlm_cmd(["login", "--check", "-p", pid], timeout=30) for pid in profile_ids),
                return_exceptions=True,
            )
            cli_check_auth_sec = round(time.perf_counter() - tc0, 2)
            if check_auth_sec > 0:
                speedup = round(cli_check_auth_sec / check_auth_sec, 2)

        tier_summary: dict[str, dict[str, int]] = {}
        for row in per_profile:
            bucket = tier_summary.setdefault(row["tier"], {"valid": 0, "invalid": 0})
            if row["valid"]:
                bucket["valid"] += 1
            else:
                bucket["invalid"] += 1

        return {
            "scope": scope,
            "profile_count": len(profile_ids),
            "valid_count": len(valid_ids),
            "tier_summary": tier_summary,
            "worker_startup_ms": startup_ms,
            "list_profiles_count": len(cli_profiles) if isinstance(cli_profiles, dict) else 0,
            "list_profiles_ms": list_profiles_ms,
            "parallel_check_auth_sec": check_auth_sec,
            "cli_parallel_check_auth_sec": cli_check_auth_sec,
            "speedup_vs_cli": speedup,
            "sample_profile": sample_profile,
            "sample_notebook_count": sample_notebook_count,
            "list_notebooks_first_ms": nb_cold_ms,
            "list_notebooks_warm_ms": nb_warm_ms,
            "sample_source_count": sample_source_count,
            "source_list_warm_ms": source_warm_ms,
            "sample_artifact_count": sample_artifact_count,
            "studio_status_warm_ms": studio_warm_ms,
            "parallel_get_usage_sec": usage_sec,
            "usage_ok_count": usage_ok_count,
            "profiles": per_profile,
        }
    finally:
        shutdown_nlm_worker()


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only live fleet latency benchmark.")
    parser.add_argument("--profiles", choices=("pro", "all"), default="pro")
    parser.add_argument("--compare-cli", action="store_true", help="Also run parallel cold nlm CLI auth checks.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()

    report = asyncio.run(_run_benchmark(args.profiles, args.compare_cli))
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Scope               : {report['scope']} ({report['valid_count']}/{report['profile_count']} valid)")
    print(f"Worker startup+ping : {report['worker_startup_ms']} ms")
    print(f"list_profiles ({report['list_profiles_count']:2d})  : {report['list_profiles_ms']} ms")
    print(f"Parallel check_auth : {report['parallel_check_auth_sec']} s")
    if report["cli_parallel_check_auth_sec"] is not None:
        print(f"Cold CLI check_auth : {report['cli_parallel_check_auth_sec']} s ({report['speedup_vs_cli']}x speedup)")
    if report["sample_profile"]:
        print(
            f"list_notebooks ({report['sample_profile']}, {report['sample_notebook_count']}): "
            f"first={report['list_notebooks_first_ms']} ms, warm={report['list_notebooks_warm_ms']} ms"
        )
    if report["source_list_warm_ms"] is not None:
        print(
            f"source_list (warm, {report['sample_source_count']} sources): "
            f"{report['source_list_warm_ms']} ms"
        )
    if report["studio_status_warm_ms"] is not None:
        print(
            f"studio_status (warm, {report['sample_artifact_count']} artifacts): "
            f"{report['studio_status_warm_ms']} ms"
        )
    if report["parallel_get_usage_sec"] is not None:
        print(
            f"Parallel get_usage  : {report['parallel_get_usage_sec']} s "
            f"({report['usage_ok_count']}/{report['valid_count']} ok)"
        )
    print(f"Tier summary        : {report['tier_summary']}")
    for row in report["profiles"]:
        status = "VALID" if row["valid"] else "INVALID"
        extra = row.get("email") or row.get("reason") or row.get("error") or ""
        print(f"  {row['id']:12s} [{row['tier']:8s}] {status:7s} {extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
