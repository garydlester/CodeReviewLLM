# -*- coding: utf-8 -*-
"""
Scrape GitHub PR review comments for a user or organization.
- Token is loaded from a local file: git_hub_token.txt (same folder as this script)
- Supports: --owner-type user|org, --since-days N, --fetch-snippet, repo filters, etc.
- Outputs JSON Lines (NDJSON) for easy processing.
- python scrape_reviews.py --owner-type org --owner YourOrgName --since-days 730 --only-private --fetch-snippet --out org_reviews.jsonl
- python scrape_reviews.py --owner-type user --owner YourGitHubUsername --since-days 365 --only-public --fetch-snippet --out my_reviews.jsonl
"""

import os
import sys
import json
import time
import re
import argparse
import datetime as dt
from typing import Dict, Iterable, Optional, Tuple
import fnmatch
import base64
import requests

GITHUB_API = "https://api.github.com"
TOKEN_FILENAME = "git_hub_token.txt"

# -------------------------
# Token loader
# -------------------------
def load_token_from_file(filename: str = TOKEN_FILENAME) -> str:
    """
    Load the GitHub token from a local file.
    File should contain only the token string (ghp_xxxxx...).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, filename)
    try:
        with open(path, "r", encoding="utf-8") as f:
            token = f.read().strip()
        if not token:
            raise ValueError("Token file is empty.")
        return token
    except Exception as e:
        print(f"ERROR: Could not load token from {path}: {e}", file=sys.stderr)
        sys.exit(1)

# -------------------------
# Helpers
# -------------------------

def rate_limit_backoff(resp: requests.Response):
    """
    If we hit a 403 with zero remaining requests, wait until reset.
    """
    try:
        if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
            reset = int(resp.headers.get("X-RateLimit-Reset", "0"))
            wait = max(0, reset - int(time.time()) + 5)
            print(f"[rate-limit] Sleeping {wait}s until reset...", file=sys.stderr)
            time.sleep(wait)
    except Exception:
        # If headers aren't as expected, just pass (raise_for_status will handle the error).
        pass

def paged_get(session: requests.Session, url: str, params: Dict = None) -> Iterable[dict]:
    """
    Generic GitHub pagination with Link headers.
    Yields items (dicts) across all pages.
    """
    params = params or {}
    while url:
        resp = session.get(url, params=params)
        if resp.status_code >= 400:
            rate_limit_backoff(resp)
            resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            # Some endpoints (search) return dicts with 'items'; normalize to list
            data = data.get("items", []) or data.get("data", []) or []
        for item in data:
            yield item
        # pagination
        link = resp.headers.get("Link", "")
        next_url = None
        if link:
            for part in [p.strip() for p in link.split(",")]:
                if 'rel="next"' in part:
                    next_url = part[part.find("<")+1:part.find(">")]
                    break
        url = next_url
        params = None  # only on first page

# -------------------------
# Repo discovery
# -------------------------

def get_repos_for_owner(session: requests.Session, owner: str, owner_type: str,
                        only_private: bool, only_public: bool,
                        name_glob: Optional[str]) -> Iterable[dict]:
    """
    Supports:
      - org repos:  GET /orgs/{org}/repos
      - user repos: GET /users/{username}/repos (public)
      + /user/repos (private the token can access)
    Filters by privacy and optional glob on repo name.
    """
    if owner_type == "org":
        url = f"{GITHUB_API}/orgs/{owner}/repos"
        repos = paged_get(session,
                          url,
                          params={
                              "type": "all",
                              "per_page": 100,
                              "sort": "updated",
                              "direction": "desc"
                          })
        for r in repos:
            if only_private and not r.get("private"):
                continue
            if only_public and r.get("private"):
                continue
            if name_glob and not fnmatch.fnmatch(r["name"], name_glob):
                continue
            yield r

    elif owner_type == "user":
        # Public repos for that username (owner)
        url_public = f"{GITHUB_API}/users/{owner}/repos"
        for r in paged_get(session,
                           url_public,
                           params={
                               "type": "all",
                               "per_page": 100,
                               "sort": "updated",
                               "direction": "desc"
                           }):
            if only_private and not r.get("private"):
                continue
            if only_public and r.get("private"):
                continue
            if name_glob and not fnmatch.fnmatch(r["name"], name_glob):
                continue
            yield r

        # Private repos the token can see (includes those you own/collaborate on)
        url_auth_user_repos = f"{GITHUB_API}/user/repos"
        for r in paged_get(session,
                           url_auth_user_repos,
                           params={
                               "visibility": "all",
                               "per_page": 100, "sort":
                               "updated", "direction": "desc"
                           }):
            # Only include repos actually owned by the specified user
            if r.get("owner", {}).get("login") != owner:
                continue
            if only_private and not r.get("private"):
                continue
            if only_public and r.get("private"):
                continue
            if name_glob and not fnmatch.fnmatch(r["name"], name_glob):
                continue
            yield r
    else:
        raise ValueError("--owner-type must be 'user' or 'org'")

# -------------------------
# PRs and comments
# -------------------------

def get_repo_prs(session: requests.Session, owner: str, repo: str) -> Iterable[dict]:
    """sorted by updated desc to allow early break when outside window"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls"
    
    return paged_get(session,
                     url,
                     params={
                         "state": "all",
                         "per_page": 100,
                         "sort": "updated",
                         "direction": "desc"
                     })

