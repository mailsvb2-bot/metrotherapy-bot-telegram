from __future__ import annotations

from scripts.postgres_restore_drill import _reset_target_database, _target_url


def cleanup_restore_drill() -> None:
    target = _target_url()
    _reset_target_database(target)
    print("POSTGRES_RESTORE_DRILL_CLEANUP_OK")


def main() -> int:
    cleanup_restore_drill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
