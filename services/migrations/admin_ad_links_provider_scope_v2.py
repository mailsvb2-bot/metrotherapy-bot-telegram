from services.migrations._helpers import mark_migration, migration_applied

NAME = "admin_ad_links_provider_scope_v2"


def apply(conn) -> None:
    if migration_applied(conn, NAME):
        return
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(admin_ad_links)").fetchall()}
    if "provider_scope" not in columns:
        conn.execute("ALTER TABLE admin_ad_links ADD COLUMN provider_scope TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_admin_ad_links_provider_scope "
        "ON admin_ad_links(provider_scope) WHERE provider_scope<>''"
    )
    mark_migration(conn, NAME)
