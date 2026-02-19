import argparse
import base64
import csv
import hashlib
import hmac
import json
import mimetypes
import re
import time
from pathlib import Path
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

TIMEOUT = 30
ISSUE_KEY_PATTERN = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9]+-\d+)(?![A-Z0-9])")
DEFAULT_BASE_URL = "https://prod-api.zephyr4jiracloud.com/connect"
UPLOAD_PATH = "/public/rest/api/1.0/attachment"
LOOKUP_PATH_CANDIDATES = (
    "/public/rest/api/1.0/executions/search",
    "/public/rest/api/1.0/executions",
)


def load_config(config_path: Path) -> dict:
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    # Support UTF-8 with/without BOM.
    raw = config_path.read_bytes().decode("utf-8-sig")
    config = tomllib.loads(raw)

    if "ZEPHYR" not in config:
        raise ValueError("Missing [ZEPHYR] section in config")

    required_zephyr = ("access_key", "secret_key", "account_id")
    missing = [k for k in required_zephyr if not config["ZEPHYR"].get(k)]
    if missing:
        raise ValueError(f"Missing ZEPHYR config keys: {', '.join(missing)}")

    return config


def load_execution_map(csv_path: Path) -> dict[str, dict[str, str]]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"Execution map file not found: {csv_path}")

    mapping: dict[str, dict[str, str]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"issue_key", "execution_id", "issue_id"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(
                "CSV must contain columns: issue_key, execution_id, issue_id "
                "(optional: project_id, cycle_id, version_id)"
            )

        for row in reader:
            key = (row.get("issue_key") or "").strip()
            if not key:
                continue
            mapping[key] = {
                "execution_id": (row.get("execution_id") or "").strip(),
                "issue_id": (row.get("issue_id") or "").strip(),
                "project_id": (row.get("project_id") or "").strip(),
                "cycle_id": (row.get("cycle_id") or "").strip(),
                "version_id": (row.get("version_id") or "").strip(),
            }

    return mapping


def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session.mount("https://", adapter)
    return session


def extract_issue_key(filename: str) -> str | None:
    match = ISSUE_KEY_PATTERN.search(filename)
    return match.group(1) if match else None


def jira_auth_headers(email: str, api_token: str) -> dict[str, str]:
    token = base64.b64encode(f"{email}:{api_token}".encode()).decode()
    return {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
    }


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def canonical_query_string(params: dict[str, str]) -> str:
    pairs = []
    for key in sorted(params):
        value = params[key]
        pairs.append(f"{quote(str(key), safe='~')}={quote(str(value), safe='~')}")
    return "&".join(pairs)


def build_qsh(method: str, path: str, params: dict[str, str]) -> str:
    canonical = f"{method.upper()}&{path}&{canonical_query_string(params)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sign_zephyr_jwt(
    access_key: str,
    secret_key: str,
    account_id: str,
    method: str,
    path: str,
    params: dict[str, str],
) -> str:
    now = int(time.time())
    payload = {
        "sub": account_id,
        "qsh": build_qsh(method=method, path=path, params=params),
        "iss": access_key,
        "iat": now,
        "exp": now + 3600,
    }
    header = {"alg": "HS256", "typ": "JWT"}

    signing_input = (
        f"{b64url_encode(json.dumps(header, separators=(',', ':')).encode())}."
        f"{b64url_encode(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    signature = hmac.new(
        secret_key.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256
    ).digest()
    return f"{signing_input}.{b64url_encode(signature)}"


def zephyr_headers(
    access_key: str,
    secret_key: str,
    account_id: str,
    method: str,
    path: str,
    params: dict[str, str],
) -> dict[str, str]:
    token = sign_zephyr_jwt(
        access_key=access_key,
        secret_key=secret_key,
        account_id=account_id,
        method=method,
        path=path,
        params=params,
    )
    return {
        "Authorization": f"JWT {token}",
        "zapiAccessKey": access_key,
    }


def zephyr_url(base_url: str, api_path: str) -> str:
    base = base_url.rstrip("/")
    if "/connect/public/rest/api/1.0" in base:
        base = base.split("/connect/public/rest/api/1.0", 1)[0] + "/connect"
    elif "/public/rest/api/1.0" in base:
        base = base.split("/public/rest/api/1.0", 1)[0]
    elif not base.endswith("/connect"):
        base = f"{base}/connect"
    return f"{base}{api_path}"


