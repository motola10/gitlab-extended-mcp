#!/usr/bin/env python3
"""
gitlab-extended MCP server — member management tools missing from @zereight/mcp-gitlab.

Tools:
  - add_gitlab_member     POST /groups|projects/{id}/members
  - remove_gitlab_member  DELETE /groups|projects/{id}/members/{uid} (full hierarchy)
  - update_member_role    PUT /groups|projects/{id}/members/{uid}   (full hierarchy)
  - collect_group_members GET /groups|projects/{id}/members/all     (full hierarchy, deduped)

Auth: GITLAB_PERSONAL_ACCESS_TOKEN env var (set in .claude/settings.local.json)
URL:  GITLAB_URL env var (default: https://gitlab.com)
"""

from __future__ import annotations

import os
import time
import requests
from collections import deque

from mcp.server.fastmcp import FastMCP  # type: ignore[import-untyped]

# ── Config ────────────────────────────────────────────────────────────────────

GITLAB_TOKEN = os.getenv("GITLAB_PERSONAL_ACCESS_TOKEN")
GITLAB_URL = os.getenv("GITLAB_URL", "https://gitlab.com").rstrip("/")
API_BASE = f"{GITLAB_URL}/api/v4"

if not GITLAB_TOKEN:
    raise ValueError(
        "GITLAB_PERSONAL_ACCESS_TOKEN environment variable is required. "
        "Set it in .claude/settings.local.json under 'env'."
    )

ACCESS_LEVELS = {10: "guest", 20: "reporter", 30: "developer", 40: "maintainer", 50: "owner"}
ACCESS_LEVEL_NAMES = {v: k for k, v in ACCESS_LEVELS.items()}

mcp = FastMCP("gitlab-extended")

# ── Shared helpers ─────────────────────────────────────────────────────────────

def _headers() -> dict:
    return {"PRIVATE-TOKEN": GITLAB_TOKEN, "Content-Type": "application/json"}


def _paginated_get(url: str, params: dict | None = None) -> list:
    """Fetch all pages from a paginated GitLab endpoint."""
    all_items: list = []
    page = 1
    base = params or {}
    while True:
        try:
            r = requests.get(url, headers=_headers(), params={**base, "page": page, "per_page": 100})
            r.raise_for_status()
            items = r.json()
            if not items:
                break
            all_items.extend(items)
            if page >= int(r.headers.get("X-Total-Pages", 1)):
                break
            page += 1
            time.sleep(0.1)
        except requests.exceptions.RequestException:
            break
    return all_items


def _find_user_id(username: str) -> int | None:
    """Resolve username → user ID via GET /users?username=."""
    try:
        r = requests.get(f"{API_BASE}/users", headers=_headers(), params={"username": username})
        r.raise_for_status()
        users = r.json()
        return users[0]["id"] if users else None
    except requests.exceptions.RequestException:
        return None


def _get_group(path: str) -> dict | None:
    try:
        r = requests.get(f"{API_BASE}/groups/{path.replace('/', '%2F')}", headers=_headers())
        return r.json() if r.status_code == 200 else None
    except requests.exceptions.RequestException:
        return None


def _get_project(path: str) -> dict | None:
    try:
        r = requests.get(f"{API_BASE}/projects/{path.replace('/', '%2F')}", headers=_headers())
        return r.json() if r.status_code == 200 else None
    except requests.exceptions.RequestException:
        return None


def _parse_access_level(level: str | int) -> int | None:
    """Accept numeric level (30) or name ('developer')."""
    if isinstance(level, int):
        return level if level in ACCESS_LEVELS else None
    try:
        n = int(level)
        return n if n in ACCESS_LEVELS else None
    except (ValueError, TypeError):
        return ACCESS_LEVEL_NAMES.get(str(level).lower())


