"""R1..R10 validator — MVP subset of AWP's R1..R32.

Each rule is a single function so operators can extend the registry without
touching this module. Rules raise WorkflowInvalid with a stable error code.

| Code  | Rule                                                                |
|-------|---------------------------------------------------------------------|
| R1    | awp version present and parseable                                   |
| R2    | workflow.name is a non-empty snake_case-ish identifier              |
| R3    | workflow.description is a non-empty string                          |
| R4    | orchestration.engine is "dag" or "chat" (delegation_loop routes to  |
|       | the separate ACS R1-R36 validator, never reaches this module)       |
| R5    | orchestration.graph is a non-empty list                             |
| R6    | every node has a unique id (slug-shape)                             |
| R7    | every node has a known type (NODE_TYPES key)                        |
| R8    | depends_on entries refer to existing node ids                       |
| R9    | the graph has no cycles                                             |
| R10   | every node passes its own type's validator (delegation_loop needs   |
|       | a manager + budget, fan_out needs an items_from, etc.)              |
| R9    | (also) selectors read only ancestors; `branch:` names a case of    |
|       | every direct route; no non-merge join of exclusive route branches   |
| R11   | engine "chat" requires >= 1 answer/ask_human node (ADR-0188 M7) —   |
|       | otherwise a chat-engine workflow could never actually turn-pause    |
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .node_resources import check_graph
from .node_types import NODE_TYPES, validate_common_fields

if TYPE_CHECKING:
    from .storage import WorkflowDoc


_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class WorkflowInvalid(Exception):
    """Raised when validation fails. The .code field carries the rule id."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def _r0_shape(doc: "WorkflowDoc") -> None:
    """A-10: a malformed document is a WorkflowInvalid, never a TypeError/RecursionError from
    a later rule. Checks only the container shapes the other rules iterate over."""
    if not isinstance(doc.orchestration, dict):
        raise WorkflowInvalid("R5", "orchestration must be a mapping")
    graph = (doc.orchestration or {}).get("graph", [])
    if not isinstance(graph, list):
        raise WorkflowInvalid("R5", "orchestration.graph must be a list")
    for i, n in enumerate(graph):
        if not isinstance(n, dict):
            raise WorkflowInvalid("R6", f"graph entry {i} must be a mapping, got {type(n).__name__}")
        deps = n.get("depends_on")
        if deps is not None and (
            not isinstance(deps, list) or not all(isinstance(d, str) for d in deps)
        ):
            raise WorkflowInvalid("R8", f"node {n.get('id')!r}: depends_on must be a list of node ids")
    if not isinstance(doc.engine, str):
        raise WorkflowInvalid("R4", "orchestration.engine must be a string")


def _r1_awp_version(doc: "WorkflowDoc") -> None:
    if not doc.awp_version or not re.match(r"^\d+\.\d+\.\d+$", doc.awp_version):
        raise WorkflowInvalid("R1", f"awp version invalid: {doc.awp_version!r}")


def _r2_name(doc: "WorkflowDoc") -> None:
    if not doc.name or not _NAME_RE.match(doc.name):
        raise WorkflowInvalid("R2", f"workflow.name invalid: {doc.name!r}")


def _r3_description(doc: "WorkflowDoc") -> None:
    if not doc.description or not isinstance(doc.description, str):
        raise WorkflowInvalid("R3", "workflow.description must be a non-empty string")


_VALID_ENGINES = {"dag", "chat"}


def _r4_engine(doc: "WorkflowDoc") -> None:
    if doc.engine not in _VALID_ENGINES:
        raise WorkflowInvalid(
            "R4",
            f"top-level engine must be one of {sorted(_VALID_ENGINES)} "
            f"(composed delegation lives inside nodes, not at the top level); got {doc.engine!r}",
        )


def _r5_graph_nonempty(doc: "WorkflowDoc") -> None:
    if not doc.graph:
        raise WorkflowInvalid("R5", "orchestration.graph must contain at least one node")


def _r6_unique_ids(doc: "WorkflowDoc") -> None:
    ids: set[str] = set()
    for n in doc.graph:
        nid = n.get("id")
        if not isinstance(nid, str) or not _ID_RE.match(nid):
            raise WorkflowInvalid("R6", f"node id invalid: {nid!r}")
        if nid in ids:
            raise WorkflowInvalid("R6", f"duplicate node id: {nid!r}")
        ids.add(nid)


def _r7_node_types(doc: "WorkflowDoc") -> None:
    for n in doc.graph:
        ntype = n.get("type", "agent")
        if ntype not in NODE_TYPES:
            raise WorkflowInvalid(
                "R7", f"node {n.get('id')!r}: unknown type {ntype!r} (known: {sorted(NODE_TYPES)})"
            )


def _r8_depends_on_refs(doc: "WorkflowDoc") -> None:
    ids = {n["id"] for n in doc.graph}
    for n in doc.graph:
        for dep in n.get("depends_on", []) or []:
            if dep not in ids:
                raise WorkflowInvalid(
                    "R8", f"node {n.get('id')!r}: depends_on references unknown id {dep!r}"
                )