def get_pr_review_comments(
        session: requests.Session, owner: str, repo: str, pr_number: int
) -> Iterable[dict]:
    """Get comments"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/comments"
    return paged_get(session, url, params={"per_page": 100})

def get_pr_reviews(session: requests.Session,
                   owner: str, repo: str, pr_number: int) -> Iterable[dict]:
    """Get Reviews"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
    return paged_get(session, url, params={"per_page": 100})

def get_issue_comments(session: requests.Session,
                       owner: str, repo: str, issue_number: int) -> Iterable[dict]:
    """Get issue comments"""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/issues/{issue_number}/comments"
    return paged_get(session, url, params={"per_page": 100})

def within_window(updated_at: str, since_dt: dt.datetime) -> bool:
    """Get within time frame window"""
    return parse_date(updated_at) >= since_dt

# -------------------------
# Snippet fetching
# -------------------------

def get_file_at_commit(session: requests.Session,
                       owner: str, repo: str, path: str, commit_sha: str) -> Optional[str]:
    """
    Fetch file contents at a specific commit ref via contents API.
    Returns decoded UTF-8 text or None. Permissions needed: 
    Repository -> Contents: Read
    """
    url = f"{GITHUB_API}/repos/{owner}/{repo}/contents/{path}"
    resp = session.get(url, params={"ref": commit_sha})
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        rate_limit_backoff(resp)
        resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return None
    try:
        content = base64.b64decode(data.get("content", "").encode("utf-8"), validate=False)
        return content.decode("utf-8", errors="replace")
    except Exception:
        return None

HUNK_HEADER_RE = re.compile(r"@@\s*-\d+(?:,\d+)?\s*\+\s*(\d+)(?:,(\d+))?\s*@@")

def infer_target_line_from_comment(comment: dict) -> Optional[int]:
    """
    Best-effort mapping to a target 'new file' line number.
    Priority:
      1) 'line' (newer field) or 'original_line' if present
      2) Parse 'diff_hunk' and map to the last '+' line as fallback
    """
    for key in ("line", "original_line"):
        v = comment.get(key)
        if isinstance(v, int):
            return v

    diff = comment.get("diff_hunk") or ""
    if not diff:
        return None

    header_line = None
    for line in diff.splitlines():
        if line.startswith("@@"):
            header_line = line
            break
    if not header_line:
        return None

    m = HUNK_HEADER_RE.search(header_line)
    if not m:
        return None

    start_new = int(m.group(1))
    curr = start_new
    target_line = None
    for line in diff.splitlines()[1:]:
        if line.startswith("+"):
            target_line = curr     # last '+' line encountered
            curr += 1
        elif line.startswith(" "):
            curr += 1
        elif line.startswith("-"):
            # deletions do not advance new-file line counter
            pass
    return target_line

