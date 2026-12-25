from services.migrations._helpers import mark_migration, migration_applied

NAME = "admin_ad_links_dimensions_v3"


def apply(conn) -> None:
    if migration_applied(conn, NAME):
        return
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(admin_ad_links)").fetchall()}
    if "dimensions_json" not in columns:
        conn.execute("ALTER TABLE admin_ad_links ADD COLUMN dimensions_json TEXT NOT NULL DEFAULT '{}'")
    mark_migration(conn, NAME)
