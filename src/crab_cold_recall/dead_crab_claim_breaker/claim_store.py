"""SQLite WAL store for aggregated per-lane dead-crab claim observations."""

from __future__ import annotations

from typing import Iterable

from crab_cold_recall.core.crab_wal_db import CrabWalDatabase
from crab_cold_recall.dead_crab_claim_breaker.contracts import RouteClaimSample
from crab_cold_recall.heatwave_embargo_gate.contracts import parse_route_key


class RouteClaimStore:
    """Persist cumulative claim/shipment aggregates keyed by ``route_key``.

    Aggregates live in the same WAL database as policy revisions and the recall
    ledger so claim ingestion, policy publication, and recall reads share one
    durable, thread-safe persistence boundary.
    """

    def __init__(self, db: CrabWalDatabase) -> None:
        self._db = db
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._db.immediate_transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crab_route_claim_samples (
                    route_key TEXT PRIMARY KEY,
                    lake_origin TEXT NOT NULL,
                    dest_city TEXT NOT NULL,
                    claim_count INTEGER NOT NULL DEFAULT 0,
                    shipment_count INTEGER NOT NULL DEFAULT 0,
                    last_occurred_at_utc TEXT NOT NULL DEFAULT '',
                    updated_at_utc TEXT NOT NULL
                );
                """
            )

    def upsert_samples(
        self,
        samples: Iterable[RouteClaimSample],
        *,
        mode: str = "add",
    ) -> int:
        """Insert or accumulate route samples.

        ``mode="add"`` (default) adds the supplied counts onto existing
        aggregates; ``mode="replace"`` overwrites the lane totals.
        """
        sample_list = list(samples)
        if mode not in ("add", "replace"):
            raise ValueError(f"Unknown upsert mode: {mode!r} (expected 'add' or 'replace')")
        from crab_cold_recall.dead_crab_claim_breaker.risk_model import utc_now_stamp

        now = utc_now_stamp()
        with self._db.immediate_transaction() as conn:
            for sample in sample_list:
                if mode == "add":
                    conn.execute(
                        """
                        INSERT INTO crab_route_claim_samples (
                            route_key, lake_origin, dest_city,
                            claim_count, shipment_count,
                            last_occurred_at_utc, updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(route_key) DO UPDATE SET
                            claim_count = crab_route_claim_samples.claim_count + excluded.claim_count,
                            shipment_count = crab_route_claim_samples.shipment_count + excluded.shipment_count,
                            last_occurred_at_utc = MAX(
                                crab_route_claim_samples.last_occurred_at_utc,
                                excluded.last_occurred_at_utc
                            ),
                            updated_at_utc = excluded.updated_at_utc;
                        """,
                        (
                            sample.route_key,
                            sample.lake_origin,
                            sample.dest_city,
                            sample.claim_count,
                            sample.shipment_count,
                            sample.occurred_at_utc,
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO crab_route_claim_samples (
                            route_key, lake_origin, dest_city,
                            claim_count, shipment_count,
                            last_occurred_at_utc, updated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(route_key) DO UPDATE SET
                            lake_origin = excluded.lake_origin,
                            dest_city = excluded.dest_city,
                            claim_count = excluded.claim_count,
                            shipment_count = excluded.shipment_count,
                            last_occurred_at_utc = excluded.last_occurred_at_utc,
                            updated_at_utc = excluded.updated_at_utc;
                        """,
                        (
                            sample.route_key,
                            sample.lake_origin,
                            sample.dest_city,
                            sample.claim_count,
                            sample.shipment_count,
                            sample.occurred_at_utc,
                            now,
                        ),
                    )
        return len(sample_list)

    def all_samples(self) -> tuple[RouteClaimSample, ...]:
        """Return all persisted lane aggregates ordered by route key."""
        with self._db.read_session() as conn:
            rows = conn.execute(
                """
                SELECT route_key, lake_origin, dest_city, claim_count, shipment_count,
                       last_occurred_at_utc
                FROM crab_route_claim_samples
                ORDER BY route_key ASC;
                """
            ).fetchall()
        return tuple(
            RouteClaimSample(
                lake_origin=str(row["lake_origin"]),
                dest_city=str(row["dest_city"]),
                claim_count=int(row["claim_count"]),
                shipment_count=int(row["shipment_count"]),
                occurred_at_utc=str(row["last_occurred_at_utc"] or ""),
            )
            for row in rows
        )

    def reset_routes(self, route_keys: Iterable[str] | None = None) -> int:
        """Delete aggregates for the given lanes (or every lane when None)."""
        keys = tuple(str(key).strip() for key in (route_keys or ()) if str(key).strip())
        with self._db.immediate_transaction() as conn:
            if not keys:
                cursor = conn.execute("DELETE FROM crab_route_claim_samples;")
            else:
                deleted = 0
                for key in keys:
                    # Accept either a full route key or a bare lake/city fragment.
                    if "->" in key:
                        lake, city = parse_route_key(key)
                        cursor = conn.execute(
                            "DELETE FROM crab_route_claim_samples WHERE route_key = ?;",
                            (f"{lake}->{city}",),
                        )
                    else:
                        cursor = conn.execute(
                            """
                            DELETE FROM crab_route_claim_samples
                            WHERE route_key LIKE ? OR lake_origin = ? OR dest_city = ?;
                            """,
                            (f"%->{key}", key, key),
                        )
                    deleted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
                return deleted
        return 0
