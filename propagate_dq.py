#!/usr/bin/env python3
"""
DQ Signal Propagation Script

Traverses Atlan lineage downstream from a BigQuery schema and propagates
Data Quality signals to Power BI Report and Dataset assets by:
  - Creating / overwriting announcements with a DQ failure summary
  - Updating the "Health Indicator > Health Status:" custom metadata on PowerBIReports

Usage:
    python propagate_dq.py [config.yaml]
"""

import sys
import logging
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from pyatlan.client.atlan import AtlanClient
from pyatlan.model.assets import Table, View, PowerBIReport, PowerBIDataset
from pyatlan.model.custom_metadata import CustomMetadataDict
from pyatlan.model.enums import LineageDirection, AnnouncementType
from pyatlan.model.fluent_search import FluentSearch
from pyatlan.model.lineage import LineageListRequest

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration dataclasses
# ---------------------------------------------------------------------------

@dataclass
class AtlanConfig:
    base_url: str
    api_key: str


@dataclass
class BigQueryConfig:
    connection_qualified_name: str
    database: str
    schema: str


@dataclass
class PropagationConfig:
    target_asset_types: list[str] = field(
        default_factory=lambda: ["PowerBIReport", "PowerBIDataset"]
    )
    lineage_depth: int = 10


@dataclass
class CustomMetadataConfig:
    group: str = "Health Indicator"
    property: str = "Health Status:"
    # Maps internal health labels to the enum values configured in your CM set
    health_status_map: dict[str, str] = field(default_factory=lambda: {
        "Healthy":   "Healthy",
        "Degraded":  "Degraded",
        "Unhealthy": "Critical",
        "Unknown":   "Unknown",
    })


@dataclass
class AppConfig:
    atlan: AtlanConfig
    bigquery: BigQueryConfig
    propagation: PropagationConfig
    custom_metadata: CustomMetadataConfig


def load_config(path: str) -> AppConfig:
    with open(path) as f:
        raw = yaml.safe_load(f)

    cm_raw = raw.get("custom_metadata", {})
    cm = CustomMetadataConfig(
        group=cm_raw.get("group", "Health Indicator"),
        property=cm_raw.get("property", "Health Status:"),
        health_status_map=cm_raw.get("health_status_map", CustomMetadataConfig().health_status_map),
    )

    return AppConfig(
        atlan=AtlanConfig(**raw["atlan"]),
        bigquery=BigQueryConfig(**raw["bigquery"]),
        propagation=PropagationConfig(**raw.get("propagation", {})),
        custom_metadata=cm,
    )


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------

@dataclass
class TableDQSummary:
    table_name: str
    qualified_name: str
    total_count: int
    failed_count: int
    passed_count: int
    failed_types: set[str] = field(default_factory=set)
    not_evaluated_types: set[str] = field(default_factory=set)

    @property
    def has_rules(self) -> bool:
        return self.total_count > 0

    @property
    def not_evaluated_count(self) -> int:
        return max(0, self.total_count - self.failed_count - self.passed_count)


class HealthStatus:
    HEALTHY   = "Healthy"
    DEGRADED  = "Degraded"
    UNHEALTHY = "Unhealthy"
    UNKNOWN   = "Unknown"


# ---------------------------------------------------------------------------
# Health determination
# ---------------------------------------------------------------------------

def determine_health(summaries: list[TableDQSummary]) -> str:
    """
    Healthy   — every upstream asset has DQ rules and every rule passes
    Degraded  — no failures, but at least one asset has no-rules or not-evaluated rules
    Unhealthy — at least one rule failure exists
    Unknown   — no DQ rules configured on ANY upstream asset
    """
    if not summaries:
        return HealthStatus.UNKNOWN

    tables_with_rules    = [s for s in summaries if s.has_rules]
    tables_without_rules = [s for s in summaries if not s.has_rules]

    # All assets have no rules at all
    if not tables_with_rules:
        return HealthStatus.UNKNOWN

    # Any failure anywhere → Unhealthy
    if any(s.failed_count > 0 for s in tables_with_rules):
        return HealthStatus.UNHEALTHY

    # No failures, but some assets have no DQ rules (unvalidated) or have
    # rules that weren't evaluated → Degraded
    if tables_without_rules or any(s.not_evaluated_count > 0 for s in tables_with_rules):
        return HealthStatus.DEGRADED

    return HealthStatus.HEALTHY