def get_jira_issue_id(
    session: requests.Session,
    jira_domain: str,
    jira_email: str,
    jira_api_token: str,
    issue_key: str,
) -> str | None:
    url = f"https://{jira_domain}/rest/api/3/issue/{issue_key}"
    params = {"fields": "id"}
    try:
        resp = session.get(
            url,
            headers=jira_auth_headers(jira_email, jira_api_token),
            params=params,
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        body = resp.json()
        issue_id = body.get("id")
        return str(issue_id) if issue_id is not None else None
    except Exception:
        return None


def parse_execution_candidates(payload: object) -> list[dict]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []

    candidates: list[dict] = []
    for key in ("searchObjectList", "executions", "values", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            candidates.extend([x for x in value if isinstance(x, dict)])
    if not candidates:
        candidates.append(payload)
    return candidates


def extract_execution_fields(item: dict) -> dict[str, str]:
    execution_obj = item.get("execution")
    source = execution_obj if isinstance(execution_obj, dict) else item

    execution_id = source.get("id")
    if execution_id is None:
        execution_id = item.get("id")

    issue_id = (
        source.get("issueId")
        or source.get("issue_id")
        or item.get("issueId")
        or item.get("issue_id")
    )
    project_id = (
        source.get("projectId")
        or source.get("project_id")
        or item.get("projectId")
        or item.get("project_id")
    )
    cycle_id = (
        source.get("cycleId")
        or source.get("cycle_id")
        or item.get("cycleId")
        or item.get("cycle_id")
    )
    version_id = (
        source.get("versionId")
        or source.get("version_id")
        or item.get("versionId")
        or item.get("version_id")
    )

    return {
        "execution_id": str(execution_id) if execution_id is not None else "",
        "issue_id": str(issue_id) if issue_id is not None else "",
        "project_id": str(project_id) if project_id is not None else "",
        "cycle_id": str(cycle_id) if cycle_id is not None else "",
        "version_id": str(version_id) if version_id is not None else "",
    }


def choose_execution_candidate(
    candidates: list[dict[str, str]],
    project_id: str | None,
    cycle_id: str | None,
    version_id: str | None,
) -> tuple[dict[str, str] | None, str | None]:
    if not candidates:
        return None, "No execution returned by lookup API"

    filtered = candidates
    if project_id:
        filtered = [x for x in filtered if x["project_id"] == project_id]
    if cycle_id:
        filtered = [x for x in filtered if x["cycle_id"] == cycle_id]
    if version_id:
        filtered = [x for x in filtered if x["version_id"] == version_id]

    # If filters removed all candidates, fallback to original list.
    pool = filtered or candidates

    # Deterministic pick: highest execution_id when numeric, else first.
    numeric_rows = [x for x in pool if x["execution_id"].isdigit()]
    if numeric_rows:
        chosen = max(numeric_rows, key=lambda x: int(x["execution_id"]))
    else:
        chosen = pool[0]

    if len(pool) > 1 and not (project_id or cycle_id or version_id):
        return (
            chosen,
            "Multiple executions found; auto-selected latest execution_id. "
            "Set project_id/cycle_id/version_id for strict match.",
        )
    return chosen, None


def lookup_execution_by_issue(
    session: requests.Session,
    base_url: str,
    access_key: str,
    secret_key: str,
    account_id: str,
    issue_key: str,
    issue_id: str | None = None,
    project_id: str | None = None,
    cycle_id: str | None = None,
    version_id: str | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    query_candidates: list[dict[str, str]] = [{"issueKey": issue_key}]
    if issue_id:
        query_candidates.insert(0, {"issueId": issue_id})

    if project_id:
        for params in query_candidates:
            params["projectId"] = project_id

    last_error: str | None = None
    for path in LOOKUP_PATH_CANDIDATES:
        for params in query_candidates:
            headers = zephyr_headers(
                access_key=access_key,
                secret_key=secret_key,
                account_id=account_id,
                method="GET",
                path=path,
                params=params,
            )
            url = zephyr_url(base_url, path)
            try:
                resp = session.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=TIMEOUT,
                )
            except Exception:
                last_error = f"Request failed at {path} with params={params}"
                continue

            if resp.status_code != 200:
                body_preview = (resp.text or "").strip().replace("\n", " ")
                if len(body_preview) > 180:
                    body_preview = f"{body_preview[:180]}..."
                last_error = (
                    f"Lookup API {path} returned {resp.status_code} with params={params}; "
                    f"response={body_preview}"
                )
                continue

            try:
                payload = resp.json()
            except Exception:
                last_error = f"Lookup API {path} returned non-JSON response"
                continue

            parsed = []
            for item in parse_execution_candidates(payload):
                data = extract_execution_fields(item)
                if data["execution_id"] and data["issue_id"]:
                    parsed.append(data)

            chosen, warn = choose_execution_candidate(
                candidates=parsed,
                project_id=project_id,
                cycle_id=cycle_id,
                version_id=version_id,
            )
            if chosen:
                return chosen, warn

    return None, (last_error or "No execution found by API lookup")


def upsert_execution_map_row(
    csv_path: Path,
    issue_key: str,
    row: dict[str, str],
) -> None:
    headers = [
        "issue_key",
        "execution_id",
        "issue_id",
        "project_id",
        "cycle_id",
        "version_id",
    ]

    rows: list[dict[str, str]] = []
    if csv_path.is_file():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for old in reader:
                rows.append(
                    {
                        "issue_key": (old.get("issue_key") or "").strip(),
                        "execution_id": (old.get("execution_id") or "").strip(),
                        "issue_id": (old.get("issue_id") or "").strip(),
                        "project_id": (old.get("project_id") or "").strip(),
                        "cycle_id": (old.get("cycle_id") or "").strip(),
                        "version_id": (old.get("version_id") or "").strip(),
                    }
                )

    updated = False
    for i, old in enumerate(rows):
        if old["issue_key"] == issue_key:
            rows[i] = {
                "issue_key": issue_key,
                "execution_id": row["execution_id"],
                "issue_id": row["issue_id"],
                "project_id": row["project_id"],
                "cycle_id": row["cycle_id"],
                "version_id": row["version_id"],
            }
            updated = True
            break

    if not updated:
        rows.append(
            {
                "issue_key": issue_key,
                "execution_id": row["execution_id"],
                "issue_id": row["issue_id"],
                "project_id": row["project_id"],
                "cycle_id": row["cycle_id"],
                "version_id": row["version_id"],
            }
        )

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def upload_attachment_to_execution(
    session: requests.Session,
    base_url: str,
    access_key: str,
    secret_key: str,
    account_id: str,
    file_path: Path,
    execution_id: str,
    issue_id: str,
    project_id: str,
    cycle_id: str,
    version_id: str,
    comment: str,
) -> tuple[bool, str]:
    if not execution_id or not issue_id:
        return False, "Missing execution_id or issue_id"

    params = {
        "entityName": "execution",
        "entityId": execution_id,
        "issueId": issue_id,
        "comment": comment,
    }
    if project_id:
        params["projectId"] = project_id
    if cycle_id:
        params["cycleId"] = cycle_id
    if version_id:
        params["versionId"] = version_id

    headers = zephyr_headers(
        access_key=access_key,
        secret_key=secret_key,
        account_id=account_id,
        method="POST",
        path=UPLOAD_PATH,
        params=params,
    )

    content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    url = zephyr_url(base_url, UPLOAD_PATH)

    try:
        with file_path.open("rb") as fp:
            files = {"file": (file_path.name, fp, content_type)}
            resp = session.post(
                url,
                headers=headers,
                params=params,
                files=files,
                timeout=TIMEOUT,
            )

        if resp.status_code in (200, 201):
            return True, "Upload successful"
        return False, f"Error {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, f"Upload failed: {exc}"


def resolve_config_path(explicit_path: str | None) -> Path:
    if explicit_path:
        return Path(explicit_path)

    candidates = [
        Path("Jira/zephyr/secrets.toml"),
        Path("Jira/zephyr/secrets.template.toml"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


def resolve_map_path(explicit_path: str | None) -> Path:
    if explicit_path:
        return Path(explicit_path)

    candidates = [
        Path("Jira/zephyr/execution_map.csv"),
        Path("Jira/zephyr/execution_map.example.csv"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Upload files to Zephyr Execution attachments by detecting Jira issue key in filename."
        )
    )
    parser.add_argument("folder", help="Folder containing attachment files")
    parser.add_argument("--config", help="Path to Zephyr TOML config")
    parser.add_argument("--map", dest="map_path", help="Path to execution mapping CSV")
    parser.add_argument(
        "--lookup-only",
        action="store_true",
        help="Disable CSV map and force API lookup by issue key",
    )
    parser.add_argument(
        "--no-save-lookups",
        action="store_true",
        help="Do not save successful API lookups back to execution_map.csv",
    )
    parser.add_argument(
        "--comment",
        default="Uploaded by automation",
        help="Comment to send with Zephyr execution attachment upload",
    )
    args = parser.parse_args()

    folder_path = Path(args.folder)
    if not folder_path.is_dir():
        print(f"Invalid folder path: {folder_path}")
        return 1

    try:
        cfg = load_config(resolve_config_path(args.config))
    except Exception as exc:
        print(f"Config error: {exc}")
        return 1

    mapping: dict[str, dict[str, str]] = {}
    map_path = resolve_map_path(args.map_path)
    if not args.lookup_only:
        if map_path.is_file():
            try:
                mapping = load_execution_map(map_path)
            except Exception as exc:
                print(f"Map error: {exc}")
                return 1

    zcfg = cfg["ZEPHYR"]
    base_url = zcfg.get("base_url") or DEFAULT_BASE_URL
    default_project_id = (zcfg.get("project_id") or "").strip()
    default_cycle_id = (zcfg.get("cycle_id") or "").strip()
    default_version_id = (zcfg.get("version_id") or "").strip()

    jira_cfg = cfg.get("JIRA", {})
    jira_domain = (jira_cfg.get("jira_domain") or "").strip()
    jira_email = (jira_cfg.get("email") or "").strip()
    jira_api_token = (jira_cfg.get("api_token") or "").strip()

    session = build_session()
    success_count = 0
    fail_count = 0
    total = 0

    for file_path in sorted(folder_path.iterdir()):
        if not file_path.is_file():
            continue
        total += 1

        issue_key = extract_issue_key(file_path.name)
        if not issue_key:
            fail_count += 1
            print(f"[FAIL] issue=- file={file_path.name} | No Jira issue key in filename")
            continue

        row = mapping.get(issue_key)
        if not row:
            issue_id_from_jira = None
            if jira_domain and jira_email and jira_api_token:
                issue_id_from_jira = get_jira_issue_id(
                    session=session,
                    jira_domain=jira_domain,
                    jira_email=jira_email,
                    jira_api_token=jira_api_token,
                    issue_key=issue_key,
                )

            looked_up, lookup_error = lookup_execution_by_issue(
                session=session,
                base_url=base_url,
                access_key=zcfg["access_key"],
                secret_key=zcfg["secret_key"],
                account_id=zcfg["account_id"],
                issue_key=issue_key,
                issue_id=issue_id_from_jira,
                project_id=default_project_id or None,
                cycle_id=default_cycle_id or None,
                version_id=default_version_id or None,
            )
            if not looked_up:
                fail_count += 1
                print(
                    f"[FAIL] issue={issue_key} file={file_path.name} | "
                    f"{lookup_error or 'Lookup failed'}"
                )
                continue
            row = looked_up
            if not args.no_save_lookups:
                try:
                    upsert_execution_map_row(map_path, issue_key, row)
                except Exception as exc:
                    print(f"[WARN] issue={issue_key} | map save failed: {exc}")

        ok, message = upload_attachment_to_execution(
            session=session,
            base_url=base_url,
            access_key=zcfg["access_key"],
            secret_key=zcfg["secret_key"],
            account_id=zcfg["account_id"],
            file_path=file_path,
            execution_id=row["execution_id"],
            issue_id=row["issue_id"],
            project_id=row["project_id"] or default_project_id,
            cycle_id=row["cycle_id"] or default_cycle_id,
            version_id=row["version_id"] or default_version_id,
            comment=args.comment,
        )
        status = "OK" if ok else "FAIL"
        print(f"[{status}] issue={issue_key} file={file_path.name} | {message}")
        if ok:
            success_count += 1
        else:
            fail_count += 1

    if total == 0:
        print("No files found in folder.")
        return 0

    print(f"Summary: success={success_count}, failed={fail_count}, total={total}")
    return 0 if fail_count == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
