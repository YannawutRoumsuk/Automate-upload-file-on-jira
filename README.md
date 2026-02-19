# Zephyr Execution Uploader

Upload file attachments to **Zephyr Squad Execution** by reading Jira issue key from each filename.

## What This Script Does

File: `Jira/zephyr/upload_execution_attachments.py`

1. Reads all files in a target folder.
2. Extracts `issue_key` from each filename (pattern like `AP2442-18739`).
3. Resolves execution target by this order:
   - `execution_map.csv` (if row exists for the key)
   - Zephyr API lookup (if no map row)
4. Uploads file to Zephyr Execution attachment API.
5. Prints result line per file and summary total.
6. Optionally writes successful lookup result back to `execution_map.csv` (auto-cache).

## Core Logic

### 1) Issue Key Detection

- Regex: `(?<![A-Z0-9])([A-Z][A-Z0-9]+-\d+)(?![A-Z0-9])`
- Example filename:
  - `Result_Transfer_AP2442-18739_180226.xlsx`
  - detected key: `AP2442-18739`

### 2) Target Resolution (Map First, Lookup Fallback)

- Map mode:
  - Reads `issue_key,execution_id,issue_id,project_id,cycle_id,version_id` from CSV.
  - Uses row directly when key exists.
- Lookup mode:
  - Calls Zephyr execution endpoints using JWT auth.
  - Optional Jira call to resolve numeric `issue_id` from `issue_key`.
  - If multiple executions are returned, script prefers the latest (highest numeric execution id), and can filter by `project_id/cycle_id/version_id`.

### 3) Upload

- Calls Zephyr attachment API with params:
  - `entityName=execution`
  - `entityId=<execution_id>`
  - `issueId=<issue_id>`
  - `projectId=<project_id>` (if present)
  - `cycleId=<cycle_id>` (if present)
  - `versionId=<version_id>` (if present)
  - `comment=<comment>`
- Sends file via multipart form-data.

## APIs Used

### Zephyr Squad Cloud

- Lookup candidates:
  - `GET /public/rest/api/1.0/executions/search`
  - `GET /public/rest/api/1.0/executions`
- Upload:
  - `POST /public/rest/api/1.0/attachment`
- Auth:
  - JWT signed with `access_key + secret_key + account_id`
  - Header `zapiAccessKey`
  - QSH built from method + path + query params

### Jira Cloud (Optional, but recommended for lookup quality)

- `GET /rest/api/3/issue/{issueKey}?fields=id`
- Purpose:
  - converts issue key to numeric issue id for more reliable Zephyr lookup

## Required Input Files

### 1) Config (`Jira/zephyr/secrets.toml`)

```toml
[ZEPHYR]
base_url = "https://prod-api.zephyr4jiracloud.com/connect"
access_key = "your-zephyr-access-key"
secret_key = "your-zephyr-secret-key"
account_id = "your-atlassian-account-id"
project_id = ""
cycle_id = ""
version_id = ""

[JIRA]
jira_domain = "your-domain.atlassian.net"
email = "your-email@example.com"
api_token = "your-jira-api-token"
```

### 2) Map (`Jira/zephyr/execution_map.csv`) Optional

```csv
issue_key,execution_id,issue_id,project_id,cycle_id,version_id
AP2442-18739,f2d9c981-df69-4a0b-8eb3-6a7dc4494713,1977079,10764,caea533f-2b8f-44e2-a75a-fa874b2b1496,16766
```

## Run Commands

From project root (`c:\Users\yannawut.r\Desktop\Coding`):

```powershell
python Jira/zephyr/upload_execution_attachments.py "C:\path\to\folder" --config "Jira/zephyr/secrets.toml" --map "Jira/zephyr/execution_map.csv"
```

Force lookup only (ignore map):

```powershell
python Jira/zephyr/upload_execution_attachments.py "C:\path\to\folder" --config "Jira/zephyr/secrets.toml" --lookup-only
```

Custom upload comment:

```powershell
python Jira/zephyr/upload_execution_attachments.py "C:\path\to\folder" --config "Jira/zephyr/secrets.toml" --map "Jira/zephyr/execution_map.csv" --comment "Auto upload result file"
```

## Output Format

Per file:

```text
[OK] issue=AP2442-18739 file=Result_Transfer_AP2442-18739_180226.xlsx | Upload successful
```

Failure example:

```text
[FAIL] issue=AP2442-18739 file=Result_Transfer_AP2442-18739_180226.xlsx | Error 400: {"errorType":"ERROR","clientMessage":"Missing parameter: comment","errorCode":151}
```

Summary:

```text
Summary: success=15, failed=1, total=16
```

## Notes

- If `project_id` is stable, set it once in config.
- If cycle changes often, map file is the safest source of truth.
- If credentials are exposed in any file, rotate keys/tokens immediately.