_HEALTH_TO_ANNOUNCEMENT_TYPE: dict[str, AnnouncementType] = {
    HealthStatus.UNHEALTHY: AnnouncementType.ISSUE,
    HealthStatus.DEGRADED:  AnnouncementType.WARNING,
    HealthStatus.HEALTHY:   AnnouncementType.INFORMATION,
    HealthStatus.UNKNOWN:   AnnouncementType.INFORMATION,
}


# ---------------------------------------------------------------------------
# Announcement builder
# ---------------------------------------------------------------------------

def build_announcement(summaries: list[TableDQSummary], health: str) -> tuple[str, str]:
    """Return (title, message) describing upstream DQ state."""
    title = f"DQ Health: {health}"

    lines = [
        f"**Upstream Data Quality Status: {health}**",
        "",
        "This asset is downstream of source tables whose data quality signals "
        "have been evaluated in Atlan. Below is a summary of the upstream DQ state.",
        "",
    ]

    failed_tables   = [s for s in summaries if s.failed_count > 0]
    not_eval_tables = [s for s in summaries if s.not_evaluated_count > 0 and s.failed_count == 0]
    no_rules_tables = [s for s in summaries if not s.has_rules]

    if failed_tables:
        lines.append("**Source Tables with DQ Failures:**")
        for s in failed_tables:
            detail = f"{s.failed_count} failed"
            if s.failed_types:
                detail += f" ({', '.join(sorted(s.failed_types))})"
            lines.append(f"- `{s.table_name}` — {detail}")
        lines.append("")

    if not_eval_tables:
        lines.append("**Source Tables with Unevaluated DQ Rules:**")
        for s in not_eval_tables:
            detail = f"{s.not_evaluated_count} not evaluated"
            if s.not_evaluated_types:
                detail += f" ({', '.join(sorted(s.not_evaluated_types))})"
            lines.append(f"- `{s.table_name}` — {detail}")
        lines.append("")

    if no_rules_tables:
        lines.append("**Source Tables with No DQ Rules Configured (unvalidated):**")
        for s in no_rules_tables:
            lines.append(f"- `{s.table_name}`")
        lines.append("")

    return title, "\n".join(lines)


# ---------------------------------------------------------------------------
# Propagator
# ---------------------------------------------------------------------------

_POWERBI_ASSET_CLASSES: dict[str, type] = {
    "PowerBIReport":  PowerBIReport,
    "PowerBIDataset": PowerBIDataset,
}


