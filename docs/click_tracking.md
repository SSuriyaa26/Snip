# Click Tracking & Analytics Architecture

This document explains how click tracking is stored, served, and organized across the backend and frontend—and **why** each design choice was made.

## 1. Data Model (`clicks` Table)

Defined in [`app/models.py`](../app/models.py):

| Column | Type | Purpose |
| --- | --- | --- |
| `id` | `Integer` (PK) | Unique click row ID |
| `link_id` | `Integer` (FK -> `links.id`, indexed, `ON DELETE CASCADE`) | Target short link |
| `timestamp` | `DateTime(timezone=True)` (indexed, `server_default=func.now()`) | UTC click time |
| `referrer` | `String` (nullable) | Normalized HTTP `Referer` header (up to 2,048 chars) |
| `ip_hash` | `String(64)` | Salted HMAC-SHA256 hex digest of client IP |

**Why salted `ip_hash` instead of raw IP or plain SHA-256?**
- Raw IPs are PII and aren't needed for click counts or unique-visitor approximations.
- Plain SHA-256 over IPv4 (`2^32` addresses) is trivial to reverse via a precomputed lookup table. Using `hmac.new(settings.secret_key.encode(), ip.encode(), hashlib.sha256)` in [`app/link_helpers.py`](../app/link_helpers.py) keeps hashes deterministic per deployment without exposing raw IPs.

---

## 2. Redirect Recording (`GET /{code}`)

Implemented in [`app/routers/redirect.py`](../app/routers/redirect.py):

1. Looks up `Link` by exact-case `code` (`404` if missing and not cached, `410` if soft-deleted) using Redis cache-aside (`link:{code}`) with PostgreSQL fallback.
2. Enforces multi-layer Redis Lua sliding-window rate limits (`429` with `Retry-After`).
3. Publishes a click event (with unique `event_id`) to RabbitMQ `clicks.write` (falling back to best-effort DB insert when the broker is unavailable). `app/click_writer.py` dead-letters messages missing `event_id` directly to `clicks.dlq`.
4. Returns `302 RedirectResponse` with `Cache-Control: no-store`.

**Short-Code Case Rule (AC8 / T8.7):**
- Short codes are **strictly case-sensitive** (exact match on `links.code` and Redis key `link:{code}`).
- Why: Auto-generated 7-character codes use Base62 (`0-9a-zA-Z`), where uppercase and lowercase letters are distinct symbols. Treating lookups as case-insensitive would create collisions (`aB12cD3` vs `ab12cd3`) and break 1:1 cache-key mapping.
- Expected behavior:
  - `GET /diwali-mix` → `302` to destination (`410` if in Trash).
  - `GET /DIWALI-MIX` → `404` (not cached, not `410`).
  - `POST /links` with `name="DIWALI-MIX"` succeeds (`201`) even if `diwali-mix` exists; duplicate exact-case `name="diwali-mix"` returns `409`.

**Why `Cache-Control: no-store`?**
- Prevents browsers from caching the `302` locally so repeat visits still hit the server and get counted.

---

## 3. Why the Query & API Layer Was Optimized

### A. Single HTTP call from the Links page (`GET /links` only)
Previously, the `Links` page called **both** `GET /links` and `GET /links/clicks` on every render/focus. Because `GET /links` already returns `click_count` on every `LinkOut` item, calling `GET /links/clicks` in parallel duplicated pagination and click-count work on every page load.

Now [`Links`](../snip-web/snip-web/src/pages.jsx) fetches **`GET /links` only**, cutting HTTP requests and SQL queries for the links table in half.

### B. Two-step page-first aggregation instead of `GROUP BY` before `LIMIT` or workspace-wide scans
In [`click_counts_by_link`](../app/link_helpers.py) and [`GET /links/clicks`](../app/routers/links_clicks.py):

1. **Paginate `links` first** (`COUNT(*)` + `LIMIT page_size`) using only the columns needed (`Link.id`, `Link.code`, `Link.title`, `Link.destination_url`, `Link.workspace_id`)—without touching `clicks` or joining unused `Workspace.name` data.
2. **Count `clicks` only for that page's IDs** via a single grouped query:
   ```sql
   SELECT link_id, COUNT(id)
   FROM clicks
   WHERE link_id IN (:page_link_ids)
   GROUP BY link_id;
   ```

**Why not `JOIN` + `GROUP BY` before `paginate()`, and why not `total_clicks`?**
- Calling `COUNT(*)` over a `GROUP BY` query forces the database to aggregate across all links before counting pages.
- A workspace-wide `total_clicks` query (`JOIN Click` across every active link in a workspace/tenant) scans all historical clicks on every page load, degrading linearly as `clicks` grows. Removing it keeps `GET /links/clicks` fast regardless of total historical click volume.
- Grouping only for `WHERE link_id IN (:page_link_ids)` leverages the `clicks.link_id` index and keeps work proportional to `page_size` (<= 20–100 links) rather than the entire workspace.

### C. Derived `click_count` vs. counter column on `links`
- Computing `click_count` from `clicks` avoids `ALTER TABLE` drift on existing `links` tables (the project uses `Base.metadata.create_all` without Alembic migrations) and guarantees counts can never fall out of sync with `clicks`.
- If `clicks` grows into millions of rows per link, a materialized counter column (`links.click_count`) updated on insert/batch would be the next optimization step.

---

## 4. File Structure

Organized to mirror the existing `auth` module (`auth.py` + `auth_*.py` + `auth_helpers.py`):

- [`app/link_helpers.py`](../app/link_helpers.py) — shared link queries, permissions, `LinkOut` serialization, `click_counts_by_link`, `extract_referrer`, `hash_client_ip`.
- [`app/routers/links.py`](../app/routers/links.py) — core `/links` CRUD, `/trash`, `/shared`, `/restore`, `/qr.png`, mounting sub-routers (`links_clicks` before `/{link_id}` so `/links/clicks` resolves first).
- [`app/routers/links_clicks.py`](../app/routers/links_clicks.py) — `GET /links/clicks` (per-link click counts) and `GET /links/{link_id}/clicks` (paginated click log).
- [`app/routers/links_shares.py`](../app/routers/links_shares.py) — `GET/POST/DELETE /links/{link_id}/shares`.
- [`app/routers/redirect.py`](../app/routers/redirect.py) — unauthenticated `GET /{code}` redirect + click recording.
- [`snip-web/snip-web/src/pages.jsx`](../snip-web/snip-web/src/pages.jsx) — displays `CLICKS` per link in `Links` / `Shared`, and total clicks + paginated click history (`TIMESTAMP`, `REFERRER`, `IP HASH`) in `LinkDetail`.
