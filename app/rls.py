"""PostgreSQL Row-Level Security (RLS) setup and per-transaction context helpers for `links`."""

from sqlalchemy import text
from sqlalchemy.orm import Session

RLS_ROLE = "snip_app"

_ACTIVE_USER_PREDICATE = """
        EXISTS (
            SELECT 1
            FROM users u
            WHERE u.id = NULLIF(current_setting('app.user_id', true), '')::integer
              AND u.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
              AND u.status = 'active'
        )
"""

_SETUP_RLS_STATEMENTS = (
    f"""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RLS_ROLE}') THEN
            CREATE ROLE {RLS_ROLE} NOLOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE;
        ELSE
            ALTER ROLE {RLS_ROLE} NOLOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE;
        END IF;
    END $$;
    """,
    f"GRANT USAGE ON SCHEMA public TO {RLS_ROLE}",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RLS_ROLE}",
    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {RLS_ROLE}",
    "ALTER TABLE links ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE links FORCE ROW LEVEL SECURITY",
    "DROP POLICY IF EXISTS links_select_policy ON links",
    "DROP POLICY IF EXISTS links_insert_policy ON links",
    "DROP POLICY IF EXISTS links_update_policy ON links",
    "DROP POLICY IF EXISTS links_delete_policy ON links",
    f"""
    CREATE POLICY links_select_policy ON links
    FOR SELECT TO {RLS_ROLE}
    USING (
        {_ACTIVE_USER_PREDICATE}
        AND EXISTS (
            SELECT 1
            FROM workspaces w
            WHERE w.id = links.workspace_id
              AND w.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
        )
        AND (
            current_setting('app.user_role', true) IN ('admin', 'coordinator')
            OR EXISTS (
                SELECT 1
                FROM workspace_members wm
                WHERE wm.workspace_id = links.workspace_id
                  AND wm.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
            )
            OR (
                current_setting('app.user_role', true) = 'viewer'
                AND links.deleted_at IS NULL
                AND EXISTS (
                    SELECT 1
                    FROM link_shares ls
                    WHERE ls.link_id = links.id
                      AND ls.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
                      AND (ls.expires_at IS NULL OR ls.expires_at > NOW())
                )
            )
        )
    )
    """,
    f"""
    CREATE POLICY links_insert_policy ON links
    FOR INSERT TO {RLS_ROLE}
    WITH CHECK (
        {_ACTIVE_USER_PREDICATE}
        AND current_setting('app.user_role', true) IN ('admin', 'coordinator', 'member')
        AND links.created_by = NULLIF(current_setting('app.user_id', true), '')::integer
        AND EXISTS (
            SELECT 1
            FROM workspaces w
            WHERE w.id = links.workspace_id
              AND w.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
        )
        AND (
            current_setting('app.user_role', true) IN ('admin', 'coordinator')
            OR EXISTS (
                SELECT 1
                FROM workspace_members wm
                WHERE wm.workspace_id = links.workspace_id
                  AND wm.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
            )
        )
    )
    """,
    f"""
    CREATE POLICY links_update_policy ON links
    FOR UPDATE TO {RLS_ROLE}
    USING (
        {_ACTIVE_USER_PREDICATE}
        AND EXISTS (
            SELECT 1
            FROM workspaces w
            WHERE w.id = links.workspace_id
              AND w.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
        )
        AND (
            current_setting('app.user_role', true) IN ('admin', 'coordinator')
            OR (
                current_setting('app.user_role', true) = 'member'
                AND links.created_by = NULLIF(current_setting('app.user_id', true), '')::integer
                AND EXISTS (
                    SELECT 1
                    FROM workspace_members wm
                    WHERE wm.workspace_id = links.workspace_id
                      AND wm.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
                )
            )
        )
    )
    WITH CHECK (
        {_ACTIVE_USER_PREDICATE}
        AND EXISTS (
            SELECT 1
            FROM workspaces w
            WHERE w.id = links.workspace_id
              AND w.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
        )
        AND (
            current_setting('app.user_role', true) IN ('admin', 'coordinator')
            OR (
                current_setting('app.user_role', true) = 'member'
                AND links.created_by = NULLIF(current_setting('app.user_id', true), '')::integer
                AND EXISTS (
                    SELECT 1
                    FROM workspace_members wm
                    WHERE wm.workspace_id = links.workspace_id
                      AND wm.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
                )
            )
        )
    )
    """,
    f"""
    CREATE POLICY links_delete_policy ON links
    FOR DELETE TO {RLS_ROLE}
    USING (
        {_ACTIVE_USER_PREDICATE}
        AND EXISTS (
            SELECT 1
            FROM workspaces w
            WHERE w.id = links.workspace_id
              AND w.tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::integer
        )
        AND (
            current_setting('app.user_role', true) IN ('admin', 'coordinator')
            OR (
                current_setting('app.user_role', true) = 'member'
                AND links.created_by = NULLIF(current_setting('app.user_id', true), '')::integer
                AND EXISTS (
                    SELECT 1
                    FROM workspace_members wm
                    WHERE wm.workspace_id = links.workspace_id
                      AND wm.user_id = NULLIF(current_setting('app.user_id', true), '')::integer
                )
            )
        )
    )
    """,
)


def ensure_links_rls(target_engine) -> None:
    """Idempotently create the non-bypass RLS role and `links` policies on PostgreSQL."""
    if target_engine.dialect.name != "postgresql":
        return
    with target_engine.begin() as conn:
        for stmt in _SETUP_RLS_STATEMENTS:
            conn.execute(text(stmt))


def apply_rls_context(db: Session, user) -> None:
    """Switch the current PostgreSQL transaction to `snip_app` with the user's RLS identity."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    db.execute(text(f"SET LOCAL ROLE {RLS_ROLE}"))
    db.execute(text("SELECT set_config('app.tenant_id', :tenant_id, true)"), {"tenant_id": str(user.tenant_id)})
    db.execute(text("SELECT set_config('app.user_id', :user_id, true)"), {"user_id": str(user.id)})
    db.execute(text("SELECT set_config('app.user_role', :user_role, true)"), {"user_role": str(user.role)})
