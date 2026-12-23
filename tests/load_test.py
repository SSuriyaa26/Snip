"""Load test runner for Snip redirect endpoint with Postgres & latency metrics.

Starts a temporary uvicorn instance, runs 4 escalating concurrency levels
against GET /{code}, polls PostgreSQL connection/lock/dead-tuple stats,
prints a Markdown report, and cleans up all test data afterwards.
"""

import argparse
import asyncio
import os
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pika
import psycopg2
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.click_queue import declare_clicks_queues
from app.config import settings
from app.database import SessionLocal, engine
from app.models import Click, Link, Tenant, User, Workspace
from app.rate_limit import get_redis

LEVELS = [
    (10, 300),
    (40, 600),
    (80, 800),
    (160, 1000),
]


def _pg_dsn() -> str:
    # Convert SQLAlchemy URL (postgresql+psycopg2://...) to libpq DSN.
    return settings.database_url.replace("postgresql+psycopg2://", "postgresql://", 1)


def _seed_test_link() -> tuple[int, int, int, int, str]:
    suffix = uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        tenant = Tenant(name=f"LoadTest-{suffix}", domain=f"lt-{suffix}.test")
        db.add(tenant)
        db.flush()
        user = User(
            tenant_id=tenant.id,
            name="Load Tester",
            email=f"lt-{suffix}@lt-{suffix}.test",
            role="admin",
            status="active",
        )
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="LoadTestWS", created_by=user.id)
        db.add(ws)
        db.flush()
        code = f"lt_{suffix}"
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code=code,
            destination_url="https://example.com",
        )
        db.add(link)
        db.commit()
        return tenant.id, user.id, ws.id, link.id, code


def _cleanup_test_data(
    tenant_id: int, user_id: int, ws_id: int, link_id: int, code: str, ips: set[str]
) -> None:
    with SessionLocal() as db:
        db.query(Click).filter(Click.link_id == link_id).delete(synchronize_session=False)
        db.query(Link).filter(Link.id == link_id).delete(synchronize_session=False)
        db.query(Workspace).filter(Workspace.id == ws_id).delete(synchronize_session=False)
        db.query(User).filter(User.id == user_id).delete(synchronize_session=False)
        db.query(Tenant).filter(Tenant.id == tenant_id).delete(synchronize_session=False)
        if db.execute(text("SELECT to_regclass('public.rate_limits')")).scalar() is not None:
            db.execute(text("DELETE FROM rate_limits WHERE ip LIKE '198.51.100.%'"))
        db.commit()

    try:
        r = get_redis()
        r.ping()
        r.delete(f"link:{code}")
        for ip in ips:
            keys = r.keys(f"rate_limits:redirect:{{{ip}}}:*")
            if keys:
                r.delete(*keys)
    except Exception:
        pass

    try:
        conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url), timeout=2)
        try:
            ch = conn.channel()
            declare_clicks_queues(ch)
            ch.queue_purge(queue=settings.clicks_queue_name)
        finally:
            conn.close()
    except Exception:
        pass


