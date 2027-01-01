import json
import os
import sys
import time
from pathlib import Path

import requests

GRAPHQL_URL = "https://api.github.com/graphql"
CATALOG_PATH = Path("data/catalog.json")
MAX_LISTS = 32
MAX_LIST_NAME_LEN = 20
SLEEP_SECONDS = 0.3

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() in ("1", "true", "yes")
IS_PRIVATE = os.environ.get("LISTS_PRIVATE", "false").lower() in ("1", "true", "yes")


def graphql(query, variables=None):
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(
        GRAPHQL_URL,
        json={"query": query, "variables": variables or {}},
        headers=headers,
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"GraphQL HTTP {resp.status_code}: {resp.text}")
    payload = resp.json()
    if "errors" in payload:
        raise RuntimeError(f"GraphQL errors: {json.dumps(payload['errors'], ensure_ascii=False)}")
    return payload["data"]


def normalize_list_name(raw_name, used_names):
    clean = " ".join(raw_name.strip().split())
    candidate = clean[:MAX_LIST_NAME_LEN].strip() or "General"
    if candidate.lower() not in used_names or used_names[candidate.lower()] == raw_name:
        used_names[candidate.lower()] = raw_name
        return candidate
    index = 2
    while True:
        suffix = f" {index}"
        alt = (clean[: MAX_LIST_NAME_LEN - len(suffix)].strip() + suffix).strip()
        if alt.lower() not in used_names:
            used_names[alt.lower()] = raw_name
            return alt
        index += 1


def fetch_existing_lists():
    query = """
    query($cursor: String) {
      viewer {
        lists(first: 100, after: $cursor) {
          pageInfo { hasNextPage endCursor }
          nodes { id name description isPrivate }
        }
      }
    }
    """
    lists_by_name = {}
    all_lists = []
    cursor = None
    while True:
      data = graphql(query, {"cursor": cursor})
      conn = data["viewer"]["lists"]
      for node in conn["nodes"]:
          all_lists.append(node)
          lists_by_name[node["name"].lower()] = node
      if not conn["pageInfo"]["hasNextPage"]:
          break
      cursor = conn["pageInfo"]["endCursor"]

    items_query = """
    query($listId: ID!, $cursor: String) {
      node(id: $listId) {
        ... on UserList {
          items(first: 100, after: $cursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
              ... on Repository { databaseId }
            }
          }
        }
      }
    }
    """
    repo_lists = {}
    for lst in all_lists:
        cursor = None
        while True:
            data = graphql(items_query, {"listId": lst["id"], "cursor": cursor})
            items = data["node"]["items"]
            for node in items["nodes"]:
                db_id = node.get("databaseId")
                if db_id is not None:
                    repo_lists.setdefault(db_id, set()).add(lst["id"])
            if not items["pageInfo"]["hasNextPage"]:
                break
            cursor = items["pageInfo"]["endCursor"]

    return lists_by_name, repo_lists


def fetch_starred_node_ids():
    query = """
    query($cursor: String) {
      viewer {
        starredRepositories(first: 100, after: $cursor) {
          pageInfo { hasNextPage endCursor }
          nodes { id databaseId }
        }
      }
    }
    """
    mapping = {}
    cursor = None
    while True:
        data = graphql(query, {"cursor": cursor})
        conn = data["viewer"]["starredRepositories"]
        for node in conn["nodes"]:
            mapping[node["databaseId"]] = node["id"]
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
    return mapping


def create_user_list(name, description):
    mutation = """
    mutation($name: String!, $desc: String, $isPrivate: Boolean) {
      createUserList(input: {name: $name, description: $desc, isPrivate: $isPrivate}) {
        list { id name description isPrivate }
      }
    }
    """
    data = graphql(mutation, {"name": name, "desc": description[:160], "isPrivate": IS_PRIVATE})
    return data["createUserList"]["list"]


def update_repo_lists(repo_node_id, list_ids):
    mutation = """
    mutation($itemId: ID!, $listIds: [ID!]!) {
      updateUserListsForItem(input: {itemId: $itemId, listIds: $listIds}) {
        user { login }
      }
    }
    """
    graphql(mutation, {"itemId": repo_node_id, "listIds": list_ids})


def main():
    if not GITHUB_TOKEN:
        print("GITHUB_TOKEN is missing.", file=sys.stderr)
        sys.exit(1)
    if not CATALOG_PATH.exists():
        print(f"{CATALOG_PATH} not found.", file=sys.stderr)
        sys.exit(1)

    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    repos = catalog.get("repos", [])
    if not repos:
        print("No repositories in data/catalog.json.")
        return

    lists_by_name, repo_lists = fetch_existing_lists()
    starred_ids = fetch_starred_node_ids()
    print(f"Loaded {len(repos)} catalog repos | {len(lists_by_name)} lists | {len(starred_ids)} stars")

    used_names = {info["name"].lower(): info["name"] for info in lists_by_name.values()}
    raw_to_list_name = {}
    for cat in sorted({(r.get("category") or "").strip() for r in repos if (r.get("category") or "").strip()}):
        raw_to_list_name[cat] = normalize_list_name(cat, used_names)

    for raw_cat, list_name in raw_to_list_name.items():
        key = list_name.lower()
        if key in lists_by_name:
            continue
        if len(lists_by_name) >= MAX_LISTS:
            print(f"Reached max {MAX_LISTS} lists; skipping '{list_name}'")
            continue
        if DRY_RUN:
            print(f"[DRY RUN] Would create list: '{list_name}' ({raw_cat})")
            lists_by_name[key] = {"id": f"DRY_{key}", "name": list_name}
        else:
            created = create_user_list(list_name, f"Auto-synced: {raw_cat}")
            lists_by_name[key] = created
            print(f"Created list: '{created['name']}'")
            time.sleep(SLEEP_SECONDS)

    updated = 0
    already = 0
    skipped = 0
    for entry in repos:
        db_id = entry.get("id")
        raw_cat = (entry.get("category") or "").strip()
        if not db_id or not raw_cat:
            continue
        list_name = raw_to_list_name.get(raw_cat)
        if not list_name or list_name.lower() not in lists_by_name:
            continue
        repo_node_id = starred_ids.get(db_id)
        if not repo_node_id:
            skipped += 1
            continue
        target_id = lists_by_name[list_name.lower()]["id"]
        current_ids = repo_lists.get(db_id, set())
        if target_id in current_ids:
            already += 1
            continue
        new_ids = sorted(current_ids | {target_id})
        if DRY_RUN:
            print(f"[DRY RUN] Would add {entry.get('repo', db_id)} -> '{list_name}'")
        else:
            update_repo_lists(repo_node_id, new_ids)
            repo_lists.setdefault(db_id, set()).add(target_id)
            print(f"Added {entry.get('repo', db_id)} -> '{list_name}'")
            time.sleep(SLEEP_SECONDS)
        updated += 1

    print(f"Done! Updated: {updated} | Already in list: {already} | Skipped: {skipped}")


if __name__ == "__main__":
    main()