def slice_snippet(src: str, center_line: int, context: int) -> Tuple[str, int, int]:
    """
    Return a code snippet around 1-indexed center_line with +/- context.
    """
    lines = src.splitlines()
    n = len(lines)
    if n == 0:
        return "", 1, 1
    if center_line < 1 or center_line > n:
        # Out of range: return a head slice
        start = 1
        end = min(n, 2 * context + 1)
        snippet = "\n".join(lines[start-1:end])
        return snippet, start, end
    start = max(1, center_line - context)
    end = min(n, center_line + context)
    snippet = "\n".join(lines[start-1:end])
    return snippet, start, end

# Always use UTC with timezone awareness
def parse_date(s: str) -> dt.datetime:
    """This will parse utc now"""
    # GitHub dates are UTC in ISO 8601 (e.g., "2025-08-29T12:34:56Z")
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


# -------------------------
# Main
# -------------------------

def as_jsonl(record: dict) -> str:
    """Create JSONL structure"""
    return json.dumps(record, ensure_ascii=False)

def main():
    """This is the main function"""
    ap = argparse.ArgumentParser(
        description="Scrape GitHub PR review comments for a " \
        "user or org (token from git_hub_token.txt)."
    )
    ap.add_argument("--owner-type", choices=["user", "org"], required=True,
                    help="Scrape a personal account (user) or an organization (org).")
    ap.add_argument("--owner",
                    required=True,
                    help="Login/handle of the user or org (e.g., my-username or my-org).")
    ap.add_argument("--since-days",
                    type=int,
                    default=730,
                    help="Look back this many days (default: ~2 years).")
    ap.add_argument("--out", default="github_review_comments.jsonl", help="Output JSONL file.")
    ap.add_argument("--reviewer",
                    default=None, help="Optional: filter to a specific reviewer login.")
    ap.add_argument("--only-private", action="store_true", help="Only private repos.")
    ap.add_argument("--only-public", action="store_true", help="Only public repos.")
    ap.add_argument("--repo-glob",
                    default=None,
                    help="Optional glob to match repo names, e.g. 'web-*' or '*service*'.")
    ap.add_argument("--fetch-snippet",
                    action="store_true",
                    help="Fetch code snippet at commit/path for inline review comments.")
    ap.add_argument("--context-lines",
                    type=int,
                    default=3,
                    help="Lines of context above/below the target line (default 3).")
    args = ap.parse_args()

    if args.only_private and args.only_public:
        print("ERROR: --only-private and --only-public are mutually exclusive.", file=sys.stderr)
        sys.exit(1)

    # Load token from local file
    token = load_token_from_file(TOKEN_FILENAME)

    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }
    session = requests.Session()
    session.headers.update(headers)

    since_dt = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.since_days)
    total_written = 0

    with open(args.out, "w", encoding="utf-8") as f:
        for repo in get_repos_for_owner(session, args.owner, args.owner_type,
                                        args.only_private, args.only_public, args.repo_glob):
            owner_login = repo["owner"]["login"]
            repo_name = repo["name"]
            print(f"[repo] {owner_login}/{repo_name}", file=sys.stderr)

            # Iterate PRs (updated desc); break early when older than window
            for pr in get_repo_prs(session, owner_login, repo_name):
                updated_at = pr["updated_at"]
                if not within_window(updated_at, since_dt):
                    break

                pr_number = pr["number"]
                pr_created_at = pr["created_at"]
                pr_merged = (pr.get("merged_at") is not None)
                pr_author = pr.get("user", {}).get("login")

                # 1) Inline review comments (most useful training signal)
                for c in get_pr_review_comments(session, owner_login, repo_name, pr_number):
                    author = c.get("user", {}).get("login")
                    if args.reviewer and author != args.reviewer:
                        continue

                    record = {
                        "type": "review_comment",
                        "owner_type": args.owner_type,
                        "owner": args.owner,
                        "repo": repo_name,
                        "pr_number": pr_number,
                        "pr_author": pr_author,
                        "pr_created_at": pr_created_at,
                        "pr_updated_at": updated_at,
                        "pr_merged": pr_merged,
                        "comment_id": c.get("id"),
                        "author": author,
                        "author_association": c.get("author_association"),
                        "created_at": c.get("created_at"),
                        "updated_at": c.get("updated_at"),
                        "path": c.get("path"),
                        "position": c.get("position"),
                        "original_position": c.get("original_position"),
                        "line": c.get("line"),
                        "original_line": c.get("original_line"),
                        "commit_id": c.get("commit_id"),
                        "original_commit_id": c.get("original_commit_id"),
                        "in_reply_to_id": c.get("in_reply_to_id"),
                        "body": c.get("body"),
                        "diff_hunk": c.get("diff_hunk"),
                        "html_url": c.get("html_url")
                    }

                    # Optional: fetch snippet at commit+path
                    if args.fetch_snippet and c.get("path") and c.get("commit_id"):
                        file_text = get_file_at_commit(session, owner_login, repo_name, c["path"], c["commit_id"])
                        if file_text:
                            target_line = infer_target_line_from_comment(c)
                            if target_line:
                                snippet, start, end = slice_snippet(file_text, target_line, args.context_lines)
                                record["code_snippet"] = snippet
                                record["snippet_start_line"] = start
                                record["snippet_end_line"] = end
                                record["snippet_target_line"] = target_line
                            else:
                                # fallback: include diff hunk if we cannot map the exact line
                                record["code_snippet"] = c.get("diff_hunk")

                    f.write(as_jsonl(record) + "\n")
                    total_written += 1

                # 2) Review objects (APPROVED / CHANGES_REQUESTED / COMMENTED)
                for r in get_pr_reviews(session, owner_login, repo_name, pr_number):
                    author = r.get("user", {}).get("login")
                    if args.reviewer and author != args.reviewer:
                        continue
                    record = {
                        "type": "review",
                        "owner_type": args.owner_type,
                        "owner": args.owner,
                        "repo": repo_name,
                        "pr_number": pr_number,
                        "pr_author": pr_author,
                        "pr_created_at": pr_created_at,
                        "pr_updated_at": updated_at,
                        "pr_merged": pr_merged,
                        "review_id": r.get("id"),
                        "author": author,
                        "author_association": r.get("author_association"),
                        "state": r.get("state"),  # APPROVED/CHANGES_REQUESTED/COMMENTED
                        "submitted_at": r.get("submitted_at"),
                        "body": r.get("body"),
                        "html_url": r.get("html_url")
                    }
                    f.write(as_jsonl(record) + "\n")
                    total_written += 1

                # 3) PR "issue" comments (top-level conversation)
                for ic in get_issue_comments(session, owner_login, repo_name, pr_number):
                    author = ic.get("user", {}).get("login")
                    if args.reviewer and author != args.reviewer:
                        continue
                    record = {
                        "type": "issue_comment",
                        "owner_type": args.owner_type,
                        "owner": args.owner,
                        "repo": repo_name,
                        "pr_number": pr_number,
                        "pr_author": pr_author,
                        "pr_created_at": pr_created_at,
                        "pr_updated_at": updated_at,
                        "pr_merged": pr_merged,
                        "comment_id": ic.get("id"),
                        "author": author,
                        "author_association": ic.get("author_association"),
                        "created_at": ic.get("created_at"),
                        "updated_at": ic.get("updated_at"),
                        "body": ic.get("body"),
                        "html_url": ic.get("html_url")
                    }
                    f.write(as_jsonl(record) + "\n")
                    total_written += 1

    print(f"[done] Wrote {total_written} records to {args.out}", file=sys.stderr)

if __name__ == "__main__":
    main()
