import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import os
from dotenv import load_dotenv

BASE_URL = "https://api.github.com"
CACHE_DIR = Path(".gitbuild_cache")
CACHE_TTL = 24 * 60 * 60  # 24 hours

load_dotenv()

token = os.getenv("GITHUB_TOKEN")

if not token:
    raise RuntimeError("Missing GitHub token")

session = requests.Session()
session.trust_env = False

session.headers.update({
    "Authorization": f"Bearer {token}",
    "Accept": "application/vnd.github+json"
})


class RateLimitError(Exception):
    pass


def get_page(url, params=None, allowed_errors=()):
    key = hashlib.sha256(
        json.dumps([url, params], sort_keys=True).encode()
    ).hexdigest()

    CACHE_DIR.mkdir(exist_ok=True)
    path = CACHE_DIR / f"{key}.json"

    if path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL:
        cached = json.loads(path.read_text(encoding="utf-8"))

        if cached["status"] == 200 or cached["status"] in allowed_errors:
            return cached["data"], cached["next"]

    response = session.get(url, params=params, timeout=30)

    if response.status_code == 429 or (
        response.status_code == 403 and (
            response.headers.get("X-RateLimit-Remaining") == "0"
            or response.headers.get("Retry-After")
            or "rate limit" in response.text.lower()
        )
    ):
        retry_after = response.headers.get("Retry-After")
        reset = response.headers.get("X-RateLimit-Reset")

        if retry_after:
            hint = f"Retry after {retry_after} seconds."
        elif reset:
            reset_at = datetime.fromtimestamp(int(reset), timezone.utc)
            hint = f"Quota resets at {reset_at.astimezone():%Y-%m-%d %H:%M:%S %Z}."
        else:
            hint = "Wait before retrying."

        raise RateLimitError(hint)

    if response.status_code in allowed_errors:
        data, next_url = None, None
    else:
        response.raise_for_status()
        data = response.json()
        next_url = response.links.get("next", {}).get("url")

    if not isinstance(data, dict) or not data.get("incomplete_results"):
        path.write_text(
            json.dumps({
                "status": response.status_code,
                "data": data,
                "next": next_url,
            }, ensure_ascii=False),
            encoding="utf-8"
        )

    return data, next_url


def get_json(url, params=None, missing_ok=False):
    data, _ = get_page(
        url,
        params,
        allowed_errors=(404,) if missing_ok else ()
    )

    return data


def get_all_pages(url, params=None, empty_repo_ok=False):
    params = {**(params or {}), "per_page": 100}
    results = []

    while url:
        page, url = get_page(
            url,
            params,
            allowed_errors=(409,) if empty_repo_ok else ()
        )

        if page is None:
            return results

        results.extend(page)
        params = None

    return results


def search_all(resource, query, sort, warnings):
    url = f"{BASE_URL}/search/{resource}"

    params = {
        "q": query,
        "sort": sort,
        "order": "desc",
        "per_page": 100
    }

    results = []

    while url and len(results) < 1000:
        page, url = get_page(url, params)

        if not results and page["total_count"] > 1000:
            warnings.append(
                f"{resource}: search capped at 1000 results"
            )

        if page.get("incomplete_results"):
            warnings.append(
                f"{resource}: GitHub marked search results incomplete"
            )

        results.extend(page["items"])
        params = None

        if not page["items"]:
            break

    return results[:1000]


def get_commits(username, warnings):
    return search_all(
        "commits",
        f"author:{username}",
        "author-date",
        warnings
    )


def get_pull_requests(username, warnings):
    items = search_all(
        "issues",
        f"is:pr author:{username}",
        "created",
        warnings
    )

    prs = []

    for item in items:
        details = get_json(item["pull_request"]["url"])

        prs.append({
            "id": details["id"],
            "number": details["number"],
            "title": details["title"],
            "url": details["html_url"],
            "state": (
                "MERGED" if details["merged_at"]
                else details["state"].upper()
            ),
            "createdAt": details["created_at"],
            "closedAt": details["closed_at"],
            "mergedAt": details["merged_at"],
            "author": {
                "login": details["user"]["login"]
            },
            "mergedBy": (
                {"login": details["merged_by"]["login"]}
                if details.get("merged_by") else None
            ),
            "repository": {
                "nameWithOwner": details["base"]["repo"]["full_name"]
            },
        })

    return prs