class DQPropagator:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.client = AtlanClient(
            base_url=config.atlan.base_url,
            api_key=config.atlan.api_key,
        )

    # --- Asset discovery ---

    def _schema_qn(self) -> str:
        bq = self.config.bigquery
        return f"{bq.connection_qualified_name}/{bq.database}/{bq.schema}"

    def fetch_tables(self) -> list:
        """Fetch Table and View assets from the configured schema."""
        schema_qn = self._schema_qn()
        logger.info("Searching for tables/views in schema: %s", schema_qn)

        request = (
            FluentSearch()
            .where(FluentSearch.active_assets())
            .where(FluentSearch.asset_types([Table, View]))
            .where(Table.SCHEMA_QUALIFIED_NAME.eq(schema_qn))
            .include_on_results(Table.NAME)
            .include_on_results(Table.QUALIFIED_NAME)
            .include_on_results(Table.GUID)
            .include_on_results(Table.ASSET_DQ_RULE_TOTAL_COUNT)
            .include_on_results(Table.ASSET_DQ_RULE_FAILED_COUNT)
            .include_on_results(Table.ASSET_DQ_RULE_PASSED_COUNT)
            .include_on_results(Table.ASSET_DQ_RULE_FAILED_RULE_TYPES)
            .include_on_results(Table.ASSET_DQ_RULE_ATTACHED_RULE_TYPES)
        )

        assets = list(request.execute(self.client))
        tables = [a for a in assets if a.type_name == "Table"]
        views  = [a for a in assets if a.type_name == "View"]
        logger.info("Found %d tables and %d views", len(tables), len(views))
        return assets

    # --- DQ summary extraction ---

    def build_dq_summary(self, table) -> TableDQSummary:
        """
        Read DQ aggregate attributes from a Table asset.

        pyatlan stores DQ summary data on `table.attributes` using the
        snake_case naming convention `asset_d_q_rule_*` (each capital
        letter in 'DQ' gets its own underscore prefix).
        """
        attrs = table.attributes

        total   = getattr(attrs, "asset_d_q_rule_total_count",  None) or 0
        failed  = getattr(attrs, "asset_d_q_rule_failed_count", None) or 0
        passed  = getattr(attrs, "asset_d_q_rule_passed_count", None) or 0

        failed_types   = set(getattr(attrs, "asset_d_q_rule_failed_rule_types",   None) or [])
        attached_types = set(getattr(attrs, "asset_d_q_rule_attached_rule_types", None) or [])
        passed_types   = set(getattr(attrs, "asset_d_q_rule_passed_rule_types",   None) or [])
        not_eval_types = attached_types - failed_types - passed_types

        return TableDQSummary(
            table_name=table.name,
            qualified_name=table.qualified_name,
            total_count=total,
            failed_count=failed,
            passed_count=passed,
            failed_types=failed_types,
            not_evaluated_types=not_eval_types,
        )

    # --- Lineage traversal ---

    def find_downstream_powerbi(self, tables: list) -> dict[str, tuple]:
        """
        Traverse multi-hop downstream lineage from each table and collect
        Power BI assets whose type matches propagation.target_asset_types.

        Lineage list returns asset stubs (type + guid only), so we do a
        second batch fetch to get name and qualifiedName.

        Returns {asset_guid: (asset_object, [upstream_table_qualified_names])}
        """
        target_types = set(self.config.propagation.target_asset_types)
        # guid -> list of upstream table QNs
        guid_to_upstream: dict[str, list[str]] = {}
        # guid -> type_name (for the batch fetch)
        guid_to_type: dict[str, str] = {}

        for table in tables:
            request = LineageListRequest(
                guid=table.guid,
                depth=self.config.propagation.lineage_depth,
                direction=LineageDirection.DOWNSTREAM,
                offset=0,
                size=100,
                exclude_meanings=True,
                exclude_classifications=True,
            )

            try:
                for asset in self.client.asset.get_lineage_list(request):
                    if asset.type_name not in target_types:
                        continue
                    if asset.guid not in guid_to_upstream:
                        guid_to_upstream[asset.guid] = []
                        guid_to_type[asset.guid] = asset.type_name
                    guid_to_upstream[asset.guid].append(table.qualified_name)
            except Exception as exc:
                logger.warning(
                    "Lineage traversal failed for '%s': %s", table.name, exc
                )

        if not guid_to_upstream:
            logger.info("Found 0 downstream Power BI assets")
            return {}

        # Batch-fetch full asset details for all discovered Power BI GUIDs
        pbi_asset_map: dict[str, object] = self._fetch_assets_by_guids(
            list(guid_to_upstream.keys())
        )

        pbi_map: dict[str, tuple] = {
            guid: (pbi_asset_map[guid], guid_to_upstream[guid])
            for guid in guid_to_upstream
            if guid in pbi_asset_map
        }

        logger.info("Found %d downstream Power BI assets", len(pbi_map))
        return pbi_map

    def _fetch_assets_by_guids(self, guids: list[str]) -> dict[str, object]:
        """Batch-fetch assets by GUID list, returning {guid: asset}."""
        from pyatlan.model.assets import Asset

        request = (
            FluentSearch()
            .where(FluentSearch.active_assets())
            .where(Asset.GUID.within(guids))
            .include_on_results(Asset.NAME)
            .include_on_results(Asset.QUALIFIED_NAME)
            .include_on_results(Asset.GUID)
        )

        return {asset.guid: asset for asset in request.execute(self.client)}

    # --- Asset updates ---

    def _update_announcement(
        self, asset, health: str, summaries: list[TableDQSummary]
    ) -> None:
        asset_class = _POWERBI_ASSET_CLASSES.get(asset.type_name)
        if asset_class is None:
            logger.warning("Unknown asset type '%s', skipping announcement", asset.type_name)
            return

        title, message = build_announcement(summaries, health)

        updated = asset_class.updater(
            qualified_name=asset.qualified_name,
            name=asset.name,
        )
        updated.announcement_type    = _HEALTH_TO_ANNOUNCEMENT_TYPE[health]
        updated.announcement_title   = title
        updated.announcement_message = message

        self.client.asset.save(updated)
        logger.info("  Announcement set on %s '%s'", asset.type_name, asset.name)

    def _update_health_indicator(self, asset, health: str) -> None:
        cm_cfg   = self.config.custom_metadata
        cm_value = cm_cfg.health_status_map.get(health, health)

        cm_dict = CustomMetadataDict(client=self.client, name=cm_cfg.group)
        cm_dict[cm_cfg.property] = cm_value

        self.client.asset.update_custom_metadata_attributes(
            guid=asset.guid,
            custom_metadata=cm_dict,
        )
        logger.info(
            "  CM '%s › %s' = '%s' on '%s'",
            cm_cfg.group, cm_cfg.property, cm_value, asset.name,
        )

    def update_powerbi_asset(
        self, asset, summaries: list[TableDQSummary], health: str
    ) -> None:
        self._update_announcement(asset, health, summaries)

        # Health Indicator custom metadata is only on PowerBIReport
        if asset.type_name == "PowerBIReport":
            self._update_health_indicator(asset, health)

    # --- Main orchestration ---

    def run(self) -> None:
        logger.info("=== Starting DQ propagation ===")

        tables = self.fetch_tables()
        if not tables:
            logger.warning("No tables found in the specified schema. Nothing to propagate.")
            return

        logger.info("Building DQ summaries for %d tables/views...", len(tables))
        table_summaries: dict[str, TableDQSummary] = {}
        for table in tables:
            summary = self.build_dq_summary(table)
            table_summaries[table.qualified_name] = summary
            logger.info(
                "  %-45s  total=%d  failed=%d  not_eval=%d  passed=%d",
                table.name,
                summary.total_count,
                summary.failed_count,
                summary.not_evaluated_count,
                summary.passed_count,
            )

        pbi_map = self.find_downstream_powerbi(tables)
        if not pbi_map:
            logger.warning("No downstream Power BI assets found. Nothing to update.")
            return

        for guid, (pbi_asset, upstream_qns) in pbi_map.items():
            summaries = [
                table_summaries[qn] for qn in upstream_qns if qn in table_summaries
            ]
            health = determine_health(summaries)
            logger.info(
                "Updating %s '%s'  →  health=%s  (upstream tables: %d)",
                pbi_asset.type_name, pbi_asset.name, health, len(summaries),
            )
            try:
                self.update_powerbi_asset(pbi_asset, summaries, health)
            except Exception as exc:
                logger.error("Failed to update '%s': %s", pbi_asset.name, exc)

        logger.info("=== DQ propagation complete ===")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"

    if not Path(config_path).exists():
        logger.error("Config file not found: %s", config_path)
        sys.exit(1)

    config = load_config(config_path)
    DQPropagator(config).run()


if __name__ == "__main__":
    main()
