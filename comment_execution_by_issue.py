import argparse
from pathlib import Path

import requests

try:
    from upload_execution_attachments import (
        DEFAULT_BASE_URL,
        TIMEOUT,
        build_session,
        extract_issue_key,
        get_jira_issue_id,
        load_config,
        load_execution_map,
        lookup_execution_by_issue,
        resolve_config_path,
        resolve_map_path,
        upsert_execution_map_row,
        zephyr_headers,
        zephyr_url,
    )
except ImportError:  # pragma: no cover
    from Jira.zephyr.upload_execution_attachments import (
        DEFAULT_BASE_URL,
        TIMEOUT,
        build_session,
        extract_issue_key,
        get_jira_issue_id,
        load_config,
        load_execution_map,
        lookup_execution_by_issue,
        resolve_config_path,
        resolve_map_path,
        upsert_execution_map_row,
        zephyr_headers,
        zephyr_url,
    )


def collect_issue_keys(folder_path: Path | None, explicit_keys: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []

    for key in explicit_keys:
        issue_key = (key or "").strip().upper()
        if issue_key and issue_key not in seen:
            seen.add(issue_key)
            ordered.append(issue_key)

    if folder_path and folder_path.is_dir():
        for file_path in sorted(folder_path.iterdir()):
            if not file_path.is_file():
                continue
            issue_key = extract_issue_key(file_path.name)
            if issue_key and issue_key not in seen:
                seen.add(issue_key)
                ordered.append(issue_key)

    return ordered


def update_execution_comment(
    session: requests.Session,
    base_url: str,
    access_key: str,
    secret_key: str,
    account_id: str,
    execution_id: str,
    issue_id: str,
    project_id: str,
    cycle_id: str,
    version_id: str,
    comment: str,
    status_id: int | None = None,
) -> tuple[bool, str]:
    if not execution_id or not issue_id:
        return False, "Missing execution_id or issue_id"

    path = f"/public/rest/api/1.0/execution/{execution_id}"
    headers = zephyr_headers(
        access_key=access_key,
        secret_key=secret_key,
        account_id=account_id,
        method="PUT",
        path=path,
        params={},
    )
    headers["Content-Type"] = "application/json"

    payload: dict[str, object] = {
        "id": execution_id,
        "issueId": issue_id,
        "projectId": project_id,
        "cycleId": cycle_id,
        "versionId": version_id,
        "comment": comment,
    }
    payload = {k: v for k, v in payload.items() if v not in ("", None)}

    if status_id is not None:
        payload["status"] = {"id": status_id}

    url = zephyr_url(base_url, path)

    try:
        resp = session.put(url, headers=headers, json=payload, timeout=TIMEOUT)
        if resp.status_code in (200, 204):
            return True, "Comment updated"
        return False, f"Error {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, f"Request failed: {exc}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update Zephyr execution comment by issue key (from filename or explicit key)."
    )
    parser.add_argument(
        "folder",
        nargs="?",
        help="Folder used to extract issue keys from filenames (optional if --issue-key is used).",
    )
    parser.add_argument("--config", help="Path to Zephyr TOML config")
    parser.add_argument("--map", dest="map_path", help="Path to execution mapping CSV")
    parser.add_argument(
        "--issue-key",
        action="append",
        default=[],
        help="Issue key to process (can be used multiple times).",
    )
    parser.add_argument(
        "--comment",
        required=True,
        help="Execution comment text to write.",
    )
    parser.add_argument(
        "--status-id",
        type=int,
        help="Optional execution status id to update together with comment.",
    )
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
    args = parser.parse_args()

    folder_path = Path(args.folder) if args.folder else None
    if folder_path and not folder_path.is_dir():
        print(f"Invalid folder path: {folder_path}")
        return 1

    issue_keys = collect_issue_keys(folder_path=folder_path, explicit_keys=args.issue_key)
    if not issue_keys:
        print("No issue keys found. Provide a folder and/or --issue-key.")
        return 1

    try:
        cfg = load_config(resolve_config_path(args.config))
    except Exception as exc:
        print(f"Config error: {exc}")
        return 1

    mapping: dict[str, dict[str, str]] = {}
    map_path = resolve_map_path(args.map_path)
    if not args.lookup_only and map_path.is_file():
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

    for issue_key in issue_keys:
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
                print(f"[FAIL] issue={issue_key} | {lookup_error or 'Lookup failed'}")
                continue

            row = looked_up
            if not args.no_save_lookups:
                try:
                    upsert_execution_map_row(map_path, issue_key, row)
                except Exception as exc:
                    print(f"[WARN] issue={issue_key} | map save failed: {exc}")

        ok, message = update_execution_comment(
            session=session,
            base_url=base_url,
            access_key=zcfg["access_key"],
            secret_key=zcfg["secret_key"],
            account_id=zcfg["account_id"],
            execution_id=row["execution_id"],
            issue_id=row["issue_id"],
            project_id=row["project_id"] or default_project_id,
            cycle_id=row["cycle_id"] or default_cycle_id,
            version_id=row["version_id"] or default_version_id,
            comment=args.comment,
            status_id=args.status_id,
        )

        if ok:
            success_count += 1
            print(f"[OK] issue={issue_key} | {message}")
        else:
            fail_count += 1
            print(f"[FAIL] issue={issue_key} | {message}")

    print(f"Summary: success={success_count}, failed={fail_count}, total={len(issue_keys)}")
    return 0 if fail_count == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