def get_documentation(repo_url):
    root = get_json(
        f"{repo_url}/contents",
        missing_ok=True
    ) or []

    readme = next(
        (
            item for item in root
            if item["type"] == "file"
            and item["name"].lower().startswith("readme")
        ),
        None
    )

    if readme is None and root:
        readme = get_json(
            f"{repo_url}/readme",
            missing_ok=True
        )

    paths = []

    for item in root:
        name = item["name"].lower()

        if name.startswith(
            ("readme", "changelog", "contributing")
        ) or name in (
            "doc", "docs", "documentation", "wiki"
        ):
            paths.append({
                "path": item["path"],
                "type": item["type"]
            })

    return {
        "readme": (
            {
                "path": readme["path"],
                "size": readme["size"],
                "sha": readme["sha"],
                "url": readme["html_url"]
            }
            if readme else None
        ),
        "documentation_paths": paths
    }


def extract(username):
    # User profile
    user = get_json(f"{BASE_URL}/users/{username}")
    username = user["login"]

    # Owned repositories
    owned_repos = get_all_pages(
        user["repos_url"],
        params={"type": "owner"}
    )

    repos = {
        repo["full_name"].lower(): repo
        for repo in owned_repos
        if repo["visibility"] == "public"
    }

    warnings = []

    # Global commits and pull requests
    global_commits = get_commits(username, warnings)
    pull_requests = get_pull_requests(username, warnings)

    # Discover external repositories
    external_names = {
        commit["repository"]["full_name"]
        for commit in global_commits
    }

    for pr in pull_requests:
        external_names.add(
            pr["repository"]["nameWithOwner"]
        )

    for full_name in sorted(external_names):
        if full_name.lower() not in repos:
            repo = get_json(
                f"{BASE_URL}/repos/{full_name}"
            )

            if repo["visibility"] == "public":
                repos[repo["full_name"].lower()] = repo

    repo_data = []

    for repo in repos.values():
        print(f"Collecting {repo['full_name']}...")

        url = repo["url"]

        owned = (
            repo["owner"]["login"].lower()
            == username.lower()
        )

        # Repository metadata
        record = {
            key: repo[key] for key in (
                "id",
                "full_name",
                "name",
                "description",
                "topics",
                "language",
                "size",
                "fork",
                "stargazers_count",
                "forks_count",
                "created_at",
                "updated_at",
                "pushed_at",
                "default_branch",
                "html_url",
            )
        }

        record["owned_by_user"] = owned

        # Languages
        record["languages"] = get_json(
            repo["languages_url"]
        )

        # Commits
        commits = {
            commit["sha"]: commit
            for commit in global_commits
            if commit["repository"]["full_name"].lower()
            == repo["full_name"].lower()
        }.values()

        record["commits"] = [
            {
                "sha": commit["sha"],
                "date": commit["commit"]["author"]["date"],
                "message": commit["commit"]["message"],
                "author_login": (
                    commit.get("author") or {}
                ).get("login"),
                "parents": [
                    parent["sha"]
                    for parent in commit["parents"]
                ],
            }
            for commit in commits
        ]

        # Pull requests and merges
        record["pull_requests"] = [
            pr for pr in pull_requests
            if pr["repository"]["nameWithOwner"].lower()
            == repo["full_name"].lower()
        ]

        # Releases
        releases = get_all_pages(f"{url}/releases")

        record["releases"] = [
            {
                "id": release["id"],
                "tag_name": release["tag_name"],
                "name": release["name"],
                "published_at": release["published_at"],
                "prerelease": release["prerelease"],
                "author_login": (
                    release.get("author") or {}
                ).get("login"),
                "url": release["html_url"],
            }
            for release in releases
            if not release["draft"]
            and release["published_at"]
        ]

        # Documentation
        record["documentation"] = get_documentation(url)

        repo_data.append(record)

    return {
        "user": {
            key: user[key] for key in (
                "id",
                "login",
                "name",
                "avatar_url",
                "created_at",
                "public_repos",
                "followers",
            )
        },
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "repositories": repo_data,
        "search_warnings": list(dict.fromkeys(warnings)),
        "scope": "Public repositories and indexed default-branch commits only",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "username",
        nargs="?",
        default="S1D-4BD"
    )

    args = parser.parse_args()

    try:
        data = extract(args.username)

    except RateLimitError as error:
        print(f"GitHub rate limit: {error}")
        print("Cached requests are saved. Run the same command again later.")
        raise SystemExit(1)

    with open("github_data.json", "w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            indent=4,
            ensure_ascii=False
        )

    print("Saved github_data.json")

    for warning in data["search_warnings"]:
        print(f"WARNING: {warning}")