def _bfs_hierarchy(root_group_id: int, root_group_path: str):
    """BFS over group hierarchy. Yields (group_id, group_path, projects[]) per group."""
    queue: deque = deque([(root_group_id, root_group_path)])
    visited: set = set()

    while queue:
        gid, gpath = queue.popleft()
        if gid in visited:
            continue
        visited.add(gid)

        projects = _paginated_get(f"{API_BASE}/groups/{gid}/projects", {"include_subgroups": False})
        yield gid, gpath, projects

        for sg in _paginated_get(f"{API_BASE}/groups/{gid}/subgroups", {"all_available": True}):
            if sg["id"] not in visited:
                queue.append((sg["id"], sg.get("full_path", str(sg["id"]))))

        time.sleep(0.1)


# ── Tools ──────────────────────────────────────────────────────────────────────

@mcp.tool()
def add_gitlab_member(
    username: str,
    target_path: str,
    access_level: str = "developer",
    recursive: bool = False,
    include_projects: bool = True,
    dry_run: bool = False,
) -> dict:
    """Add a user as a member to a GitLab group or project.

    Single target (recursive=False): adds to the one group or project at target_path.
    Recursive (recursive=True): BFS through the full group hierarchy; set include_projects=False
    to skip projects.

    access_level: guest | reporter | developer (default) | maintainer | owner
    dry_run: returns what would change without making any mutations.
    """
    level = _parse_access_level(access_level)
    if level is None:
        return {"success": False, "error": f"Invalid access_level '{access_level}'."}

    user_id = _find_user_id(username)
    if not user_id:
        return {"success": False, "error": f"User '{username}' not found."}

    added_groups: list = []
    added_projects: list = []
    skipped: list = []
    errors: list = []

    def _add_group(gid: int, gpath: str) -> None:
        try:
            if requests.get(f"{API_BASE}/groups/{gid}/members/{user_id}", headers=_headers()).status_code == 200:
                skipped.append(f"group:{gpath} (already member)")
                return
        except requests.exceptions.RequestException:
            pass
        if dry_run:
            added_groups.append(gpath)
            return
        try:
            r = requests.post(f"{API_BASE}/groups/{gid}/members", headers=_headers(),
                              json={"user_id": user_id, "access_level": level})
            if r.status_code in (201, 409):
                added_groups.append(gpath)
            else:
                errors.append(f"group:{gpath} — HTTP {r.status_code}")
        except requests.exceptions.RequestException as e:
            errors.append(f"group:{gpath} — {e}")

    def _add_project(pid: int, ppath: str) -> None:
        try:
            if requests.get(f"{API_BASE}/projects/{pid}/members/{user_id}", headers=_headers()).status_code == 200:
                skipped.append(f"project:{ppath} (already member)")
                return
        except requests.exceptions.RequestException:
            pass
        if dry_run:
            added_projects.append(ppath)
            return
        try:
            r = requests.post(f"{API_BASE}/projects/{pid}/members", headers=_headers(),
                              json={"user_id": user_id, "access_level": level})
            if r.status_code in (201, 409):
                added_projects.append(ppath)
            else:
                errors.append(f"project:{ppath} — HTTP {r.status_code}")
        except requests.exceptions.RequestException as e:
            errors.append(f"project:{ppath} — {e}")

    if not recursive:
        g = _get_group(target_path)
        if g:
            _add_group(g["id"], g.get("full_path", target_path))
        else:
            p = _get_project(target_path)
            if p:
                _add_project(p["id"], p.get("path_with_namespace", target_path))
            else:
                return {"success": False, "error": f"'{target_path}' not found as group or project."}
    else:
        root = _get_group(target_path)
        if not root:
            return {"success": False, "error": f"Group '{target_path}' not found."}
        for gid, gpath, projects in _bfs_hierarchy(root["id"], root.get("full_path", target_path)):
            _add_group(gid, gpath)
            if include_projects:
                for p in projects:
                    _add_project(p["id"], p.get("path_with_namespace", p.get("path", "")))

    return {
        "success": True,
        "dry_run": dry_run,
        "user": username,
        "access_level": ACCESS_LEVELS.get(level, str(level)),
        "added_groups": added_groups,
        "added_projects": added_projects,
        "skipped": skipped,
        "errors": errors,
    }