def _r9_no_cycles(doc: "WorkflowDoc") -> None:
    edges = {n["id"]: list(n.get("depends_on", []) or []) for n in doc.graph}
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {nid: WHITE for nid in edges}

    # Iterative DFS (A-10): a long valid chain must not hit the interpreter recursion limit.
    for start in edges:
        if color[start] != WHITE:
            continue
        path = [start]
        iters = [iter(edges[start])]
        color[start] = GRAY
        while path:
            try:
                nb = next(iters[-1])
            except StopIteration:
                color[path.pop()] = BLACK
                iters.pop()
                continue
            if color[nb] == GRAY:
                raise WorkflowInvalid("R9", f"cycle detected: {' -> '.join(path + [nb])}")
            if color[nb] == WHITE:
                color[nb] = GRAY
                path.append(nb)
                iters.append(iter(edges[nb]))


def _selectors_of(node: dict) -> list[str]:
    """Every selector string a node's executor will resolve against upstream state."""
    out: list[str] = []
    t = node.get("type", "agent")
    for key in ("text_from", "prompt_from", "chat_id_from", "items_from", "instruction_from"):
        if isinstance(node.get(key), str) and node[key]:
            out.append(node[key])
    if t == "merge" and isinstance(node.get("inputs"), list):
        out += [x for x in node["inputs"] if isinstance(x, str)]
    if t == "code" and isinstance(node.get("inputs"), dict):
        out += [x for x in node["inputs"].values() if isinstance(x, str)]
    if t == "route":
        if node.get("mode") == "classify" and isinstance(node.get("input"), str):
            out.append(node["input"])
        for c in node.get("cases") or []:
            when = c.get("when") if isinstance(c, dict) else None
            if isinstance(when, dict) and isinstance(when.get("selector"), str):
                out.append(when["selector"])
    return out


def _r9b_selectors_follow_dependencies(doc: "WorkflowDoc") -> None:
    """A-01: a selector may only read a node the reader (transitively) depends on. Otherwise
    the level order can run the reader first and it silently reads None."""
    ids = {n["id"] for n in doc.graph}
    deps = {n["id"]: list(n.get("depends_on") or []) for n in doc.graph}
    closure: dict[str, set[str]] = {}

    def reach(nid: str) -> set[str]:
        if nid in closure:
            return closure[nid]
        seen: set[str] = set()
        stack = list(deps[nid])
        while stack:
            d = stack.pop()
            if d in seen:
                continue
            seen.add(d)
            stack.extend(deps.get(d, []))
        closure[nid] = seen
        return seen

    peer_ids = {n["id"] for n in doc.graph if n.get("type") == "peer_agent"}
    for n in doc.graph:
        # P-03: text written by ANOTHER installation never picks a recipient or the number of
        # paid engine calls. It may be shown, searched and forwarded as data.
        for key in ("chat_id_from", "items_from"):
            sel = n.get(key)
            if isinstance(sel, str) and sel.split(".", 1)[0] in peer_ids:
                raise WorkflowInvalid(
                    "R9", f"node {n['id']!r}: {key} {sel!r} reads an untrusted peer_agent reply; "
                          f"a foreign reply may not decide {key.replace('_from', '')}",
                )
        for sel in _selectors_of(n):
            root = sel.split(".", 1)[0]
            if root in ids and root not in reach(n["id"]):
                raise WorkflowInvalid(
                    "R9", f"node {n['id']!r}: selector {sel!r} reads node {root!r}, "
                          f"which is not in its depends_on chain",
                )


def _route_labels(r: dict) -> set[str]:
    if r.get("mode") == "classify":
        return {c for c in (r.get("classes") or []) if isinstance(c, str)}
    return {c.get("id") for c in (r.get("cases") or []) if isinstance(c, dict) and c.get("id")}


def _r9c_branch_labels(doc: "WorkflowDoc") -> None:
    """A-02: `branch:` must name a case of a route the node DIRECTLY depends on; a typo or a
    tag on a non-direct dependent otherwise skips (or runs) the wrong nodes without a word.

    With several direct route dependencies the label must be a case of EVERY one of them: the
    runner skips a tagged node as soon as any of its routes picks another case, so a label one
    route does not know skips the node on every run."""
    by_id = {n["id"]: n for n in doc.graph}
    for n in doc.graph:
        if "branch" not in n:
            continue
        label = n["branch"]
        routes = [by_id[d] for d in (n.get("depends_on") or []) if by_id[d].get("type") == "route"]
        if not routes:
            raise WorkflowInvalid(
                "R9", f"node {n['id']!r}: 'branch: {label}' needs a route node among its direct depends_on"
            )
        for r in routes:
            labels = _route_labels(r)
            if label not in labels:
                more = " (a node tagged with 'branch:' must match a case of every route it directly depends on)" \
                    if len(routes) > 1 else ""
                raise WorkflowInvalid(
                    "R9", f"node {n['id']!r}: branch {label!r} is not a case of route {r['id']!r} "
                          f"(cases: {sorted(labels)}){more}"
                )


