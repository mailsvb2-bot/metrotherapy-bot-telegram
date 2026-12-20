"""Price revisions for the existing practice package catalog, not new products."""
from __future__ import annotations

from dataclasses import dataclass, replace

from services.practice_token_contract import (
    PracticePackage,
    package_by_id as catalog_package,
    public_practice_packages as catalog_packages,
    telegram_stars_price as catalog_stars_price,
    telegram_stars_pricing_mode,
)


@dataclass(frozen=True)
class PackagePrice:
    revision: int
    rub: int
    xtr: int


def price_snapshot() -> dict[str, PackagePrice]:
    from services.db import get_db_ro

    with get_db_ro() as conn:
        rows = conn.execute(
            """
            SELECT h.package_id, h.revision, h.price_rub, h.price_xtr
            FROM practice_package_price_history h
            WHERE h.revision = (
                SELECT MAX(previous.revision) FROM practice_package_price_history previous
                WHERE previous.package_id = h.package_id
            )
            """
        ).fetchall()
    return {
        str(row["package_id"]): PackagePrice(int(row["revision"]), int(row["price_rub"]), int(row["price_xtr"]))
        for row in rows
    }


def package_by_id(package_id: str | None) -> PracticePackage:
    package = catalog_package(package_id)
    if not package.public:
        return package
    price = price_snapshot().get(package.package_id)
    return replace(package, price_rub=price.rub, price_xtr=price.xtr) if price else package


def public_practice_packages() -> tuple[PracticePackage, ...]:
    prices = price_snapshot()
    return tuple(
        replace(package, price_rub=price.rub, price_xtr=price.xtr)
        if (price := prices.get(package.package_id)) else package
        for package in catalog_packages()
    )


def current_price(package_id: str, *, prices: dict[str, PackagePrice] | None = None) -> PackagePrice:
    package = catalog_package(package_id)
    if not package.public:
        raise ValueError("practice_price_requires_public_package")
    current = (price_snapshot() if prices is None else prices).get(package_id)
    if current is None:
        return PackagePrice(0, package.price_rub, catalog_stars_price(package_id))
    if telegram_stars_pricing_mode() == "buyer_parity":
        return replace(current, xtr=catalog_stars_price(package_id, price_rub=current.rub))
    return current


def telegram_stars_price(package_id: str | None) -> int:
    package = catalog_package(package_id)
    return current_price(package.package_id).xtr if package.public else catalog_stars_price(package_id)


def change_price(
    package_id: str, *, expected: PackagePrice, rub: int, xtr: int, changed_by: int
) -> bool:
    if telegram_stars_pricing_mode() != "explicit":
        raise ValueError("practice_price_requires_explicit_stars")
    if not (1 <= rub <= 1_000_000 and 1 <= xtr <= 100_000 and changed_by > 0):
        raise ValueError("practice_price_out_of_range")
    if current_price(package_id) != expected or (rub, xtr) == (expected.rub, expected.xtr):
        return False

    from services.db import db

    # Atomic for two administrators in different workers, including the first
    # edit. The winning revision is both the catalog override and audit entry.
    with db() as conn:
        return conn.execute(
            """
            INSERT INTO practice_package_price_history
                (package_id, revision, old_rub, old_xtr, price_rub, price_xtr, changed_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (package_id, revision) DO NOTHING
            RETURNING revision
            """,
            (package_id, expected.revision + 1, expected.rub, expected.xtr, rub, xtr, changed_by),
        ).fetchone() is not None



def recent_price_changes() -> list[str]:
    from services.db import get_db_ro

    with get_db_ro() as conn:
        rows = conn.execute(
            """
            SELECT package_id, old_rub, old_xtr, price_rub, price_xtr, changed_by, changed_at
            FROM practice_package_price_history
            ORDER BY changed_at DESC, revision DESC, package_id ASC LIMIT 12
            """
        ).fetchall()
    return [
        f"{str(row['changed_at'])[:19]} · {catalog_package(row['package_id']).title}: "
        f"{row['old_rub']} → {row['price_rub']} ₽, {row['old_xtr']} → {row['price_xtr']} Stars · ID {row['changed_by']}"
        for row in rows
    ]
