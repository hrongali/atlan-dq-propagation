# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Propagates BigQuery Data Quality (DQ) signals to downstream Power BI assets using the [pyatlan](https://github.com/atlanhq/atlan-python) SDK. For each Power BI Report and Dataset found downstream of a configured BQ schema (via Atlan lineage), the script:
- Overwrites the asset's announcement with a DQ failure summary
- Sets the `Health Indicator › Health Status` custom metadata on PowerBIReports

## Running

```bash
pip install -r requirements.txt
python propagate_dq.py              # uses config.yaml in the same directory
python propagate_dq.py my_config.yaml
```

## Configuration

All settings live in `config.yaml`:

| Section | Key | Purpose |
|---|---|---|
| `atlan` | `base_url`, `api_key` | Atlan tenant credentials |
| `bigquery` | `connection_qualified_name`, `database`, `schema` | BQ source to scan |
| `propagation` | `target_asset_types`, `lineage_depth` | Which PBI asset types to update; max lineage hops |
| `custom_metadata` | `group`, `property` | CM set and attribute name on PowerBIReport |

## Health Indicator logic

| Value | Condition |
|---|---|
| `Healthy` | Every DQ rule passes across all upstream tables |
| `Degraded` | No failures, but at least one rule is not evaluated |
| `Unhealthy` | At least one rule failure exists |
| `Unknown` | No DQ rules configured on any upstream table |

## Architecture

`propagate_dq.py` is a single-file script with four layers:

1. **Config** — dataclasses loaded from YAML via `load_config()`
2. **DQ fetching** — `DQPropagator.fetch_dq_summary()` pulls `dqRules` from each Table asset; status strings are matched loosely (`FAIL`, `PASS`, anything else → not evaluated)
3. **Lineage traversal** — `find_downstream_powerbi()` uses `LineageListRequest` (downstream, configurable depth) to collect all Power BI assets reachable from the BQ tables
4. **Updates** — announcements via `asset_class.updater()` + `client.asset.save()`; custom metadata via `client.asset.update_custom_metadata_attributes()`

## Adapting for different DQ integrations

The DQ rule attribute names inside `fetch_dq_summary()` may need adjustment depending on the DQ integration (native Atlan, Monte Carlo, Soda, dbt tests). The two fields to check are:
- The relationship attribute name on `Table` (currently `dqRules`)
- The status field on each rule object (currently `dq_status` with fallback to `status`)
