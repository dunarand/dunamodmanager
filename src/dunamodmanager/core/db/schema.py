"""Database schema definitions and index initialization."""

import logging
import sqlite3
import time

from dunamodmanager.core.constants.database import (
    CURRENT_SCHEMA_VERSION,
    SQLITE_BUSY_TIMEOUT_MS,
)
from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


def _init_pragmas(conn: sqlite3.Connection) -> None:
    """Initialize database PRAGMA settings for performance and concurrency."""
    # Concurrent journal-mode upgrades can return SQLITE_BUSY immediately,
    # even with a busy handler installed. Retry only that lock until its deadline.
    timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            break
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            error_code = getattr(exc, "sqlite_errorcode", None)
            primary_code = (error_code & 0xFF) if isinstance(error_code, int) else None
            if primary_code != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")


def create_tables(conn: sqlite3.Connection) -> None:
    """Create all core database tables if they do not exist."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_identities (
            mod_uid TEXT NOT NULL PRIMARY KEY,
            game_domain TEXT NOT NULL
                CHECK(game_domain != '' AND game_domain = lower(trim(game_domain))),
            source TEXT NOT NULL CHECK(source IN ('nexus', 'thunderstore', 'github', 'offsite')),
            provider_mod_id TEXT COLLATE NOCASE,
            UNIQUE (game_domain, source, provider_mod_id),
            UNIQUE (game_domain, mod_uid),
            CHECK (
                (source = 'offsite' AND provider_mod_id IS NULL)
                OR (source != 'offsite' AND provider_mod_id IS NOT NULL
                    AND length(provider_mod_id) > 0 AND provider_mod_id = trim(provider_mod_id))
            )
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_reference_bindings (
            game_domain TEXT NOT NULL,
            reference_key TEXT NOT NULL CHECK(length(reference_key) > 0),
            mod_uid TEXT NOT NULL,
            PRIMARY KEY (game_domain, reference_key),
            FOREIGN KEY (game_domain, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 1. mod_metadata
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_metadata (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            name TEXT,
            version TEXT,
            author TEXT,
            description TEXT,
            picture_url TEXT,
            category_id INTEGER,
            updated_timestamp INTEGER,
            contains_adult_content INTEGER DEFAULT 0,
            custom_url TEXT,
            PRIMARY KEY (mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 2. mod_files
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_files (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            file_id TEXT NOT NULL,
            name TEXT,
            version TEXT,
            category_id INTEGER,
            category_name TEXT,
            size_kb INTEGER,
            uploaded_timestamp INTEGER,
            original_category TEXT,
            tag_name TEXT,
            PRIMARY KEY (game_id, mod_uid, file_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 3. mod_file_updates
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_file_updates (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            old_file_id TEXT NOT NULL,
            new_file_id TEXT NOT NULL,
            old_file_name TEXT,
            new_file_name TEXT,
            uploaded_timestamp INTEGER,
            PRIMARY KEY (game_id, mod_uid, old_file_id, new_file_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 4. game_categories
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS game_categories (
            game_id TEXT NOT NULL,
            category_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY (game_id, category_id)
        )
        """
    )

    # 5. local_files
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS local_files (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            file_name TEXT NOT NULL,
            status TEXT,
            PRIMARY KEY (game_id, file_name),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 6. mod_user_options
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_user_options (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT 'Unknown',
            active_file_name TEXT,
            PRIMARY KEY (game_id, mod_uid, title),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 7. downloaded_archives
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS downloaded_archives (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            file_id TEXT NOT NULL,
            file_name TEXT NOT NULL,
            file_size INTEGER,
            md5_hash TEXT,
            downloaded_timestamp INTEGER,
            status TEXT DEFAULT 'Completed',
            PRIMARY KEY (game_id, mod_uid, file_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 8. mod_ignored_repairs
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_ignored_repairs (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            rel_path TEXT NOT NULL DEFAULT '*',
            PRIMARY KEY (game_id, mod_uid, rel_path),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 9. mod_requirements & dlc
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_requirements (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            req_mod_uid TEXT NOT NULL,
            req_mod_name TEXT,
            notes TEXT,
            url TEXT,
            is_external INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (game_id, mod_uid, req_mod_uid, is_external),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, req_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_dlc_requirements (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            dlc_id TEXT NOT NULL,
            dlc_name TEXT,
            notes TEXT,
            PRIMARY KEY (game_id, mod_uid, dlc_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 10. mod_requirement_overrides
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_requirement_overrides (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            req_mod_uid TEXT NOT NULL,
            is_ignored INTEGER NOT NULL DEFAULT 0,
            is_optional INTEGER NOT NULL DEFAULT 0,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            replacement_mod_uid TEXT,
            replacement_mod_name TEXT,
            PRIMARY KEY (game_id, mod_uid, req_mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, req_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid),
            FOREIGN KEY (game_id, replacement_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid)
        )
        """
    )

    # 11. mod_dependency_aliases
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_dependency_aliases (
            game_id TEXT NOT NULL,
            source_mod_uid TEXT NOT NULL,
            target_mod_uid TEXT NOT NULL,
            target_mod_name TEXT,
            is_global INTEGER NOT NULL DEFAULT 1,
            scoped_mod_uid TEXT,
            notes TEXT,
            alias_id INTEGER PRIMARY KEY,
            CHECK ((is_global = 1 AND scoped_mod_uid IS NULL)
                OR (is_global = 0 AND scoped_mod_uid IS NOT NULL)),
            FOREIGN KEY (game_id, source_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, target_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, scoped_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 12. custom_mod_requirements
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS custom_mod_requirements (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            req_mod_uid TEXT NOT NULL,
            req_mod_name TEXT,
            notes TEXT,
            url TEXT,
            is_optional INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (game_id, mod_uid, req_mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, req_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid)
        )
        """
    )

    # 13. mod_framework_overrides
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_framework_overrides (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            is_framework INTEGER NOT NULL,
            PRIMARY KEY (game_id, mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 14. mod_requirements_sync
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_requirements_sync (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            synced_timestamp INTEGER NOT NULL,
            PRIMARY KEY (game_id, mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 15. mod_ignored_updates
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_ignored_updates (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            ignored_version TEXT,
            ignored_timestamp INTEGER NOT NULL,
            PRIMARY KEY (game_id, mod_uid),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 16. mod_profiles
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_profiles (
            game_id TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 0,
            created_timestamp INTEGER NOT NULL,
            updated_timestamp INTEGER NOT NULL,
            PRIMARY KEY (game_id, profile_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_profile_states (
            game_id TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            file_name TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (game_id, profile_id, file_name),
            FOREIGN KEY (game_id, profile_id)
                REFERENCES mod_profiles(game_id, profile_id) ON DELETE CASCADE,
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 17. user_tags
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_tags (
            game_id TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#3584e4',
            description TEXT DEFAULT '',
            is_hidden INTEGER NOT NULL DEFAULT 0,
            is_system INTEGER NOT NULL DEFAULT 0,
            is_internal INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (game_id, tag_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_tags (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            PRIMARY KEY (game_id, mod_uid, tag_id),
            FOREIGN KEY (game_id, tag_id)
                REFERENCES user_tags(game_id, tag_id) ON DELETE CASCADE,
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 18. cleanup_queue (Deferred Background Garbage Collection)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cleanup_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id TEXT NOT NULL,
            mod_uid TEXT,
            item_type TEXT NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            error_message TEXT
        )
        """
    )

    # 19. mod_activity_feed
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_activity_feed (
            activity_uid TEXT NOT NULL PRIMARY KEY,
            file_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            game_id TEXT NOT NULL,
            mod_title TEXT NOT NULL,
            file_name TEXT NOT NULL,
            version TEXT,
            category_name TEXT,
            category_id INTEGER,
            file_size INTEGER DEFAULT 0,
            description TEXT,
            uploaded_timestamp INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_dismissed INTEGER DEFAULT 0,
            UNIQUE (mod_uid, file_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS registered_tools (
            tool_id TEXT NOT NULL,
            game_id TEXT NOT NULL,
            mod_uid TEXT,
            name TEXT NOT NULL,
            description TEXT,
            icon_name TEXT,
            executable_path TEXT NOT NULL,
            working_dir TEXT,
            command_args TEXT,
            runner_type TEXT NOT NULL DEFAULT 'proton',
            deployment_strategy TEXT NOT NULL DEFAULT 'isolated',
            is_pre_launch INTEGER NOT NULL DEFAULT 0,
            is_post_launch INTEGER NOT NULL DEFAULT 0,
            created_timestamp INTEGER NOT NULL,
            updated_timestamp INTEGER NOT NULL,
            PRIMARY KEY (game_id, tool_id),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_deploy_order (
            game_id TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'BODY',
            tier_index INTEGER NOT NULL DEFAULT 0,
            order_index INTEGER NOT NULL,
            PRIMARY KEY (game_id, profile_id, mod_uid),
            FOREIGN KEY (game_id, profile_id)
                REFERENCES mod_profiles(game_id, profile_id) ON DELETE CASCADE,
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS plugin_load_order (
            game_id TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            plugin_name TEXT NOT NULL,
            load_index INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            mod_uid TEXT,
            tier TEXT NOT NULL DEFAULT 'BODY',
            PRIMARY KEY (game_id, profile_id, plugin_name),
            FOREIGN KEY (game_id, profile_id)
                REFERENCES mod_profiles(game_id, profile_id) ON DELETE CASCADE,
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_overwrites (
            game_id TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            dominant_mod_uid TEXT NOT NULL,
            subordinate_mod_uid TEXT NOT NULL,
            dominant_component TEXT NOT NULL DEFAULT '',
            subordinate_component TEXT NOT NULL DEFAULT '',
            created_timestamp INTEGER NOT NULL,
            PRIMARY KEY (game_id, profile_id, dominant_mod_uid, subordinate_mod_uid,
                         dominant_component, subordinate_component),
            FOREIGN KEY (game_id, profile_id)
                REFERENCES mod_profiles(game_id, profile_id) ON DELETE CASCADE,
            FOREIGN KEY (game_id, dominant_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
            FOREIGN KEY (game_id, subordinate_mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )

    # 19. mod_staging_recipes
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mod_staging_recipes (
            game_id TEXT NOT NULL,
            mod_uid TEXT NOT NULL,
            profile_id TEXT NOT NULL DEFAULT '',
            variant_key TEXT NOT NULL DEFAULT '',
            recipe_type TEXT NOT NULL,
            recipe_data TEXT NOT NULL,
            archive_hash TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (game_id, mod_uid, profile_id, variant_key),
            FOREIGN KEY (game_id, mod_uid)
                REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE
        )
        """
    )


def create_indexes(conn: sqlite3.Connection) -> None:
    """Create all secondary performance indexes if they do not exist."""
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_cleanup_queue_status
        ON cleanup_queue(status)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_dependency_alias_scope
        ON mod_dependency_aliases (
            game_id, source_mod_uid, target_mod_uid, is_global, COALESCE(scoped_mod_uid, '')
        )
        """
    )
    # Older writers could activate the default while a custom profile was active.
    # Preserve all profiles and their state when installing the uniqueness constraint.
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'index' "
        "AND name = 'idx_mod_profiles_single_active'"
    ).fetchone():
        conn.execute(
            """
            UPDATE mod_profiles SET is_active = 0 WHERE rowid IN (
                SELECT rowid FROM (
                    SELECT rowid, ROW_NUMBER() OVER (
                        PARTITION BY game_id
                        ORDER BY (profile_id = 'default'), updated_timestamp DESC, profile_id
                    ) AS position
                    FROM mod_profiles WHERE is_active = 1
                ) WHERE position > 1
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX idx_mod_profiles_single_active "
            "ON mod_profiles(game_id) WHERE is_active = 1"
        )
    secondary_indexes = [
        ("idx_mod_req_game_req_id", "mod_requirements(game_id, req_mod_uid)"),
        ("idx_mod_req_overrides_req_id", "mod_requirement_overrides(game_id, req_mod_uid)"),
        ("idx_custom_req_game_req_id", "custom_mod_requirements(game_id, req_mod_uid)"),
        (
            "idx_dep_aliases_global",
            "mod_dependency_aliases(game_id, is_global, source_mod_uid)",
        ),
        (
            "idx_dep_aliases_target",
            "mod_dependency_aliases(game_id, target_mod_uid)",
        ),
        ("idx_local_files_status", "local_files(game_id, status)"),
        ("idx_local_files_game_mod", "local_files(game_id, mod_uid)"),
        ("idx_downloaded_archives_game_file", "downloaded_archives(game_id, file_name)"),
        ("idx_mod_metadata_game", "mod_metadata(game_id)"),
        ("idx_profile_states_mod", "mod_profile_states(game_id, mod_uid)"),
        ("idx_mod_tags_tag", "mod_tags(game_id, tag_id)"),
        ("idx_plugin_load_order_mod", "plugin_load_order(game_id, mod_uid)"),
        ("idx_activity_mod", "mod_activity_feed(game_id, mod_uid)"),
        (
            "idx_activity_game_dismissed",
            "mod_activity_feed(game_id, is_dismissed, uploaded_timestamp DESC)",
        ),
        ("idx_reference_bindings_mod", "mod_reference_bindings(game_domain, mod_uid)"),
        ("idx_dep_aliases_scope", "mod_dependency_aliases(game_id, scoped_mod_uid)"),
        (
            "idx_req_overrides_replacement",
            "mod_requirement_overrides(game_id, replacement_mod_uid)",
        ),
        ("idx_overwrites_dominant", "mod_overwrites(game_id, dominant_mod_uid)"),
        ("idx_overwrites_subordinate", "mod_overwrites(game_id, subordinate_mod_uid)"),
        ("idx_registered_tools_mod", "registered_tools(game_id, mod_uid)"),
        ("idx_deploy_order_lookup", "mod_deploy_order(game_id, profile_id, order_index)"),
        ("idx_plugin_load_order_pos", "plugin_load_order(game_id, profile_id, load_index)"),
        ("idx_deploy_order_tier", "mod_deploy_order(game_id, profile_id, tier, tier_index)"),
        ("idx_deploy_order_mod", "mod_deploy_order(game_id, mod_uid)"),
        (
            "idx_mod_overwrites_lookup",
            "mod_overwrites(game_id, profile_id, dominant_mod_uid)",
        ),
        (
            "idx_mod_overwrites_subordinate",
            "mod_overwrites(game_id, profile_id, subordinate_mod_uid)",
        ),
    ]
    for idx_name, idx_target in secondary_indexes:
        conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_target}")
    # These indexes duplicate a primary-key prefix on the supported baseline schema.
    for name in (
        "idx_downloaded_archives_game",
        "idx_mod_files_game_mod",
        "idx_mod_updates_game_mod",
        "idx_mod_profile_states_game",
        "idx_mod_tags_game_mod",
        "idx_registered_tools_game",
        "idx_staging_recipes_lookup",
    ):
        conn.execute(f"DROP INDEX IF EXISTS {name}")


def init_schema(connection_mgr: ConnectionManager) -> None:
    """Create the current baseline schema without converting older database layouts."""
    from dunamodmanager.core.db.read_only import validate_schema

    table_count = (
        "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    with connection_mgr.get_connection() as conn:
        # Reject an unsupported database before changing its persistent journal mode.
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal" and (
            conn.execute(table_count).fetchone()[0]
            or conn.execute("PRAGMA user_version").fetchone()[0]
        ):
            validate_schema(conn)
        _init_pragmas(conn)
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if conn.execute(table_count).fetchone()[0] or version:
            validate_schema(conn)
        else:
            create_tables(conn)
        if version == 0:
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION};")
            logger.debug(
                "Initialized baseline database schema at user_version=%d", CURRENT_SCHEMA_VERSION
            )
        # Optional recovery state is additive to the existing baseline.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS game_removal_journal "
            "(position INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
        )
        # Optional provider provenance does not alter the supported baseline.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mod_metadata_provenance (
                game_id TEXT NOT NULL,
                mod_uid TEXT NOT NULL,
                placeholder INTEGER NOT NULL DEFAULT 0 CHECK(placeholder IN (0, 1)),
                adult_override INTEGER NOT NULL DEFAULT 0 CHECK(adult_override IN (0, 1)),
                PRIMARY KEY (game_id, mod_uid),
                FOREIGN KEY (game_id, mod_uid)
                    REFERENCES mod_identities(game_domain, mod_uid) ON DELETE CASCADE,
                FOREIGN KEY (mod_uid) REFERENCES mod_metadata(mod_uid) ON DELETE CASCADE
            )
            """
        )
        provenance_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(mod_metadata_provenance)").fetchall()
        }
        if "upstream_status" not in provenance_cols:
            conn.execute(
                "ALTER TABLE mod_metadata_provenance ADD COLUMN upstream_status TEXT DEFAULT NULL"
            )
        # Keep the read-only baseline compatible with libraries predating local versions.
        local_cols = {row[1] for row in conn.execute("PRAGMA table_info(local_files)")}
        if "local_version" not in local_cols:
            conn.execute("ALTER TABLE local_files ADD COLUMN local_version TEXT")
        override_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(mod_requirement_overrides)").fetchall()
        }
        if "is_optional_override" not in override_cols:
            conn.execute(
                "ALTER TABLE mod_requirement_overrides "
                "ADD COLUMN is_optional_override INTEGER DEFAULT NULL"
            )
            conn.execute(
                "UPDATE mod_requirement_overrides SET is_optional_override = 1 "
                "WHERE is_optional = 1"
            )
        create_indexes(conn)

    logger.debug("Database schema initialized at %s", connection_mgr.db_path)


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "create_indexes",
    "create_tables",
    "init_schema",
]