def _r9d_no_join_of_exclusive_branches(doc: "WorkflowDoc") -> None:
    """A node other than `merge` runs only when ALL its dependencies ran. When two of them lie on
    different cases of the same route (directly or through their ancestors), at most one ever
    runs, so the node is skipped on every run while the run still reports complete. Only a
    `merge` node joins branches (it runs when ANY dependency ran)."""
    from .runner import _topo_levels  # noqa: PLC0415 - R9 has ruled out cycles by now

    by_id = {n["id"]: n for n in doc.graph}
    # node -> {route id: the case it requires} - what must hold for the node to run at all.
    needs: dict[str, dict[str, str]] = {}
    for level in _topo_levels(doc.graph):
        for nid in level:
            n = by_id[nid]
            deps = list(n.get("depends_on") or [])
            if n.get("type") == "merge":
                # A merge runs on any live input: it requires only what ALL its inputs require.
                common: dict[str, str] | None = None
                for d in deps:
                    common = dict(needs[d]) if common is None else {
                        r: c for r, c in common.items() if needs[d].get(r) == c}
                needs[nid] = common or {}
                continue
            req: dict[str, str] = {}
            origin: dict[str, str] = {}
            own = []
            if "branch" in n:
                own = [(d, n["branch"]) for d in deps if by_id[d].get("type") == "route"]
            sources = [(d, needs[d].items()) for d in deps] + [(nid, own)]
            for src, items in sources:
                for route, case in items:
                    if route in req and req[route] != case:
                        raise WorkflowInvalid(
                            "R9", f"node {nid!r} can never run: it depends on case {req[route]!r} "
                                  f"(via {origin[route]!r}) and case {case!r} (via {src!r}) of route "
                                  f"{route!r}, which are mutually exclusive; use a merge node to join "
                                  f"branches of route {route!r}",
                        )
                    req[route] = case
                    origin.setdefault(route, src)
            needs[nid] = req


def _r10_per_type_validation(doc: "WorkflowDoc") -> None:
    for n in doc.graph:
        ntype = n.get("type", "agent")
        spec = NODE_TYPES[ntype]
        validator = spec.get("validate")
        try:
            validate_common_fields(n)
        except Exception as e:  # noqa: BLE001
            raise WorkflowInvalid("R10", f"node {n.get('id')!r}: {e}") from e
        if validator is not None:
            try:
                validator(n)
            except WorkflowInvalid:
                raise
            except Exception as e:  # noqa: BLE001 — surface ANY misshape as R10
                raise WorkflowInvalid(
                    "R10", f"node {n.get('id')!r}: per-type validation failed: {e}"
                ) from e


_CHAT_TURN_NODE_TYPES = {"answer", "ask_human"}


def _r13_selectors_read_promised_fields(doc: "WorkflowDoc") -> None:
    """A selector into an agent step that declares ``returns`` names one of those fields: anything else is None."""
    promised = {n["id"]: set(n["returns"]) for n in doc.graph if n.get("type", "agent") == "agent" and n.get("returns")}
    for n in doc.graph:
        for sel in _selectors_of(n):
            root, _, rest = sel.partition(".")
            if root in promised and rest and rest.split(".", 1)[0] not in promised[root]:
                raise WorkflowInvalid("R13", f"node {n['id']!r}: {sel!r} is not among the fields {root!r} returns "
                                             f"({sorted(promised[root])})")


def _r12_resources(doc: "WorkflowDoc") -> None:
    problem = check_graph(doc.graph)
    if problem:
        raise WorkflowInvalid("R12", problem)


def _r11_chat_engine_needs_turn_node(doc: "WorkflowDoc") -> None:
    if doc.engine != "chat":
        return
    if not any(n.get("type") in _CHAT_TURN_NODE_TYPES for n in doc.graph):
        raise WorkflowInvalid(
            "R11",
            "engine 'chat' requires at least one 'answer' or 'ask_human' node — "
            "otherwise the workflow can never actually turn-pause and behaves "
            "exactly like a plain 'dag' workflow, which is a likely authoring mistake",
        )


RULES = (
    _r0_shape,
    _r1_awp_version,
    _r2_name,
    _r3_description,
    _r4_engine,
    _r5_graph_nonempty,
    _r6_unique_ids,
    _r7_node_types,
    _r8_depends_on_refs,
    _r9_no_cycles,
    _r10_per_type_validation,
    _r9b_selectors_follow_dependencies,
    _r9c_branch_labels,
    _r9d_no_join_of_exclusive_branches,
    _r11_chat_engine_needs_turn_node,
    _r12_resources,
    _r13_selectors_read_promised_fields,
)


def validate(doc: "WorkflowDoc") -> None:
    """Run R1..R13 in order; first failure raises WorkflowInvalid. Anything else a rule
    raises on a malformed document is reported as WorkflowInvalid too (A-10)."""
    for rule in RULES:
        try:
            rule(doc)
        except WorkflowInvalid:
            raise
        except Exception as e:  # noqa: BLE001
            raise WorkflowInvalid("R10", f"malformed workflow ({type(e).__name__}: {e})") from e
