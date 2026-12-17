"""Present applications and process ancestry without introducing action targets."""

import re
from collections import defaultdict

ROLES = {"main": "主程序", "sandbox": "隔离环境", "decoder": "解码器"}


def application_key(task):
    if member := task.get("gallery"):
        return f"gallery:{member['pid']}:{member['start']}"
    return task.get("scope")


def task_name(task):
    if member := task.get("gallery"):
        return "Sky Gallery · " + ROLES[member["role"]]
    return task["name"]


def display_name(scope):
    if scope.startswith("gallery:"):
        return "Sky Gallery"
    unit = scope.rsplit("/", 1)[-1].removeprefix("app-")
    if unit.endswith(".scope"):
        unit = unit[:-6].rsplit("-", 1)[0]
    else:
        unit = unit.removesuffix(".service").split("@", 1)[0]
    return re.sub(r"\\x2[dD]", "-", unit)


def application_rows(records, ordered, collapsed, *, rank=None, pins=frozenset()):
    groups = {}
    for key in ordered:
        task = records[key]
        scope = application_key(task)
        uid = task.get("uid")
        if task.get("exited") or not scope or uid is None:
            groups[key] = [key]
        else:
            groups.setdefault((key[0], "app", uid, scope), []).append(key)

    headers = {}
    for key, members in groups.items():
        if key[1] != "app":
            headers[key] = dict(records[key], unattributed=True)
            continue
        usage = [records[k].get("cpu") for k in members]
        headers[key] = {
            "name": display_name(key[3]),
            "uid": key[2],
            "scope": key[3],
            "members": len(members),
            "group": True,
            "rss": None,
            "cpu": sum(usage) if None not in usage else None,
            "threads": sum(records[k]["threads"] for k in members),
        }

    # Rank complete blocks by their visible header, including when collapsed.
    # For non-additive fields the original first-member order is preserved.
    keys = list(headers)
    if rank is not None:
        keys.sort(key=lambda k: (pins.isdisjoint(groups[k]), rank(headers[k])))
    result = []
    for key in keys:
        result.append((key, headers[key]))
        if key[1] == "app" and key not in collapsed:
            result.extend((k, dict(records[k], depth=1)) for k in groups[key])
    return result


def tree_rows(records, ordered, collapsed):
    """Walk iteratively. Incomplete ancestry and even cycles must not lose rows."""
    by_pid = {records[k]["pid"]: k for k in ordered if not records[k].get("exited")}
    children = defaultdict(list)
    roots = []
    for key in ordered:
        task = records[key]
        parent = by_pid.get(task["parent"])
        if parent is None or parent == key or task.get("exited") or parent[2] > key[2]:
            roots.append(key)
        else:
            children[parent].append(key)
    rows = []
    seen = set()
    for root in [*roots, *ordered]:
        if root in seen:
            continue
        stack = [(root, 0, True)]
        while stack:
            key, depth, visible = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            descendants = children.get(key, ())
            if visible:
                rows.append((key, dict(records[key], depth=depth, expandable=bool(descendants))))
            expanded = visible and key not in collapsed
            stack.extend((child, depth + 1, expanded) for child in reversed(descendants))
    return rows


def show_displaced_parents(rows, view):
    """A locked or appended row must never point at the wrong visual parent.

    Group and tree rows are fresh display copies. Keep the raw process snapshot
    and action keys untouched, even when the parent is no longer adjacent.
    """
    header = None
    ancestors = []
    for row in rows:
        depth = row.get("depth", 0)
        if view == "apps":
            if row.get("group"):
                header = row["uid"], row["scope"]
            elif depth and header != (row["uid"], application_key(row)):
                row["parent_hint"] = "应用 " + display_name(application_key(row))
                row["depth"] = 0
                header = None
            elif not depth:
                header = None
        else:
            del ancestors[depth:]
            if depth and (len(ancestors) != depth or ancestors[-1] != row["parent"]):
                row["parent_hint"] = f"父 PID {row['parent']}"
                row["depth"] = 0
                ancestors.clear()
            ancestors.append(None if row.get("exited") else row["pid"])
