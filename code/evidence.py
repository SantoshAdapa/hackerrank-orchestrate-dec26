"""Read-only, case-scoped tools for the kickoff data."""

import csv
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path


TABLES = (
    "ads", "case_scopes", "delivery_report", "outcome_reports",
    "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics",
)


def requests_from(path):
    with Path(path).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@dataclass
class CaseEvidence:
    brief: str
    scopes: list
    deliveries: list
    outcomes: list
    secondary: list
    limits: list
    tests: list
    segments: list
    references: list
    creatives: list
    tool_calls: list


class EvidenceStore:
    def __init__(self, dataset):
        self.dataset = Path(dataset).resolve()
        self.connection = sqlite3.connect(":memory:", uri=True)
        self.connection.row_factory = sqlite3.Row
        for name in TABLES:
            path = self.dataset / f"{name}.sqlite"
            self.connection.execute(
                f"ATTACH DATABASE ? AS {name}",
                (path.as_uri() + "?mode=ro&immutable=1",),
            )
        self.briefs = {}
        self.brief_paths = {}
        for path in sorted((self.dataset / "campaign_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            identifier = re.search(r"\*\*Campaign ID\*\*\s+`([^`]+)`", text)
            if identifier:
                if identifier[1] in self.briefs:
                    raise ValueError(f"Duplicate brief for {identifier[1]}")
                self.briefs[identifier[1]] = text
                self.brief_paths[identifier[1]] = path.relative_to(self.dataset).as_posix()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def rows(self, sql, params=()):
        return [dict(row) for row in self.connection.execute(sql, params)]

    def case(self, request):
        case_id, cutoff = request["case_id"], request["as_of"]
        campaign = request["campaign_id"]
        tool_calls = []

        def record(tool, source, key, result, **inputs):
            tool_calls.append({"tool": tool, "source": source, "case_id": case_id, "as_of": cutoff,
                               "inputs": inputs, "returned_record_ids": [row[key] for row in result],
                               "row_count": len(result)})
            return result

        record("get_brief", self.brief_paths[campaign], "campaign_id", [{"campaign_id": campaign}], campaign_id=campaign)
        scopes = self.rows(
            "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
            (case_id,),
        )
        record("get_scopes", "case_scopes.sqlite", "scope_id", scopes, case_id_filter=case_id)
        deliveries = self.rows(
            """
            SELECT d.*, a.campaign_id, a.ad_source, a.ad_copy, a.cta, a.media_path, a.brand
            FROM delivery_report d JOIN case_scopes s USING(scope_id) JOIN ads a USING(ad_id)
            WHERE s.case_id = ? AND d.delivery_date <= ?
            ORDER BY d.delivery_date, d.delivery_id
            """,
            (case_id, cutoff),
        )
        record("get_deliveries", "delivery_report.sqlite + case_scopes.sqlite + ads.sqlite",
               "delivery_id", deliveries, scope_ids=[s["scope_id"] for s in scopes], delivered_by=cutoff)
        explicit_ids = sorted(set(re.findall(r"\bdelivery_\d+\b", request["question"])))
        references = []
        unknown_ids = {x for x in explicit_ids if x not in {d["delivery_id"] for d in deliveries}}
        catalog_brands = self.rows("SELECT DISTINCT brand FROM ads WHERE campaign_id=? AND ad_source='peer' ORDER BY brand",
                                   (campaign,))
        record("list_peer_brands", "ads.sqlite", "brand", catalog_brands, campaign_id=campaign)
        named_brands = {
            a["brand"] for a in catalog_brands
            if re.search(r"(?<!\w)" + re.escape(a["brand"]) + r"(?!\w)", request["question"], re.I)
        }
        if unknown_ids or named_brands:
            placeholders = ",".join("?" for _ in unknown_ids)
            brands = ",".join("?" for _ in named_brands)
            references = self.rows(
                f"""
                SELECT d.*, a.campaign_id, a.ad_source, a.ad_copy, a.cta, a.media_path, a.brand,
                       s.region, s.audience, s.language, s.channel, s.platform
                FROM delivery_report d JOIN ads a USING(ad_id) JOIN case_scopes s USING(scope_id)
                WHERE (d.delivery_id IN ({placeholders}) OR
                       (a.ad_source='peer' AND a.brand IN ({brands})))
                  AND d.delivery_date <= ? AND a.campaign_id = ?
                ORDER BY d.delivery_id
                """,
                (*sorted(unknown_ids), *sorted(named_brands), cutoff, request["campaign_id"]),
            )
        record("get_reference_deliveries", "delivery_report.sqlite + ads.sqlite + case_scopes.sqlite",
               "delivery_id", references, explicit_delivery_ids=sorted(unknown_ids), peer_brands=sorted(named_brands),
               campaign_id=campaign, delivered_by=cutoff, query_executed=bool(unknown_ids or named_brands))
        ids = sorted({d["delivery_id"] for d in deliveries + references})
        slots = ",".join("?" for _ in ids)

        def dated(tool, table, key, order_by=None):
            result = self.rows(
                f"SELECT * FROM {table} WHERE delivery_id IN ({slots}) AND reported_on <= ? "
                f"ORDER BY reported_on, {order_by or key}",
                (*ids, cutoff),
            ) if ids else []
            return record(tool, f"{table}.sqlite", key, result, delivery_ids=ids, published_by=cutoff,
                          query_executed=bool(ids))

        outcomes = dated("get_outcomes", "outcome_reports", "report_id")
        secondary = dated("get_secondary", "secondary_reports", "report_id")

        limits = self.rows(
            """
            SELECT l.* FROM ad_limits l JOIN case_scopes s USING(scope_id)
            WHERE s.case_id = ? AND l.reported_on <= ? AND l.effective_on <= ?
            ORDER BY effective_on, reported_on, limit_id
            """,
            (case_id, cutoff, cutoff),
        )
        record("get_limits", "ad_limits.sqlite + case_scopes.sqlite", "limit_id", limits,
               scope_ids=[s["scope_id"] for s in scopes], published_by=cutoff, effective_by=cutoff)
        creative_ids = sorted({d["ad_id"] for d in deliveries + references})
        marks = ",".join("?" for _ in creative_ids)
        creatives = self.rows(f"SELECT * FROM ads WHERE ad_id IN ({marks}) ORDER BY ad_id",
                              creative_ids) if creative_ids else []
        record("lookup_creatives", "ads.sqlite", "ad_id", creatives, ad_ids=creative_ids,
               from_deliveries=ids, catalog_has_publication_dates=False, query_executed=bool(creative_ids))
        return CaseEvidence(
            self.briefs[campaign], scopes, deliveries, outcomes, secondary, limits,
            dated("get_comparisons", "ab_tests", "comparison_id", "comparison_id, arm_id, delivery_id"),
            dated("get_served_segments", "video_segment_metrics", "segment_report_id"),
            references, creatives, tool_calls,
        )