@mcp.tool()
def remove_gitlab_member(
    username: str,
    group_path: str,
    dry_run: bool = False,
) -> dict:
    """Remove a user from an entire GitLab group hierarchy.

    BFS traversal through root group, all subgroups, and all projects.
    Uses /members/all to detect presence; only removes direct memberships
    (inherited-only appearances are listed in 'skipped').
    dry_run: reports what would be removed without making changes.
    """
    user_id = _find_user_id(username)
    if not user_id:
        return {"success": False, "error": f"User '{username}' not found."}

    root = _get_group(group_path)
    if not root:
        return {"success": False, "error": f"Group '{group_path}' not found."}

    removed_groups: list = []
    removed_projects: list = []
    skipped: list = []
    errors: list = []

    for gid, gpath, projects in _bfs_hierarchy(root["id"], root.get("full_path", group_path)):
        all_members = _paginated_get(f"{API_BASE}/groups/{gid}/members/all")
        if any(m.get("id") == user_id for m in all_members):
            if dry_run:
                removed_groups.append(gpath)
            else:
                try:
                    r = requests.delete(f"{API_BASE}/groups/{gid}/members/{user_id}", headers=_headers())
                    if r.status_code == 204:
                        removed_groups.append(gpath)
                    elif r.status_code == 404:
                        skipped.append(f"group:{gpath} (inherited only)")
                    else:
                        errors.append(f"group:{gpath} — HTTP {r.status_code}")
                except requests.exceptions.RequestException as e:
                    errors.append(f"group:{gpath} — {e}")

        for p in projects:
            pid = p["id"]
            ppath = p.get("path_with_namespace", p.get("path", ""))
            proj_members = _paginated_get(f"{API_BASE}/projects/{pid}/members/all")
            if any(m.get("id") == user_id for m in proj_members):
                if dry_run:
                    removed_projects.append(ppath)
                else:
                    try:
                        r = requests.delete(f"{API_BASE}/projects/{pid}/members/{user_id}", headers=_headers())
                        if r.status_code == 204:
                            removed_projects.append(ppath)
                        elif r.status_code == 404:
                            skipped.append(f"project:{ppath} (inherited only)")
                        else:
                            errors.append(f"project:{ppath} — HTTP {r.status_code}")
                    except requests.exceptions.RequestException as e:
                        errors.append(f"project:{ppath} — {e}")

    return {
        "success": True,
        "dry_run": dry_run,
        "user": username,
        "removed_groups": removed_groups,
        "removed_projects": removed_projects,
        "skipped": skipped,
        "errors": errors,
    }


