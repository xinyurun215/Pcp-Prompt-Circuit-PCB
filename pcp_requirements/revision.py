"""Apply only requirement changes authorized by an independent source review."""
from copy import deepcopy

from .chat_producer import ChatError, align_quotes
from .order import is_key, nonempty
from .structure import validate


def _supports(row, scope):
    return any(ref["source"] == scope["source"] and scope["quote"] in ref["quote"]
               for ref in row["sources"])


def revision_scopes(order, leaves, scopes):
    if not isinstance(scopes, list):
        raise ChatError("incomplete_review")
    claimed = set()
    for scope in scopes:
        if (not isinstance(scope, dict) or set(scope) != {"action", "keys", "source", "quote", "reason"}
                or not all(nonempty(scope[field]) for field in ("action", "source", "quote", "reason"))
                or scope["quote"] not in order["sources"].get(scope["source"], {}).get("text", "")):
            raise ChatError("incomplete_review")
        action, keys = scope["action"], scope["keys"]
        if (not isinstance(keys, list) or not all(is_key(key) for key in keys)
                or len(set(keys)) != len(keys) or not set(keys) <= leaves.keys() - claimed):
            raise ChatError("incomplete_review")
        originals = [leaves[key] for key in keys]
        if ((action == "add" and keys) or (action in ("promote", "split") and len(keys) != 1)
                or (action == "merge" and len(keys) < 2)
                or action not in ("add", "promote", "split", "merge")
                or any(row["classification"] != "explicit" for row in originals)
                or (originals and not any(_supports(row, scope) for row in originals))
                or (action == "promote" and originals[0]["priority"] != "preference")
                or (action == "merge" and len({(r["parent"], r["priority"]) for r in originals}) != 1)):
            raise ChatError("incomplete_review")
        claimed.update(keys)
    return scopes


def apply_revisions(order, candidate, scopes, changes):
    if not isinstance(changes, list) or len(changes) != len(scopes):
        raise ChatError("invalid_requirement_patch")
    changes = deepcopy(changes)
    nodes = {row["key"]: row for row in candidate["nodes"]}
    occupied = nodes.keys() | {issue["key"] for issue in candidate["issues"]}
    replacements, additions, links, seen = {}, [], {}, set()
    for change in changes:
        if (not isinstance(change, dict) or set(change) != {"scope", "rows"}
                or type(change["scope"]) is not int or not 0 <= change["scope"] < len(scopes)
                or change["scope"] in seen or not isinstance(change["rows"], list)):
            raise ChatError("invalid_requirement_patch")
        index, rows = change["scope"], change["rows"]
        seen.add(index)
        scope = scopes[index]
        action, keys = scope["action"], scope["keys"]
        if ((len(rows) < 2 if action == "split" else len(rows) != 1)
                or not all(isinstance(row, dict) and is_key(row.get("key"))
                           and row.get("kind") == "requirement" and row.get("classification") == "explicit"
                           and row.get("priority") in ("hard", "preference") for row in rows)):
            raise ChatError("invalid_requirement_patch")
        result_keys = [row["key"] for row in rows]
        if (len(set(result_keys)) != len(rows) or (keys and result_keys[0] != keys[0])
                or (set(result_keys[1:] if keys else result_keys) & occupied)):
            raise ChatError("invalid_requirement_patch")
        occupied.update(result_keys)
        align_quotes(order, rows)
        if action == "add":
            additions.extend(rows)
            continue
        first = nodes[keys[0]]
        if action == "promote":
            if rows != [dict(first, priority="hard")]:
                raise ChatError("invalid_requirement_patch")
        elif any(row.get("parent") != first["parent"] or row["priority"] != first["priority"] for row in rows):
            raise ChatError("invalid_requirement_patch")
        replacements.update(dict.fromkeys(keys, ()))
        replacements[keys[0]] = rows
        links.update(dict.fromkeys(keys, result_keys))

    revised = dict(candidate, nodes=[item for row in candidate["nodes"]
                                    for item in replacements.get(row["key"], [row])] + additions,
                   issues=[dict(issue, affects=list(dict.fromkeys(
                       target for key in issue["affects"] for target in links.get(key, [key]))))
                           for issue in candidate["issues"]])
    if validate(order, revised):
        raise ChatError("invalid_requirement_patch")
    for change in changes:
        scope, rows = scopes[change["scope"]], change["rows"]
        if not any(_supports(row, scope) for row in rows):
            raise ChatError("invalid_requirement_patch")
        if any(ref not in [new_ref for row in rows for new_ref in row["sources"]]
               for key in scope["keys"] for ref in nodes[key]["sources"]):
            raise ChatError("invalid_requirement_patch")
    return revised
