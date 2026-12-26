"""Read-only closed-loop performance benchmark for VNA Middleware HL7 FHIR R4 API.

Runs 11 HTTP GET scenarios across concurrency levels [1, 5, 10, 20] against a live
Uvicorn server backed by ``vna_dev`` (verified dynamically against 7 Patients /
12 Studies / 52 Series / 3,432 Instances), then performs an isolated in-process
SQLAlchemy SELECT-count check verifying N+1 prevention on real ``vna_dev`` data.

Outputs:
- ``reports/fhir_benchmark_results.json``
- ``reports/fhir_benchmark_summary.csv``
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import platform
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

EXPECTED_PATIENTS = 7
EXPECTED_STUDIES = 12
EXPECTED_SERIES = 52
EXPECTED_INSTANCES = 3432

CSV_FIELDNAMES = [
    "scenario_id",
    "path",
    "concurrency",
    "total_requests",
    "success_200",
    "error_count",
    "payload_bytes",
    "wall_time_s",
    "min_ms",
    "avg_ms",
    "p50_ms",
    "p95_ms",
    "p99_ms",
    "max_ms",
    "rps",
    "throughput_mib_s",
]


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    path: str
    request_count: int
    is_heavy: bool = False


def percentile_linear(sorted_values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile in [0, 100] from sorted list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def parse_concurrency_list(raw: str) -> list[int]:
    values: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        val = int(cleaned)
        if val <= 0:
            raise ValueError(f"Concurrency level must be positive, got {val}")
        values.append(val)
    if not values:
        raise ValueError("At least one concurrency level is required")
    return values


async def discover_dataset(client: httpx.AsyncClient) -> dict[str, Any]:
    """Dynamically verify vna_dev counts and discover target Patient/Study UIDs."""
    h_resp = await client.get("/health")
    if h_resp.status_code != 200:
        raise RuntimeError(f"GET /health returned HTTP {h_resp.status_code}: {h_resp.text[:200]}")
    h_body = h_resp.json()
    if h_body.get("status") != "ok" or h_body.get("database") != "connected":
        raise RuntimeError(f"Unexpected /health payload: {h_body}")

    p_resp = await client.get("/fhir/Patient")
    if p_resp.status_code != 200:
        raise RuntimeError(f"GET /fhir/Patient returned HTTP {p_resp.status_code}")
    p_bundle = p_resp.json()
    p_total = int(p_bundle.get("total", -1))
    p_entries = p_bundle.get("entry") or []
    if p_total != EXPECTED_PATIENTS or len(p_entries) != EXPECTED_PATIENTS:
        raise RuntimeError(
            f"Safety guard failed: expected {EXPECTED_PATIENTS} Patients on vna_dev, "
            f"got total={p_total}, entries={len(p_entries)}"
        )

    s_resp = await client.get("/fhir/ImagingStudy")
    if s_resp.status_code != 200:
        raise RuntimeError(f"GET /fhir/ImagingStudy returned HTTP {s_resp.status_code}")
    s_bundle = s_resp.json()
    s_total = int(s_bundle.get("total", -1))
    s_entries = s_bundle.get("entry") or []
    total_series = sum(int(e["resource"].get("numberOfSeries", 0)) for e in s_entries)
    total_instances = sum(int(e["resource"].get("numberOfInstances", 0)) for e in s_entries)
    if (
        s_total != EXPECTED_STUDIES
        or len(s_entries) != EXPECTED_STUDIES
        or total_series != EXPECTED_SERIES
        or total_instances != EXPECTED_INSTANCES
    ):
        raise RuntimeError(
            "Safety guard failed: expected "
            f"{EXPECTED_STUDIES} Studies / {EXPECTED_SERIES} Series / {EXPECTED_INSTANCES} Instances "
            f"on vna_dev, got studies={s_total} (entries={len(s_entries)}), "
            f"series={total_series}, instances={total_instances}"
        )

    # Prefer patient 100_HM10395 for Patient Read / Search / Filter benchmarks
    selected_patient: dict[str, Any] | None = None
    for entry in p_entries:
        res = entry["resource"]
        idents = res.get("identifier") or []
        mrn = idents[0].get("value") if idents else None
        if mrn == "100_HM10395":
            selected_patient = res
            break
    if selected_patient is None:
        selected_patient = p_entries[0]["resource"]

    patient_uuid = selected_patient["id"]
    patient_identifier = selected_patient["identifier"][0]["value"]

    # Pick lightest and heaviest ImagingStudy dynamically
    study_summaries: list[dict[str, Any]] = []
    for entry in s_entries:
        res = entry["resource"]
        study_summaries.append(
            {
                "study_uid": res["id"],
                "numberOfSeries": int(res.get("numberOfSeries", 0)),
                "numberOfInstances": int(res.get("numberOfInstances", 0)),
                "modalities": sorted(m.get("code", "") for m in (res.get("modality") or [])),
                "subject": (res.get("subject") or {}).get("reference"),
            }
        )

    study_summaries.sort(
        key=lambda item: (item["numberOfInstances"], item["numberOfSeries"], item["study_uid"])
    )
    light_study = study_summaries[0]
    heavy_study = study_summaries[-1]

    return {
        "patients_total": p_total,
        "studies_total": s_total,
        "series_total": total_series,
        "instances_total": total_instances,
        "selected_patient": {
            "patient_uuid": patient_uuid,
            "patient_identifier": patient_identifier,
        },
        "light_study": light_study,
        "heavy_study": heavy_study,
    }


def build_scenarios(
    dataset: dict[str, Any],
    light_requests: int,
    heavy_requests: int,
) -> list[Scenario]:
    p_uuid = dataset["selected_patient"]["patient_uuid"]
    p_ident = dataset["selected_patient"]["patient_identifier"]
    light_uid = dataset["light_study"]["study_uid"]
    heavy_uid = dataset["heavy_study"]["study_uid"]

    return [
        Scenario("S01_health", "/health", light_requests),
        Scenario("S02_metadata", "/fhir/metadata", light_requests),
        Scenario("S03_patients_all", "/fhir/Patient", light_requests),
        Scenario("S04_patient_read", f"/fhir/Patient/{p_uuid}", light_requests),
        Scenario(
            "S05_patient_search_identifier",
            f"/fhir/Patient?identifier={p_ident}",
            light_requests,
        ),
        Scenario(
            "S06_studies_page_5",
            "/fhir/ImagingStudy?_count=5&_offset=0",
            light_requests,
        ),
        Scenario(
            "S07_studies_all",
            "/fhir/ImagingStudy",
            heavy_requests,
            is_heavy=True,
        ),
        Scenario(
            "S08_studies_filter_rtstruct",
            "/fhir/ImagingStudy?modality=RTSTRUCT",
            light_requests,
        ),
        Scenario(
            "S09_studies_filter_patient",
            f"/fhir/ImagingStudy?patient={p_uuid}",
            light_requests,
        ),
        Scenario(
            "S10_study_read_light",
            f"/fhir/ImagingStudy/{light_uid}",
            light_requests,
        ),
        Scenario(
            "S11_study_read_heavy",
            f"/fhir/ImagingStudy/{heavy_uid}",
            heavy_requests,
            is_heavy=True,
        ),
    ]


async def run_warmup(client: httpx.AsyncClient, path: str, warmup: int) -> None:
    for _ in range(warmup):
        resp = await client.get(path)
        if resp.status_code != 200:
            raise RuntimeError(f"Warmup GET {path} returned HTTP {resp.status_code}")


async def benchmark_pair(
    client: httpx.AsyncClient,
    scenario: Scenario,
    concurrency: int,
) -> dict[str, Any]:
    sem = asyncio.Semaphore(concurrency)
    latencies_ms: list[float] = []
    errors: list[str] = []
    payload_bytes_sample = 0
    total_bytes = 0
    success_200 = 0

    async def _one_request() -> None:
        nonlocal payload_bytes_sample, total_bytes, success_200
        async with sem:
            req_start = time.perf_counter()
            try:
                resp = await client.get(scenario.path)
                elapsed_ms = (time.perf_counter() - req_start) * 1000.0
                if resp.status_code == 200:
                    body_len = len(resp.content)
                    payload_bytes_sample = body_len
                    total_bytes += body_len
                    success_200 += 1
                    latencies_ms.append(elapsed_ms)
                else:
                    errors.append(f"HTTP {resp.status_code}")
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    wall_start = time.perf_counter()
    await asyncio.gather(*(_one_request() for _ in range(scenario.request_count)))
    wall_time_s = max(time.perf_counter() - wall_start, 1e-9)

    latencies_ms.sort()
    error_count = len(errors)
    min_ms = latencies_ms[0] if latencies_ms else 0.0
    max_ms = latencies_ms[-1] if latencies_ms else 0.0
    avg_ms = (sum(latencies_ms) / len(latencies_ms)) if latencies_ms else 0.0
    p50_ms = percentile_linear(latencies_ms, 50.0)
    p95_ms = percentile_linear(latencies_ms, 95.0)
    p99_ms = percentile_linear(latencies_ms, 99.0)
    rps = success_200 / wall_time_s
    throughput_mib_s = (total_bytes / (1024.0 * 1024.0)) / wall_time_s

    row: dict[str, Any] = {
        "scenario_id": scenario.scenario_id,
        "path": scenario.path,
        "concurrency": concurrency,
        "total_requests": scenario.request_count,
        "success_200": success_200,
        "error_count": error_count,
        "payload_bytes": payload_bytes_sample,
        "wall_time_s": round(wall_time_s, 4),
        "min_ms": round(min_ms, 3),
        "avg_ms": round(avg_ms, 3),
        "p50_ms": round(p50_ms, 3),
        "p95_ms": round(p95_ms, 3),
        "p99_ms": round(p99_ms, 3),
        "max_ms": round(max_ms, 3),
        "rps": round(rps, 2),
        "throughput_mib_s": round(throughput_mib_s, 4),
    }
    if errors:
        row["sample_errors"] = errors[:5]
    return row


def verify_n_plus_1_on_vna_dev(
    dataset: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    """Count real SQLAlchemy SELECT statements executed on vna_dev for S10, S11, S07."""
    from fastapi.testclient import TestClient
    from sqlalchemy import event

    from app import config
    from app.api.dependencies import get_session_factory
    from app.main import app

    factory = get_session_factory()
    engine = factory.kw["bind"]
    if engine is None:
        raise RuntimeError("Could not retrieve SQLAlchemy Engine from session factory")

    select_statements: list[str] = []

    def _before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            select_statements.append(statement)

    light = dataset["light_study"]
    heavy = dataset["heavy_study"]

    checks = [
        {
            "scenario_id": "S10_study_read_light",
            "path": f"/fhir/ImagingStudy/{light['study_uid']}",
            "max_expected_selects": 3,
            "naive_n_plus_1_estimate": 1 + 1 + light["numberOfSeries"],
            "naive_formula": f"1 Study + 1 Series + {light['numberOfSeries']} Instances queries",
        },
        {
            "scenario_id": "S11_study_read_heavy",
            "path": f"/fhir/ImagingStudy/{heavy['study_uid']}",
            "max_expected_selects": 3,
            "naive_n_plus_1_estimate": 1 + 1 + heavy["numberOfSeries"],
            "naive_formula": f"1 Study + 1 Series + {heavy['numberOfSeries']} Instances queries",
        },
        {
            "scenario_id": "S07_studies_all",
            "path": "/fhir/ImagingStudy",
            "max_expected_selects": 4,
            "naive_n_plus_1_estimate": (
                1 + 1 + dataset["studies_total"] + dataset["series_total"]
            ),
            "naive_formula": (
                f"1 COUNT + 1 Studies + {dataset['studies_total']} Series "
                f"+ {dataset['series_total']} Instances queries"
            ),
        },
    ]

    results: list[dict[str, Any]] = []
    all_passed = True

    with TestClient(app, base_url=base_url) as client:
        event.listen(engine, "before_cursor_execute", _before_cursor_execute)
        try:
            for item in checks:
                select_statements.clear()
                resp = client.get(item["path"])
                actual_count = len(select_statements)
                passed = resp.status_code == 200 and actual_count <= item["max_expected_selects"]
                if not passed:
                    all_passed = False
                results.append(
                    {
                        "scenario_id": item["scenario_id"],
                        "path": item["path"],
                        "http_status": resp.status_code,
                        "actual_select_count": actual_count,
                        "max_expected_selects": item["max_expected_selects"],
                        "naive_n_plus_1_estimate": item["naive_n_plus_1_estimate"],
                        "naive_formula": item["naive_formula"],
                        "query_reduction_ratio": round(
                            item["naive_n_plus_1_estimate"] / max(actual_count, 1), 2
                        ),
                        "passed": passed,
                    }
                )
        finally:
            event.remove(engine, "before_cursor_execute", _before_cursor_execute)

    return {
        "database_name": config.DB_NAME,
        "all_passed": all_passed,
        "checks": results,
    }


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDNAMES})


async def run_benchmark(args: argparse.Namespace) -> int:
    concurrency_levels = parse_concurrency_list(args.concurrency)
    max_c = max(concurrency_levels)
    timeout = httpx.Timeout(60.0)
    limits = httpx.Limits(max_connections=max_c, max_keepalive_connections=max_c)

    print(f"Benchmark target    : {args.base_url}", flush=True)
    print(f"Concurrency levels  : {concurrency_levels}", flush=True)
    print(
        f"Requests / level    : light={args.light_requests}, heavy={args.heavy_requests}, warmup={args.warmup}",
        flush=True,
    )

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        base_url=args.base_url,
        timeout=timeout,
        limits=limits,
    ) as client:
        dataset = await discover_dataset(client)
        print(
            "Discovered vna_dev  : "
            f"{dataset['patients_total']} Patient / {dataset['studies_total']} Study / "
            f"{dataset['series_total']} Series / {dataset['instances_total']} Instances",
            flush=True,
        )
        print(
            f"  Target Patient    : {dataset['selected_patient']['patient_identifier']} "
            f"({dataset['selected_patient']['patient_uuid']})",
            flush=True,
        )
        print(
            f"  Light Study (S10) : {dataset['light_study']['study_uid']} "
            f"({dataset['light_study']['numberOfSeries']} series, "
            f"{dataset['light_study']['numberOfInstances']} instances)",
            flush=True,
        )
        print(
            f"  Heavy Study (S11) : {dataset['heavy_study']['study_uid']} "
            f"({dataset['heavy_study']['numberOfSeries']} series, "
            f"{dataset['heavy_study']['numberOfInstances']} instances)",
            flush=True,
        )

        scenarios = build_scenarios(dataset, args.light_requests, args.heavy_requests)
        print(f"\nRunning {len(scenarios)} scenarios x {len(concurrency_levels)} concurrency levels...", flush=True)

        for scenario in scenarios:
            if args.warmup > 0:
                await run_warmup(client, scenario.path, args.warmup)

            for c in concurrency_levels:
                row = await benchmark_pair(client, scenario, c)
                results.append(row)
                print(
                    f"  {row['scenario_id']:<30s} c={c:<2d} "
                    f"N={row['total_requests']:<3d} ok={row['success_200']:<3d} err={row['error_count']:<2d} "
                    f"bytes={row['payload_bytes']:>9d} "
                    f"p50={row['p50_ms']:>7.2f}ms p95={row['p95_ms']:>7.2f}ms p99={row['p99_ms']:>7.2f}ms "
                    f"rps={row['rps']:>8.2f}",
                    flush=True,
                )

    total_errors = sum(int(r["error_count"]) for r in results)

    n_plus_1: dict[str, Any] | None = None
    if not args.skip_n_plus_1:
        print("\nRunning isolated N+1 SELECT-count verification on vna_dev...", flush=True)
        n_plus_1 = verify_n_plus_1_on_vna_dev(dataset, args.base_url)
        for check in n_plus_1["checks"]:
            print(
                f"  {check['scenario_id']:<25s} status={check['http_status']} "
                f"SELECTs={check['actual_select_count']}/{check['max_expected_selects']} "
                f"(naive~{check['naive_n_plus_1_estimate']}, {check['query_reduction_ratio']}x fewer) "
                f"-> {'PASS' if check['passed'] else 'FAIL'}",
                flush=True,
            )

    metadata: dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "os_platform": platform.platform(),
        "python_version": platform.python_version(),
        "httpx_version": httpx.__version__,
        "base_url": args.base_url,
        "server_command": (
            "python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 "
            "--no-access-log --log-level warning"
        ),
        "workers": 1,
        "sqlalchemy_pool": {
            "pool_class": "QueuePool (default)",
            "pool_size": 5,
            "max_overflow": 10,
            "max_total_connections": 15,
            "pool_pre_ping": True,
        },
        "client_config": {
            "methodology": "closed-loop (asyncio.Semaphore)",
            "timeout_seconds": 60.0,
            "keep_alive": True,
            "max_connections": max_c,
            "max_keepalive_connections": max_c,
            "warmup_requests_per_scenario": args.warmup,
            "concurrency_levels": concurrency_levels,
            "light_requests_per_level": args.light_requests,
            "heavy_requests_per_level": args.heavy_requests,
        },
        "measurement_notes": (
            "Closed-loop latency measured inside semaphore (excludes client queue wait). "
            "Subject to Coordinated Omission under saturation when concurrency > 1; "
            "p99 tail estimates are indicative at sample sizes N=200 (light) and N=50 (heavy)."
        ),
        "discovered_dataset": dataset,
        "total_benchmark_runs": len(results),
        "total_errors": total_errors,
    }

    json_out = Path(args.json_out)
    csv_out = Path(args.csv_out)
    json_out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "metadata": metadata,
        "results": results,
        "n_plus_1_verification": n_plus_1,
    }
    json_out.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    write_csv(csv_out, results)

    print(f"\nSaved JSON report : {json_out}", flush=True)
    print(f"Saved CSV summary : {csv_out}", flush=True)

    n1_ok = True if n_plus_1 is None else bool(n_plus_1["all_passed"])
    ok = total_errors == 0 and n1_ok
    print(
        f"BENCHMARK_DONE total_runs={len(results)} total_errors={total_errors} n_plus_1_ok={n1_ok}",
        flush=True,
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only closed-loop benchmark for VNA Middleware HL7 FHIR R4 API."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--light-requests", type=int, default=200)
    parser.add_argument("--heavy-requests", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--concurrency", default="1,5,10,20")
    parser.add_argument("--skip-n-plus-1", action="store_true")
    parser.add_argument("--json-out", default="reports/fhir_benchmark_results.json")
    parser.add_argument("--csv-out", default="reports/fhir_benchmark_summary.csv")
    args = parser.parse_args()
    return asyncio.run(run_benchmark(args))


if __name__ == "__main__":
    raise SystemExit(main())