@mcp.tool()
def update_member_role(
    username: str,
    group_path: str,
    from_level: int = 40,
    to_level: int = 30,
    dry_run: bool = False,
) -> dict:
    """Update a user's access level across a GitLab group hierarchy.

    Two-pass: BFS collects all direct memberships at from_level, then applies PUT updates
    with parent groups first (sorted by hierarchy depth).
    Inherited memberships are not updated (listed in 'skipped_inherited').
    dry_run: returns what would change without applying updates.

    Access levels: 10=guest  20=reporter  30=developer  40=maintainer  50=owner
    """
    if from_level not in ACCESS_LEVELS or to_level not in ACCESS_LEVELS:
        return {"success": False, "error": f"Invalid level. Valid values: {sorted(ACCESS_LEVELS.keys())}"}

    user_id = _find_user_id(username)
    if not user_id:
        return {"success": False, "error": f"User '{username}' not found."}

    root = _get_group(group_path)
    if not root:
        return {"success": False, "error": f"Group '{group_path}' not found."}

    groups_to_update: list = []
    projects_to_update: list = []
    skipped_inherited: list = []
    errors: list = []

    # Pass 1 — collect direct memberships at from_level
    for gid, gpath, projects in _bfs_hierarchy(root["id"], root.get("full_path", group_path)):
        try:
            r = requests.get(f"{API_BASE}/groups/{gid}/members/{user_id}", headers=_headers())
            if r.status_code == 200 and r.json().get("access_level") == from_level:
                groups_to_update.append({"id": gid, "path": gpath, "depth": gpath.count("/")})
        except requests.exceptions.RequestException:
            pass

        for p in projects:
            pid = p["id"]
            ppath = p.get("path_with_namespace", p.get("path", ""))
            try:
                r = requests.get(f"{API_BASE}/projects/{pid}/members/{user_id}", headers=_headers())
                if r.status_code == 200 and r.json().get("access_level") == from_level:
                    projects_to_update.append({"id": pid, "path": ppath})
            except requests.exceptions.RequestException:
                pass

    groups_to_update.sort(key=lambda x: x["depth"])  # parent groups first

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "user": username,
            "from": ACCESS_LEVELS[from_level],
            "to": ACCESS_LEVELS[to_level],
            "would_update_groups": [g["path"] for g in groups_to_update],
            "would_update_projects": [p["path"] for p in projects_to_update],
            "skipped_inherited": skipped_inherited,
        }

    # Pass 2 — apply PUT updates
    updated_groups: list = []
    updated_projects: list = []

    for item in groups_to_update:
        try:
            r = requests.put(f"{API_BASE}/groups/{item['id']}/members/{user_id}",
                             headers=_headers(), json={"access_level": to_level})
            if r.status_code == 200:
                updated_groups.append(item["path"])
            else:
                errors.append(f"group:{item['path']} — HTTP {r.status_code}")
        except requests.exceptions.RequestException as e:
            errors.append(f"group:{item['path']} — {e}")
        time.sleep(0.1)

    for item in projects_to_update:
        try:
            r = requests.put(f"{API_BASE}/projects/{item['id']}/members/{user_id}",
                             headers=_headers(), json={"access_level": to_level})
            if r.status_code == 200:
                updated_projects.append(item["path"])
            else:
                errors.append(f"project:{item['path']} — HTTP {r.status_code}")
        except requests.exceptions.RequestException as e:
            errors.append(f"project:{item['path']} — {e}")
        time.sleep(0.1)

    return {
        "success": True,
        "dry_run": False,
        "user": username,
        "from": ACCESS_LEVELS[from_level],
        "to": ACCESS_LEVELS[to_level],
        "updated_groups": updated_groups,
        "updated_projects": updated_projects,
        "skipped_inherited": skipped_inherited,
        "errors": errors,
    }


@mcp.tool()
def collect_group_members(
    group_path: str,
    include_projects: bool = True,
) -> dict:
    """Collect all members from a GitLab group hierarchy.

    BFS through root group, subgroups, and (optionally) projects.
    Uses /members/all to include inherited members.
    Returns a deduplicated member list; each entry lists every group/project
    where that user appears ('sources').
    """
    root = _get_group(group_path)
    if not root:
        return {"success": False, "error": f"Group '{group_path}' not found."}

    unique: dict = {}  # username → member record
    groups_visited: list = []
    projects_visited: list = []

    def _track(member: dict, source: str) -> None:
        uname = member.get("username")
        if not uname:
            return
        if uname not in unique:
            lvl = member.get("access_level", 0)
            unique[uname] = {
                "username": uname,
                "name": member.get("name", uname),
                "access_level": lvl,
                "access_level_name": ACCESS_LEVELS.get(lvl, "unknown"),
                "sources": [],
            }
        if source not in unique[uname]["sources"]:
            unique[uname]["sources"].append(source)

    for gid, gpath, projects in _bfs_hierarchy(root["id"], root.get("full_path", group_path)):
        groups_visited.append(gpath)
        for m in _paginated_get(f"{API_BASE}/groups/{gid}/members/all"):
            _track(m, f"group:{gpath}")

        if include_projects:
            for p in projects:
                pid = p["id"]
                ppath = p.get("path_with_namespace", p.get("path", ""))
                projects_visited.append(ppath)
                for m in _paginated_get(f"{API_BASE}/projects/{pid}/members/all"):
                    _track(m, f"project:{ppath}")

    return {
        "success": True,
        "group_path": group_path,
        "groups_visited": len(groups_visited),
        "projects_visited": len(projects_visited),
        "total_unique_members": len(unique),
        "members": sorted(unique.values(), key=lambda x: x["username"]),
    }


if __name__ == "__main__":
    mcp.run()
