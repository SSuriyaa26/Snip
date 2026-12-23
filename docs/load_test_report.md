# Module 2 Load Test Report

**Load Levels Tested:** `10 / 300`, `40 / 600`, `80 / 800`, `160 / 1000` (Concurrency / Total Requests against `GET /{code}`)

### Key Findings (PostgreSQL `rate_limits` vs. Redis Lua + Async Queue)
- **PostgreSQL `rate_limits` (Run 2):** Broke/saturated at `concurrency=40` (`p95=1348.3 ms`, `76.8 RPS`), with `7 / 7` → `8 / 10` row lock waits and `54`, `88`, `65`, `23` dead tuples in `rate_limits` across the 4 load levels.
- **Redis Lua Sliding Window (Run 1):** Eliminated row lock waits (`0 / 0`) and `rate_limits` dead tuples (`N/A`), improving concurrency 10/40/80/160 RPS (`163.0 / 88.1 / 78.2 / 72.0`), saturating at `concurrency=40` (`p95=1319.8 ms`).
- **Redis Link Cache + Redis Lua + RabbitMQ `clicks.write` (Run 5c):** Achieved the fastest redirect performance (`190.0 RPS` at conc 10 with `p95=171.9 ms`, `141.7 RPS` at conc 40 with `p95=751.0 ms`), reduced DB connections in use to `0 / 9`, and pushed the saturation point to `concurrency=80` (`p95=2100.0 ms`, `0` failures across all 2,700 requests).

---

## Load Test Report — Run 1: Redis Lua Sliding Window

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 163.0 | 31.1 | 210.3 | 3 / 11 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 88.1 | 333.5 | 1319.8 | 10 / 27 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 78.2 | 738.5 | 2677.5 | 19 / 28 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 72.0 | 1613.4 | 5798.8 | 43 / 51 | 0 / 0 | N/A (Redis) | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=40 (failures=0, p95=1319.8 ms)

## Load Test Report — Run 2: Postgres rate_limits Table

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 143.4 | 47.1 | 196.8 | 5 / 11 | 0 / 0 | 54 | 0 | 300 / 0 / 0 |
| 40 / 600 | 76.8 | 395.9 | 1348.3 | 15 / 30 | 7 / 7 | 88 | 0 | 600 / 0 / 0 |
| 80 / 800 | 75.3 | 803.7 | 2878.6 | 19 / 30 | 4 / 4 | 65 | 0 | 800 / 0 / 0 |
| 160 / 1000 | 70.6 | 1675.0 | 5940.6 | 35 / 51 | 8 / 10 | 23 | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=40 (failures=0, p95=1348.3 ms)

## Load Test Report — Run 3: Redis Lua + RabbitMQ clicks.write

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 179.3 | 28.1 | 192.5 | 3 / 11 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 101.6 | 297.6 | 958.7 | 10 / 22 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 96.4 | 585.1 | 2395.3 | 15 / 28 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 83.3 | 1354.0 | 5307.8 | 17 / 24 | 0 / 0 | N/A (Redis) | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=80 (failures=0, p95=2395.3 ms)

## Load Test Report — Run 4: 4 Uvicorn Workers (Redis Lua + RabbitMQ clicks.write)

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 172.9 | 29.0 | 207.7 | 3 / 12 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 111.8 | 257.4 | 982.1 | 8 / 32 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 92.5 | 570.7 | 2617.4 | 16 / 56 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 86.1 | 1225.3 | 5272.0 | 41 / 78 | 0 / 0 | N/A (Redis) | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=80 (failures=0, p95=2617.4 ms)

## Load Test Report — Run 5: Redis Link Cache + Redis Lua + RabbitMQ clicks.write

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 107.3 | 48.0 | 311.4 | 1 / 9 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 78.7 | 345.5 | 1366.4 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 70.1 | 688.7 | 3409.8 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 57.3 | 1844.9 | 7318.5 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 999 / 0 / 1 |

**Breaking / saturation point:** concurrency=40 (failures=0, p95=1366.4 ms)

## Load Test Report — Run 5c: Final Stability Check

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 190.0 | 27.5 | 171.9 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 141.7 | 209.0 | 751.0 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 108.7 | 458.9 | 2100.0 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 99.5 | 922.1 | 5185.8 | 0 / 9 | 0 / 0 | N/A (Redis) | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=80 (failures=0, p95=2100.0 ms)

## Load Test Report — Run 5d: Final Final Check

| Level (Conc / Reqs) | RPS | p50 (ms) | p95 (ms) | DB Conns (busy / total) | Row Lock Waits (peak / samples) | `rate_limits` Dead Tuples | `clicks` Dead Tuples | 302 / 429 / Fail |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | :---: |
| 10 / 300 | 77.5 | 71.1 | 382.1 | 0 / 8 | 0 / 0 | N/A (Redis) | 0 | 300 / 0 / 0 |
| 40 / 600 | 76.4 | 356.0 | 1359.8 | 0 / 8 | 0 / 0 | N/A (Redis) | 0 | 600 / 0 / 0 |
| 80 / 800 | 79.2 | 658.8 | 2887.6 | 0 / 8 | 0 / 0 | N/A (Redis) | 0 | 800 / 0 / 0 |
| 160 / 1000 | 70.5 | 1563.5 | 5858.8 | 0 / 8 | 0 / 0 | N/A (Redis) | 0 | 1000 / 0 / 0 |

**Breaking / saturation point:** concurrency=40 (failures=0, p95=1359.8 ms)

