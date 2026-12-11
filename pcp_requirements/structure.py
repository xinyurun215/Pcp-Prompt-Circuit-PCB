"""Validate a proposal against the source without access to the producer or review."""
from collections import Counter
from .order import is_key, nonempty

LEAF_FIELDS = {"key", "parent", "kind", "statement", "classification", "priority",
               "sources", "acceptance"}
GROUP_FIELDS = {"key", "parent", "kind", "label"}
QUESTION_FIELDS = {"key", "kind", "classification", "scope", "question", "affects", "sources"}
CONFLICT_FIELDS = {"key", "kind", "explanation", "affects"}


def validate(order, candidate):
    errors = []

    def record(code, location):
        errors.append({"code": code, "at": location})

    if not isinstance(candidate, dict) or set(candidate) != {
            "schema", "order_id", "source_sha256", "nodes", "issues"
    } or candidate.get("schema") != "pcp.proposal.v1":
        return [{"code": "proposal_shape", "at": "proposal"}]
    if candidate["order_id"] != order["order_id"] or candidate["source_sha256"] != order["source_sha256"]:
        record("source_version_mismatch", "proposal")
    if not isinstance(candidate["nodes"], list) or not isinstance(candidate["issues"], list):
        return errors + [{"code": "proposal_lists", "at": "proposal"}]

    def citations(refs, where):
        if not isinstance(refs, list) or not refs:
            record("source_required", where)
            return
        seen = set()
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {"source", "start", "end", "quote"}:
                record("citation_shape", where)
                continue
            source_id, start, end, quote = (ref[name] for name in ("source", "start", "end", "quote"))
            if not is_key(source_id) or source_id not in order["sources"]:
                record("unknown_source", where)
                continue
            text = order["sources"][source_id]["text"]
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
                    or not nonempty(quote) or text[start:end] != quote):
                record("source_span_mismatch", where)
                continue
            identity = (source_id, start, end)
            if identity in seen:
                record("duplicate_citation", where)
            seen.add(identity)

    nodes = {}
    keys = Counter()
    for index, node in enumerate(candidate["nodes"]):
        where = f"node[{index}]"
        if not isinstance(node, dict) or not is_key(node.get("key")):
            record("node_key", where)
            continue
        key = node["key"]
        keys[key] += 1
        nodes.setdefault(key, node)
        parent = node.get("parent")
        if parent is not None and not is_key(parent):
            record("bad_parent_key", key)
        if node.get("kind") == "group":
            if set(node) != GROUP_FIELDS or not nonempty(node.get("label")):
                record("group_shape", key)
        elif node.get("kind") == "requirement":
            if set(node) != LEAF_FIELDS or not nonempty(node.get("statement")):
                record("requirement_shape", key)
            if node.get("classification") not in ("explicit", "inferred"):
                record("requirement_classification", key)
            if node.get("priority") not in ("hard", "preference"):
                record("priority", key)
            citations(node.get("sources"), key)
            acceptance = node.get("acceptance")
            valid = (isinstance(acceptance, list) and bool(acceptance) and
                     all(isinstance(check, dict) and set(check) == {"given", "when", "then"}
                         and all(nonempty(value) for value in check.values()) for check in acceptance))
            if not valid:
                record("acceptance_required", key)
        else:
            record("node_kind", key)

    for key, count in keys.items():
        if count > 1:
            record("duplicate_node", key)
    roots = [key for key, node in nodes.items() if node.get("parent") is None]
    if len(roots) != 1 or nodes[roots[0]].get("kind") != "group":
        record("root_count_or_type", "nodes")
    children = {key: [] for key in nodes}
    for key, node in nodes.items():
        parent = node.get("parent")
        if parent is None:
            continue
        if is_key(parent) and parent in nodes:
            children[parent].append(key)
        else:
            record("missing_parent", key)
    for key, child_keys in children.items():
        if nodes[key].get("kind") == "requirement" and child_keys:
            record("requirement_not_leaf", key)
        if nodes[key].get("kind") == "group" and not child_keys and key not in roots:
            record("empty_group", key)
    # Follow every parent chain, including detached components; no recursion on input.
    settled = set()
    for key in nodes:
        visiting = set()
        link = key
        while is_key(link) and link in nodes and link not in settled:
            if link in visiting:
                record("cycle", link)
                break
            visiting.add(link)
            link = nodes[link].get("parent")
        settled.update(visiting)
    if len(roots) == 1:
        stack, reached = list(roots), set()
        while stack:
            key = stack.pop()
            if key not in reached:
                reached.add(key)
                stack.extend(children[key])
        for key in sorted(set(nodes) - reached):
            record("unreachable", key)

    leaves = {key for key, item in nodes.items() if item.get("kind") == "requirement"}
    issue_keys = set()
    confirmed_questions = set()
    for index, issue in enumerate(candidate["issues"]):
        where = f"issue[{index}]"
        if not isinstance(issue, dict) or not is_key(issue.get("key")):
            record("issue_key", where)
            continue
        key = issue["key"]
        if key in issue_keys:
            record("duplicate_issue", key)
        issue_keys.add(key)
        affects = issue.get("affects")
        if (not isinstance(affects, list) or any(not is_key(link) for link in affects)
                or len(affects) != len(set(affects)) or not set(affects) <= leaves):
            record("issue_links", key)
            continue
        if issue.get("kind") == "question":
            if (set(issue) != QUESTION_FIELDS or issue.get("scope") not in ("function", "acceptance")
                    or issue.get("classification") not in ("unknown", "inferred")
                    or not nonempty(issue.get("question"))):
                record("question_shape", key)
            citations(issue.get("sources"), key)
            if issue.get("classification") == "inferred":
                if not affects or any(nodes[link].get("classification") != "inferred"
                                      or nodes[link].get("priority") != "hard" for link in affects):
                    record("inference_question_links", key)
                else:
                    confirmed_questions.update(affects)
        elif issue.get("kind") == "conflict":
            if set(issue) != CONFLICT_FIELDS or len(affects) < 2 or not nonempty(issue.get("explanation")):
                record("conflict_shape", key)
        else:
            record("issue_kind", key)
    for key in sorted(leaves):
        leaf = nodes[key]
        if (leaf.get("classification") == "inferred" and leaf.get("priority") == "hard"
                and key not in confirmed_questions):
            record("hard_inference_requires_question", key)
    return errors