def _wait_for_server(base_url: str, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn exited early with code {proc.returncode}")
        try:
            resp = httpx.get(f"{base_url}/openapi.json", timeout=1.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise TimeoutError("Timed out waiting for uvicorn to start")


def _sample_pg_stats(conn, peak: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE state IS NOT NULL) AS total_conns,
                COUNT(*) FILTER (WHERE state IN ('active', 'idle in transaction')) AS busy_conns,
                COUNT(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_waits
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
            """
        )
        total_conns, busy_conns, lock_waits = cur.fetchone()
        peak["total_conns"] = max(peak["total_conns"], total_conns or 0)
        peak["busy_conns"] = max(peak["busy_conns"], busy_conns or 0)
        peak["max_lock_waits"] = max(peak["max_lock_waits"], lock_waits or 0)
        peak["lock_wait_samples"] += lock_waits or 0


def _read_dead_tuples(conn) -> tuple[int | None, int]:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_stat_force_next_flush()")
        conn.commit()
        time.sleep(0.1)
        cur.execute(
            """
            SELECT relname, n_dead_tup
            FROM pg_stat_user_tables
            WHERE relname IN ('rate_limits', 'clicks')
            """
        )
        rows = dict(cur.fetchall())
        conn.commit()
        return rows.get("rate_limits"), int(rows.get("clicks", 0))


def _sample_click_queue_depth(ch) -> int | None:
    if ch is None:
        return None
    try:
        res = ch.queue_declare(queue=settings.clicks_queue_name, durable=True, passive=True)
        return int(res.method.message_count)
    except Exception:
        return None


async def _run_level(
    base_url: str,
    code: str,
    concurrency: int,
    total_requests: int,
    level_idx: int,
    pg_conn,
) -> tuple[dict, set[str]]:
    # 4 IPs per level (<= 250 reqs/IP at 1000 total) to stay below 300/min IP limit
    # while inducing realistic row contention in Postgres mode.
    ips = [f"198.51.100.{level_idx * 10 + i}" for i in range(1, 5)]
    latencies_ms: list[float] = []
    status_counts = {"302": 0, "429": 0, "5xx": 0, "err": 0}
    peak = {"total_conns": 0, "busy_conns": 0, "max_lock_waits": 0, "lock_wait_samples": 0, "q_depth_peak": None}

    rmq_conn = None
    rmq_ch = None
    try:
        rmq_conn = pika.Connection(pika.URLParameters(settings.rabbitmq_url), timeout=2)
        rmq_ch = rmq_conn.channel()
        declare_clicks_queues(rmq_ch)
        peak["q_depth_peak"] = 0
    except Exception:
        rmq_conn = None
        rmq_ch = None

    stop_monitor = False

    async def monitor():
        while not stop_monitor:
            try:
                _sample_pg_stats(pg_conn, peak)
                pg_conn.commit()
            except Exception:
                pg_conn.rollback()
            depth = _sample_click_queue_depth(rmq_ch)
            if depth is not None:
                peak["q_depth_peak"] = max(peak["q_depth_peak"] or 0, depth)
            await asyncio.sleep(0.05)

    queue: asyncio.Queue[int] = asyncio.Queue()
    for i in range(total_requests):
        queue.put_nowait(i)

    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=base_url, limits=limits, timeout=10.0) as client:
        async def worker():
            while not queue.empty():
                try:
                    idx = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                ip = ips[idx % len(ips)]
                t0 = time.perf_counter()
                try:
                    resp = await client.get(
                        f"/{code}",
                        headers={"X-Forwarded-For": ip},
                        follow_redirects=False,
                    )
                    dt = (time.perf_counter() - t0) * 1000.0
                    latencies_ms.append(dt)
                    if resp.status_code == 302:
                        status_counts["302"] += 1
                    elif resp.status_code == 429:
                        status_counts["429"] += 1
                    else:
                        status_counts["5xx"] += 1
                except Exception:
                    dt = (time.perf_counter() - t0) * 1000.0
                    latencies_ms.append(dt)
                    status_counts["err"] += 1

        mon_task = asyncio.create_task(monitor())
        t_start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - t_start
        stop_monitor = True
        await mon_task

    q_depth_end = _sample_click_queue_depth(rmq_ch)
    if q_depth_end is not None:
        peak["q_depth_peak"] = max(peak["q_depth_peak"] or 0, q_depth_end)
    if rmq_conn is not None:
        try:
            rmq_conn.close()
        except Exception:
            pass

    rl_dead, clicks_dead = _read_dead_tuples(pg_conn)
    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat) if sorted_lat else 0.0
    p95_idx = min(len(sorted_lat) - 1, int(0.95 * len(sorted_lat))) if sorted_lat else 0
    p95 = sorted_lat[p95_idx] if sorted_lat else 0.0
    rps = total_requests / elapsed if elapsed > 0 else 0.0
    failures = status_counts["5xx"] + status_counts["err"]

    result = {
        "concurrency": concurrency,
        "requests": total_requests,
        "elapsed_s": elapsed,
        "rps": rps,
        "p50_ms": p50,
        "p95_ms": p95,
        "q_depth_peak": peak["q_depth_peak"],
        "q_depth_end": q_depth_end,
        "db_conns_total": peak["total_conns"],
        "db_conns_busy": peak["busy_conns"],
        "lock_waits_peak": peak["max_lock_waits"],
        "lock_wait_samples": peak["lock_wait_samples"],
        "rate_limits_dead_tup": rl_dead,
        "clicks_dead_tup": clicks_dead,
        "ok_302": status_counts["302"],
        "rl_429": status_counts["429"],
        "failures": failures,
    }
    return result, set(ips)


def format_report(label: str, rows: list[dict]) -> str:
    lines = [
        f"## Load Test Report — {label}",
        "",
        "| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | `clicks.write` Depth (peak / end) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |",
        "| --- | ---: | ---: | ---: | :---: | :---: | :---: | ---: | ---: | :---: |",
    ]
    broke_at = None
    for r in rows:
        rl_dead = "N/A (Redis)" if r["rate_limits_dead_tup"] is None else str(r["rate_limits_dead_tup"])
        q_depth = "N/A" if r["q_depth_peak"] is None else f"{r['q_depth_peak']} / {r['q_depth_end']}"
        if broke_at is None and (r["failures"] > 0 or r["p95_ms"] >= 1000.0):
            broke_at = f"concurrency={r['concurrency']} (failures={r['failures']}, p95={r['p95_ms']:.1f} ms)"
        lines.append(
            f"| {r['concurrency']} / {r['requests']} | {r['rps']:.1f} | {r['p50_ms']:.1f} | {r['p95_ms']:.1f} "
            f"| {q_depth} | {r['db_conns_busy']} / {r['db_conns_total']} | {r['lock_waits_peak']} / {r['lock_wait_samples']} "
            f"| {rl_dead} | {r['clicks_dead_tup']} | {r['ok_302']} / {r['rl_429']} / {r['failures']} |"
        )
    lines.append("")
    if broke_at:
        lines.append(f"**Breaking / saturation point:** {broke_at}")
    else:
        lines.append("**Breaking point:** No errors or >1000 ms p95 breakdown up to concurrency=160.")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="Current Redis Lua")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    base_url = f"http://127.0.0.1:{args.port}"
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(args.port),
        "--log-level",
        "warning",
    ]
    if args.workers > 1:
        cmd.extend(["--workers", str(args.workers)])
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    tenant_id = user_id = ws_id = link_id = 0
    code = ""
    used_ips: set[str] = set()
    pg_conn = psycopg2.connect(_pg_dsn())

    try:
        _wait_for_server(base_url, proc)
        tenant_id, user_id, ws_id, link_id, code = _seed_test_link()

        rows = []
        for idx, (conc, total_reqs) in enumerate(LEVELS, start=1):
            res, level_ips = asyncio.run(_run_level(base_url, code, conc, total_reqs, idx, pg_conn))
            used_ips.update(level_ips)
            rows.append(res)

        report = format_report(args.label, rows)
        print(report)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if args.out.exists() else "w"
            with args.out.open(mode, encoding="utf-8") as f:
                f.write(report + "\n\n")
    finally:
        if os.name == "nt" and args.workers > 1:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if link_id:
            _cleanup_test_data(tenant_id, user_id, ws_id, link_id, code, used_ips)
        pg_conn.close()
        engine.dispose()


if __name__ == "__main__":
    main()
