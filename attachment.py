import argparse
import base64
import mimetypes
import re
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomllib as tomllib

TIMEOUT = 30
ISSUE_KEY_PATTERN = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9]+-\d+)(?![A-Z0-9])")


def load_config(config_path: Path) -> tuple[str, str, str]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open("rb") as f:
        data = tomllib.load(f)

    jira = data.get("JIRA", {})
    required_keys = ("email", "api_token", "jira_domain")
    missing = [key for key in required_keys if not jira.get(key)]
    if missing:
        raise ValueError(f"Missing JIRA config keys: {', '.join(missing)}")

    return jira["email"], jira["api_token"], jira["jira_domain"]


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


def jira_headers(email: str, api_token: str) -> dict[str, str]:
    token = base64.b64encode(f"{email}:{api_token}".encode()).decode()
    return {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
        "X-Atlassian-Token": "no-check",
    }


def extract_issue_key(filename: str) -> str | None:
    match = ISSUE_KEY_PATTERN.search(filename)
    return match.group(1) if match else None


def upload_attachment(
    session: requests.Session,
    jira_domain: str,
    email: str,
    api_token: str,
    issue_key: str,
    file_path: Path,
) -> tuple[bool, str]:
    url = f"https://{jira_domain}/rest/api/3/issue/{issue_key}/attachments"
    content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

    try:
        with file_path.open("rb") as fp:
            files = {"file": (file_path.name, fp, content_type)}
            resp = session.post(
                url,
                headers=jira_headers(email, api_token),
                files=files,
                timeout=TIMEOUT,
            )

        if resp.status_code == 200:
            return True, "Upload successful"

        return False, f"Error {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, f"Upload failed: {exc}"


def upload_attachments_from_path(
    folder_path: Path,
    session: requests.Session,
    jira_domain: str,
    email: str,
    api_token: str,
) -> list[tuple[str, str, bool, str]]:
    results: list[tuple[str, str, bool, str]] = []

    for file_path in sorted(folder_path.iterdir()):
        if not file_path.is_file():
            continue

        issue_key = extract_issue_key(file_path.name)
        if not issue_key:
            results.append(("-", file_path.name, False, "No Jira issue key in filename"))
            continue

        success, message = upload_attachment(
            session=session,
            jira_domain=jira_domain,
            email=email,
            api_token=api_token,
            issue_key=issue_key,
            file_path=file_path,
        )
        results.append((issue_key, file_path.name, success, message))

    return results


def resolve_config_path(explicit_config: str | None) -> Path:
    if explicit_config:
        return Path(explicit_config)

    candidates = [
        Path("Jira/secrets.toml"),
        Path("Jira/.streamlit/secrets.toml"),
    ]
    for path in candidates:
        if path.is_file():
            return path

    return candidates[0]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Upload files from a folder to Jira issues based on issue key in filename."
    )
    parser.add_argument("folder", help="Folder path containing files to upload")
    parser.add_argument(
        "--config",
        help="Path to secrets TOML file (expects [JIRA] email, api_token, jira_domain)",
    )
    args = parser.parse_args()

    folder_path = Path(args.folder)
    if not folder_path.is_dir():
        print(f"Invalid folder path: {folder_path}")
        return 1

    config_path = resolve_config_path(args.config)

    try:
        email, api_token, jira_domain = load_config(config_path)
    except Exception as exc:
        print(f"Config error: {exc}")
        return 1

    session = build_session()
    results = upload_attachments_from_path(
        folder_path=folder_path,
        session=session,
        jira_domain=jira_domain,
        email=email,
        api_token=api_token,
    )

    if not results:
        print("No files found in the specified folder.")
        return 0

    success_count = 0
    fail_count = 0

    for issue_key, filename, success, message in results:
        status = "OK" if success else "FAIL"
        print(f"[{status}] issue={issue_key} file={filename} | {message}")
        if success:
            success_count += 1
        else:
            fail_count += 1

    print(f"Summary: success={success_count}, failed={fail_count}, total={len(results)}")
    return 0 if fail_count == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
