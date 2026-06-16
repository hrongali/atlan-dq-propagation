# DQ Signal Propagation

Propagates BigQuery Data Quality (DQ) signals to downstream Power BI assets using the [pyatlan](https://github.com/atlanhq/atlan-python) SDK.

For every Power BI Report and Dataset found downstream of a configured BigQuery schema (via Atlan lineage), the script:

- Overwrites the asset's announcement with a DQ failure summary
- Sets the `Health Indicator › Health Status` custom metadata on PowerBIReports

---

## Prerequisites

- Python 3.10 or later
- An Atlan tenant with:
  - A BigQuery connection that has DQ rules configured on at least one table
  - Lineage connecting those BigQuery tables to Power BI Reports and/or Datasets
  - A `Health Indicator` custom metadata set with a `Health Status` attribute on the PowerBIReport asset type
- An Atlan API key with permissions to read assets and lineage, and write announcements and custom metadata

---

## Setup

### 1. Clone the repository

```bash
git clone <repo-url>
cd dq_propagation
```

### 2. Create and activate a virtual environment (recommended)

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure credentials

Copy the example config and fill in your values:

```bash
cp config.example.yaml config.yaml
```

Open `config.yaml` and populate every field — see [Configuration reference](#configuration-reference) below.

> `config.yaml` is listed in `.gitignore` and will never be committed.

---

## Running

```bash
python propagate_dq.py               # uses config.yaml in the current directory
python propagate_dq.py my_config.yaml  # pass an explicit config path
```

The script logs each step to stdout, including tables found, DQ summaries, downstream Power BI assets discovered, and the health status written to each asset.

---

## Configuration reference

All settings live in `config.yaml` (copy from `config.example.yaml`):

| Section | Key | Description |
|---|---|---|
| `atlan` | `base_url` | Full URL of your Atlan tenant, e.g. `https://acme.atlan.com` |
| `atlan` | `api_key` | Atlan API token (personal access token or service account key) |
| `bigquery` | `connection_qualified_name` | Qualified name of the BigQuery connection in Atlan. Find it in **Settings → Integrations → BigQuery → Connection details** |
| `bigquery` | `database` | GCP project ID that contains the dataset |
| `bigquery` | `schema` | BigQuery dataset name to scan for DQ rules |
| `propagation` | `target_asset_types` | List of Power BI asset types to update (`PowerBIReport`, `PowerBIDataset`) |
| `propagation` | `lineage_depth` | Maximum lineage hops to traverse downstream (default: `10`) |
| `custom_metadata` | `group` | Display name of the custom metadata set in your tenant (default: `Health Indicator`) |
| `custom_metadata` | `property` | Display name of the attribute within that set (default: `Health Status`). Some tenants append a trailing colon — check the exact name in **Settings → Custom Metadata** |
| `custom_metadata` | `health_status_map` | Maps internal health labels to the enum values configured in your CM set. Adjust if your tenant uses different enum strings |

### Finding the BigQuery connection qualified name

1. In Atlan, go to **Settings → Integrations**
2. Find your BigQuery connection and click into it
3. The qualified name is visible in the connection details panel, or in the URL when viewing a table from that connection. It follows the pattern `default/bigquery/<epoch_timestamp>`

---

## Health status logic

| Status | Condition |
|---|---|
| `Healthy` | Every DQ rule passes across all upstream tables |
| `Degraded` | No failures, but at least one rule is not evaluated or at least one upstream table has no rules |
| `Unhealthy` | At least one DQ rule failure exists |
| `Unknown` | No DQ rules configured on any upstream table |

The health status maps to an announcement type on the Power BI asset:

| Health | Announcement type |
|---|---|
| Unhealthy | Issue |
| Degraded | Warning |
| Healthy / Unknown | Information |

---

## Adapting for other DQ integrations

The script reads DQ state from Atlan's native DQ rule attributes. If you use a different DQ integration (Monte Carlo, Soda, dbt tests), the attribute names inside `build_dq_summary()` in `propagate_dq.py` may need adjustment:

- The relationship attribute on `Table` — currently uses `asset_d_q_rule_*` aggregate fields
- The rule type sets — `asset_d_q_rule_failed_rule_types`, `asset_d_q_rule_attached_rule_types`

Check the field names available on your Table assets in Atlan's asset profile or via the Atlan SDK's `Table` model.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `No tables found in the specified schema` | `connection_qualified_name`, `database`, or `schema` is incorrect — verify against Atlan |
| `No downstream Power BI assets found` | Lineage is not present or `lineage_depth` is too low |
| `401 Unauthorized` | API key is invalid or expired |
| Custom metadata not updating | `group` or `property` names don't match exactly (check for trailing colon) |
| Health values not accepted | Enum strings in `health_status_map` don't match the configured values in your CM set |
