# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.graph
'''
Graph and other fundamental classes for Onya

The Onya graph model:
- A graph is a collection of nodes
- Each node has:
  - An identifier (IRI)
  - A set of types (IRIs)
  - A set of assertions (edges and properties)
- Edges connect nodes to nodes via IRI labels
- Properties connect nodes to string values via IRI labels
- Both edges and properties are collectively called "assertions"
- Each assertion is anonymous by default, distinguished by (origin, label, target/value);
  it MAY carry an explicit identifier (`id`), making it addressable like a node
- Assertions can themselves be origins for further assertions (natural recursiveness)
'''

import re
import warnings
import weakref
from collections.abc import MutableMapping, Iterator
from abc import ABC

from amara.iri import I

from onya import ONYA_BASEIRI
from onya.locations import Location, Locations
from onya.terms import ONYA_ASSERTION, ONYA_DOCUMENT
from onya.util import join_namespace, namespace_for_curie


class AssertionIdConflict(ValueError):
    '''
    Raised when an assertion identifier is not unique within the graph — either it is
    already bound to a different assertion, or it collides with a node id. Assertion
    ids share the same identifier space as node ids (see SPEC: Assertion Identifiers).
    '''


class GraphMergeError(ValueError):
    '''
    Raised when a graph merge violates an identity rule (see SPEC: Identity and graph
    merge). Two assertions bearing the same explicit `id` must agree on their skeleton;
    a mismatch — a differing (label, value/target), or a differing non-absent `interp` —
    is a merge error, consistent with the skeleton-mismatch rule for identified
    assertions.
    '''


class UnknownPrefixError(ValueError):
    '''
    Raised when a CURIE label argument (e.g. `'ex:name'`) names a prefix the graph never
    declared. Deliberately an error rather than a silent fallback to local-name matching,
    which would conflate same-named labels from different vocabularies.
    '''


class CardinalityError(ValueError):
    '''
    Raised by `one()` / `one_target()` when a label has more than one value or target where the
    caller expected at most one. Carries what was found, so the message (and the handler) can say
    exactly which claims disagree: `origin` (the node or assertion), `label` (resolved) and `found`
    (the values, or the target ids, sorted).
    '''
    def __init__(self, origin, label, found: list):
        self.origin, self.label, self.found = origin, label, found
        who = getattr(origin, 'id', None) or origin
        super().__init__(f'{who}: expected at most one {label}, found {len(found)}: {found}')


# Schemes treated as absolute IRIs (never CURIE prefixes) even without a `//` authority.
_ABSOLUTE_SCHEMES = frozenset({'urn', 'tag', 'mailto', 'did', 'data', 'file'})
_CURIE_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_.\-]*):(.*)$')


def resolve_label(label: I | str, prefixes: dict[str, str] | None) -> I | str:
    '''
    Resolve a label argument against a prefix map (SPEC: CURIEs), the way the Literate format
    reads labels:

    - an `I` instance is already a full IRI and passes through untouched (the fast path, and
      what every pre-existing caller passes);
    - `<...>` is an explicit IRI (its inner text is itself resolved, so `<ex:name>` works);
    - `prefix:local` with a declared prefix expands; `@name` is the Onya built-in vocabulary;
    - a string with a `//` authority, or an absolute scheme like `urn:`, is a full IRI;
    - a bare name (no colon) resolves against the `schema` prefix (the document's `@schema`)
      when one is declared, else is returned unchanged;
    - any other `prefix:local` raises `UnknownPrefixError` — never a local-name fallback.
    '''
    if isinstance(label, I):
        return label
    if label.startswith('<') and label.endswith('>'):
        return I(resolve_label(label[1:-1], prefixes))
    if label.startswith('@'):
        return ONYA_BASEIRI(label[1:])
    m = _CURIE_RE.match(label)
    if m is None:
        if prefixes and 'schema' in prefixes and label:
            return I(join_namespace(prefixes['schema'], label))
        return label
    prefix, local = m.groups()
    if prefixes and prefix in prefixes:
        return I(join_namespace(prefixes[prefix], local))
    if local.startswith('//') or prefix.lower() in _ABSOLUTE_SCHEMES:
        return label
    raise UnknownPrefixError(
        f'Unknown prefix {prefix!r} in label {label!r}; declared prefixes: {sorted(prefixes or {})}'
    )


def fold_prefixes(existing: dict[str, str] | None, incoming: dict[str, str] | None) -> tuple[dict, list]:
    '''
    The prefix-merge rule (pure; see `graph.add_prefixes`): returns `(additions, clashes)`.
    `additions` are incoming prefixes `existing` lacks; a prefix bound in both to different
    namespaces (after trailing-`/` normalization) is a clash, reported as `(prefix, kept,
    ignored)` — the existing binding wins. Two prefixes for one namespace is not a clash.
    '''
    existing = existing or {}
    additions: dict = {}
    clashes: list = []
    for k, v in (incoming or {}).items():
        mine = existing.get(k, additions.get(k))
        if mine is None:
            additions[k] = v
        elif namespace_for_curie(mine) != namespace_for_curie(v):
            clashes.append((k, mine, v))
    return additions, clashes


def warn_prefix_clashes(clashes: list, *, stacklevel: int = 2) -> None:
    '''Emit the standard `UserWarning` for each `fold_prefixes` clash.'''
    for k, kept, ignored in clashes:
        warnings.warn(f'Prefix {k!r} clash on merge: keeping {kept!r}, ignoring {ignored!r}',
                      stacklevel=stacklevel + 1)


def _target_key(target) -> str:
    '''Sort key for edge targets: the node's (or identified assertion's) id.'''
    return str(getattr(target, 'id', '') or '')


class assertions_mixin:
    '''
    Mixin for objects that can have assertions (edges and properties)

    Label arguments to the accessors (`getprop`, `getedge`, `any_prop_value`, ...) accept a
    full IRI, or a CURIE / bare name resolved against the owning graph's `prefixes` (see
    `resolve_label`). An object not (yet) attached to a graph resolves with no prefixes.
    '''
    def _root_node(self) -> node | None:
        obj = self
        while isinstance(obj, assertion):
            obj = obj.origin
        return obj if isinstance(obj, node) else None

    def _owning_graph(self) -> graph | None:
        root = self._root_node()
        return root._graph if root is not None else None

    def _touch_owner(self) -> None:
        '''Invalidate the owning graph's derived indexes (no-op for a detached object).'''
        g = self._owning_graph()
        if g is not None:
            g.touch()

    def _resolve(self, label: I | str) -> I | str:
        if isinstance(label, I):
            return label
        # The root node holds its graph's prefix map itself, so labels still resolve once nothing holds the graph
        root = self._root_node()
        return resolve_label(label, root._prefixes if root is not None else None)

    def add_property(self, label: I | str, value: str, interp: I | str | None = None):
        p = property_(self, label, value)
        if interp is not None:
            p.interp = interp
        self.properties.add(p)
        return p

    def add_edge(self, label: I | str, target: node):
        e = edge(self, label, target)
        self.edges.add(e)
        self._touch_owner()
        return e

    def remove_property(self, prop: property_):
        self.properties.remove(prop)
        self._touch_owner()  # takes any edges nested under the property with it

    def remove_edge(self, edge_: edge):
        self.edges.remove(edge_)
        self._touch_owner()

    def getprop(self, label: I | str):
        '''Get properties with a given label'''
        label = self._resolve(label)
        for prop in self.properties:
            if prop.label == label:
                yield prop

    def getedge(self, label: I | str):
        '''Get edges with a given label'''
        label = self._resolve(label)
        for edge_ in self.edges:
            if edge_.label == label:
                yield edge_

    def any_prop_value(self, label: I | str, default=None) -> str | None:
        '''
        The value of *a* property with the given label, or `default` if none exists.
        `properties` is a set — with more than one match this is an arbitrary pick, not
        necessarily order-stable across runs; well-defined only when there is at most one
        (the intended use: single-cardinality access to a label the model itself makes no
        promise about — see `overlay()`'s `single_cardinality` if that needs enforcing across
        merged sources). To keep the assertion object itself (e.g. to chain into its own
        nested properties, or read `.interp`/`.id`), use `next(self.getprop(label), None)`
        instead — this method only ever returns the raw string.
        '''
        label = self._resolve(label)
        return next((p.value for p in self.properties if p.label == label), default)

    def any_edge_target(self, label: I | str, default=None):
        '''
        The target of *an* edge with the given label, or `default` if none exists. Same
        arbitrary-pick caveat as `any_prop_value` when there is more than one match, and the
        same `next(self.getedge(label), None)` alternative when the edge object itself
        (rather than its target) is what's needed.
        '''
        label = self._resolve(label)
        return next((e.target for e in self.edges if e.label == label), default)

    def values(self, label: I | str) -> list[str]:
        '''
        All property values for `label`, as a list of strings. Assertions are a set, so the order
        carries no meaning: values are sorted only so results are deterministic. (An explicit
        ordering is a separate, opt-in layer: see `ordered_values`.) `label` takes the same forms as
        `getprop`.
        '''
        return sorted(p.value for p in self.getprop(label))

    def targets(self, label: I | str) -> list:
        '''All edge targets for `label` (nodes), sorted by id for determinism; see `values`.'''
        return sorted((e.target for e in self.getedge(label)), key=_target_key)

    def ordered_values(self, label: I | str) -> list[str]:
        '''
        The property values for `label` in the order their nested `@ordering` stamps give (the
        ordering layer, `onya.ordering`). Strict: `OrderingError` if any occurrence has no stamp or a
        non-integer one, `OrderingConflict` if stamps disagree. A label with no values gives `[]`.
        '''
        from onya.ordering import ordered
        return [p.value for p in ordered(self, self._resolve(label), self.getprop(label))]

    def ordered_targets(self, label: I | str) -> list:
        '''The edge targets (nodes) for `label` in `@ordering` order; strict, as `ordered_values`.'''
        from onya.ordering import ordered
        return [e.target for e in ordered(self, self._resolve(label), self.getedge(label))]

    def one(self, label: I | str, default=None) -> str | None:
        '''
        The single property value for `label`, `default` if there is none, or `CardinalityError`
        if there are several. The strict counterpart to `any_prop_value`, which silently picks
        one: use this where the data is meant to be single-valued and a second value is a finding.
        Two *identical* values are one claim (they merge), so only distinct values conflict.
        '''
        found = sorted({p.value for p in self.getprop(label)})
        if len(found) > 1:
            raise CardinalityError(self, self._resolve(label), found)
        return found[0] if found else default

    def one_target(self, label: I | str, default=None):
        '''The single edge target (node) for `label`, `default` if none, `CardinalityError` if several.'''
        found = {id(e.target): e.target for e in self.getedge(label)}.values()
        if len(found) > 1:
            raise CardinalityError(self, self._resolve(label), sorted(str(_target_key(t)) for t in found))
        return next(iter(found), default)


def graph_of(obj) -> graph | None:
    '''The graph holding a node or assertion (found through its owning node), or None if detached.'''
    while hasattr(obj, 'origin'):  # an assertion: climb to the node it hangs off
        obj = obj.origin
    return getattr(obj, '_graph', None)


def allowed(allow):
    '''
    Turn an `allow` argument into a predicate on node ids: None allows nothing, a string is an IRI
    prefix, a callable is used as is, and any other iterable is a collection of prefixes.
    '''
    if allow is None:
        return lambda nid: False
    if callable(allow):
        return allow
    prefixes = (allow,) if isinstance(allow, str) else tuple(map(str, allow))
    return lambda nid: str(nid).startswith(prefixes)


class node(assertions_mixin):
    '''
    A node in the Onya graph.
    
    A node has an identifier (IRI), optional types (IRIs), and assertions
    (edges and properties). Both edges and properties are sets, not sequences,
    because pervasive ordering is not a core requirement of the model.
    '''
    __slots__ = ['id', 'types', 'properties', 'edges', '_graph_ref', '_prefixes', '_stub']

    def __init__(self, id_: I | str, types: I | str | set[I | str] | None = None):
        self.id = id_
        # True only for a placeholder the parser minted because an edge named this id (see `declared`)
        self._stub = False
        # Weak back-reference to the graph holding this node, set when it is added to one. Used
        # only to find `prefixes` for CURIE-keyed accessors and to invalidate that graph's
        # reverse-edge index on mutation; the model itself never depends on it. Weak, so a node
        # never keeps a graph alive (and no node <-> graph reference cycle forms).
        self._graph_ref: weakref.ref | None = None
        # That graph's prefix map: the same dict object (graph.add_prefixes updates it in place), held strongly so
        # bare names and CURIEs still resolve after the graph is gone, e.g. `g.subgraph(...)[nid].one('name')` (#100).
        # The dict holds nothing back, so this keeps no graph alive either.
        self._prefixes: dict[str, str] | None = None
        if isinstance(types, str):
            types = I(types)
        if isinstance(types, I):
            types = {types}
        self.types: set[I | str] = set(types) if types else set()
        self.properties: set[property_] = set()
        self.edges: set[edge] = set()
    
    @property
    def declared(self) -> bool:
        '''
        False for a node that exists only because an edge named it (a forward reference nobody ever
        declared: the typo'd target, or a legitimately external IRI), True otherwise. A node stops
        being such a placeholder as soon as it gets a type or an assertion, or a block of its own
        in a later read; nodes you create with `graph.node()` are declared from the start.
        '''
        return not (self._stub and not self.types and not self.properties and not self.edges)

    @property
    def _graph(self) -> graph | None:
        return self._graph_ref() if self._graph_ref is not None else None

    @_graph.setter
    def _graph(self, g: graph | None) -> None:
        self._graph_ref = weakref.ref(g) if g is not None else None
        self._prefixes = g.prefixes if g is not None else None

    def traverse(self, label: I | str) -> Iterator[edge]:
        '''Find edges with a given label'''
        return self.getedge(label)

    def reverse(self, label: I | str | None, graph: graph) -> Iterator[edge]:
        '''
        Find edges targeting this node with a given label (requires graph access). A thin
        wrapper over `graph.inbound()`, so it uses the graph's reverse index rather than
        scanning every node, and includes edges nested inside assertions.
        '''
        return graph.inbound(self, label=label)


class assertion(assertions_mixin, ABC):
    '''
    Abstract base class for assertions (edges and properties)

    Each assertion is anonymous by default, distinguished by the combination of
    its origin and its label IRI (plus target/value). It MAY carry an explicit
    identifier (`id`, an IRI in the same space as node ids), making it addressable
    as the target of an edge. `id` is None unless one has been assigned.

    Every assertion carries the implicit type `onya:Assertion` (exposed, read-only, as
    `types` for uniformity with `node.types`). This lets a consumer that has resolved an
    edge target distinguish an identified assertion from an ordinary node by a type check.
    The implicit type is class-level and shared: it is not stored per instance and is not
    serialized.
    '''
    __slots__ = ['origin', 'label', 'id', 'interp', 'properties', 'edges']

    # Implicit, read-only type shared by all assertions (see class docstring). frozenset so
    # it cannot be mutated through an instance; not part of __slots__, so purely class-level.
    types = frozenset({ONYA_ASSERTION})

    def __init__(self, origin: node | assertion, label: I | str):
        self.origin = origin
        self.label = label
        self.id: I | str | None = None  # optional explicit identifier; see SPEC: Assertion Identifiers
        # Optional interpretation: a recorded contract about how this assertion's string value is
        # meant to be read (see SPEC: Data contract layers). Excluded from the merge skeleton, like
        # `id`; the model stores the IRI as data and never applies it. None means no contract.
        self.interp: I | str | None = None
        self.properties: set[property_] = set()
        self.edges: set[edge] = set()


class property_(assertion):
    '''
    A property assertion connects an origin to a string value via an IRI label.
    
    Properties in Onya are simple: they always have string values.
    No numbers, dates, or other types at the core layer - those can be
    handled by annotation systems built on top.
    '''
    __slots__ = ['value']

    def __init__(self, origin: node | assertion, label: I | str, value: str):
        super().__init__(origin, label)
        self.value: str = value

    def __repr__(self):
        return f'property_({self.label}={self.value!r})'

    @property
    def _skeleton(self):
        '''
        Identity core used for merge (see SPEC: Identity and graph merge). Excludes the
        `id`, the `interp`, and nested assertions: annotating an assertion never changes
        its identity. Origin is excluded because skeletons are only ever compared among
        assertions that already share an origin (siblings under one container).
        '''
        return ('property', self.label, self.value)


class edge(assertion):
    '''
    An edge assertion connects an origin node to a target node via an IRI label.
    '''
    __slots__ = ['target']

    def __init__(self, origin: node | assertion, label: I | str, target: node):
        super().__init__(origin, label)
        self.target: node = target
    
    def __repr__(self):
        target_id = self.target.id if self.target is not None else '?'
        return f'edge({self.label} -> {target_id})'

    @property
    def _skeleton(self):
        '''
        Identity core used for merge (see `property_._skeleton`). An edge's target is part
        of its skeleton. An identified assertion target is keyed by object identity (it is
        a distinct occurrence); an ordinary node target is keyed by its node id, so the
        same edge extracted from two sources — pointing at the same node — merges.
        '''
        tgt = self.target
        if isinstance(tgt, assertion):
            # An identified assertion target is addressed by its explicit `@id` — the very
            # point of the id is that two edges naming it, from any source, point at the
            # same occurrence. Keying by object identity here would make skeletons compare
            # unequal across graphs before `union()` rebinds targets (breaking Rule 2 dedup
            # of the referring edges, and raising spurious Rule 1 errors when the referring
            # edge is itself identified) — and would diverge from the relational write path,
            # which keys targets by ident. Object identity remains only as the fallback for
            # a purely in-memory anonymous-assertion target, which Literate cannot express.
            target_key = ('assertion', tgt.id if tgt.id is not None else id(tgt))
        else:
            target_key = ('node', tgt.id if tgt is not None else None)
        return ('edge', self.label, target_key)


def is_edge(a: assertion) -> bool:
    '''True for an edge, False for a property.'''
    return isinstance(a, edge)


def assertion_value(a: assertion):
    '''What `a` points at or says: an edge's target id (None while it has no target), or a property's value.'''
    if isinstance(a, edge):
        return a.target.id if a.target is not None else None
    return a.value


def _absorb(keeper: assertion, other: assertion) -> None:
    '''
    Fold `other` into `keeper` (already found to be the same assertion): the keeper adopts
    an interp it lacks (one-sided adoption), then `other`'s nested assertions are reparented
    onto the keeper. The caller re-merges the combined nested set.
    '''
    if keeper.interp is None and other.interp is not None:
        keeper.interp = other.interp
    for p in other.properties:
        p.origin = keeper
        keeper.properties.add(p)
    for e in other.edges:
        e.origin = keeper
        keeper.edges.add(e)


def _merge_identified(rows: list) -> list:
    '''
    Collapse identified assertions (Rule 1): rows sharing an explicit id are the same
    assertion, so their skeletons MUST match and their interps must be compatible
    (equal-or-one-absent) — a mismatch is a `GraphMergeError`. Nested assertions are
    unioned. Rows with distinct ids stay distinct. (Rule 3 — identified never merges with
    anonymous — falls out because anonymous rows are grouped separately.)
    '''
    keepers: dict = {}
    order: list = []
    for a in rows:
        keeper = keepers.get(a.id)
        if keeper is None:
            keepers[a.id] = a
            order.append(a.id)
            continue
        if keeper._skeleton != a._skeleton:
            raise GraphMergeError(
                f'Assertions sharing id {a.id!r} have mismatched skeletons: '
                f'{keeper._skeleton!r} vs {a._skeleton!r}'
            )
        ki, ai = keeper.interp, a.interp
        if ki is not None and ai is not None and ki != ai:
            raise GraphMergeError(
                f'Assertions sharing id {a.id!r} carry differing interpretations: '
                f'{ki!r} vs {ai!r}'
            )
        _absorb(keeper, a)
    return [keepers[i] for i in order]


def _merge_anonymous_skeleton_group(rows: list) -> list:
    '''
    Collapse anonymous assertions that share a skeleton (Rule 2), partitioned by interp:

    - Rows with the same non-absent interp merge into one (nested unioned).
    - Rows carrying *different* non-absent interps stay distinct — two parties attaching
      different contracts to the same words make genuinely different claims (not an error).
    - Interp-free (NULL) rows: if the group has no contract, they merge into a single NULL
      row; if it has exactly one contract, they merge into it (one-sided adoption). But if
      the group already holds two or more *differing* contracts, a NULL row merges into
      **neither** and is dropped — its skeleton is already represented and a contract-free
      claim, unable to pick a side, adds nothing. (Ratified ruling; see the interpretation
      design docs. A dropped NULL's own nested assertions go with it, since there is no
      non-arbitrary contract row to attach them to.)
    '''
    by_interp: dict = {}
    interp_order: list = []
    nulls: list = []
    for r in rows:
        if r.interp is None:
            nulls.append(r)
            continue
        keeper = by_interp.get(r.interp)
        if keeper is None:
            by_interp[r.interp] = r
            interp_order.append(r.interp)
        else:
            _absorb(keeper, r)
    survivors = [by_interp[i] for i in interp_order]

    if not survivors:  # no contract in the group: all NULLs are one claim
        keeper = nulls[0]
        for other in nulls[1:]:
            _absorb(keeper, other)
        return [keeper]
    if len(survivors) == 1:  # a single contract: NULLs adopt it (one-sided)
        keeper = survivors[0]
        for other in nulls:
            _absorb(keeper, other)
        return survivors
    # Two or more differing contracts already present: a NULL can pick no side, so it is
    # dropped as redundant (skeleton already represented).
    return survivors


def _children(container) -> Iterator[assertion]:
    '''A container's direct assertions, properties then edges, each set snapshotted as it is reached.'''
    yield from list(container.properties)
    yield from list(container.edges)


def walk_assertions(container, *, order: str = 'pre', with_parent: bool = False) -> Iterator:
    '''
    Every assertion nested under `container` (a node or an assertion), at any depth, depth first, properties before
    edges at each level. `order='pre'` yields each assertion before its own nested ones, `'post'` after them.
    `with_parent=True` yields `(parent, assertion)`, the parent being `container` for its own assertions.

    Iterative, so nesting depth is not bounded by the recursion limit. Each level is snapshotted as it is reached,
    so a caller may remove a yielded assertion as it goes; in pre-order, what was nested under it is still walked.
    '''
    if order not in ('pre', 'post'):
        raise ValueError(f"order must be 'pre' or 'post', not {order!r}")
    post = order == 'post'
    stack = [(container, _children(container))]
    while stack:
        parent, kids = stack[-1]
        a = next(kids, None)
        if a is None:
            stack.pop()
            if post and stack:  # all of `parent`'s nested assertions are done; it isn't `container`
                yield (stack[-1][0], parent) if with_parent else parent
            continue
        if not post:
            yield (parent, a) if with_parent else a
        stack.append((a, _children(a)))


def _merge_container(container) -> None:
    '''
    Collapse the direct child assertions of `container` (a node or an assertion) into one
    occurrence each per the SPEC identity rules, then do the same under each survivor (an explicit stack, not
    recursion, so nesting depth is not bounded by the interpreter's recursion limit).
    Order-independent and idempotent: re-running on an already-merged container is a no-op.
    '''
    # Not walk_assertions: it replaces each level's sets, then walks only the survivors
    stack = [container]
    while stack:
        _merge_children(stack.pop(), stack)


def _merge_children(container, stack: list) -> None:
    '''Merge `container`'s direct child assertions; push the survivors onto `stack`.'''
    for attr in ('properties', 'edges'):
        identified: list = []
        anon_by_skeleton: dict = {}
        for a in getattr(container, attr):
            if a.id is not None:
                identified.append(a)
            else:
                anon_by_skeleton.setdefault(a._skeleton, []).append(a)

        kept = _merge_identified(identified)
        for group in anon_by_skeleton.values():
            kept.extend(_merge_anonymous_skeleton_group(group))

        setattr(container, attr, set(kept))
        stack.extend(kept)


class graph(MutableMapping):
    '''
    A collection of nodes managed and queried together.

    This is the top-level container for an Onya graph.
    '''
    def __init__(self, nodes: list[node] = (), *, prefixes: dict[str, str] | None = None):
        self.nodes: dict[I | str, node] = {}
        # Reverse-edge index behind `inbound()`, rebuilt lazily whenever `_generation` (bumped by
        # every API mutation of this graph's nodes/edges) has moved on since it was built.
        self._generation = 0
        self._inbound_index: dict | None = None
        self._inbound_generation = -1
        # Explicit assertion identifiers (see SPEC: Assertion Identifiers), sharing the
        # node id space. Maps id -> assertion, so an identified assertion can be an edge target.
        self.assertion_ids: dict[I | str, assertion] = {}
        # CURIE prefix map (prefix -> namespace), e.g. populated from a parsed docheader's
        # `@iri` block plus `schema` for `@schema`. Helpful but NON-CANONICAL: it only drives
        # label resolution in accessors and queries; the graph's data holds full IRIs, and two
        # graphs differing only in prefixes are the same graph.
        self.prefixes: dict[str, str] = dict(prefixes or {})
        # Opt-in side table of where nodes and assertions were written (see `locate`); None until a
        # read is asked to track locations, so a graph that never is pays nothing for it.
        self._locations: Locations | None = None
        for n in nodes:
            self[n.id] = n

    def __getitem__(self, key: I | str) -> node:
        return self.nodes[key]

    def __delitem__(self, nid: I | str) -> None:
        del self.nodes[nid]
        self.touch()

    def __setitem__(self, nid: I | str, nobj: node) -> None:
        prior = nobj._graph
        if prior is not None and prior is not self and prior.nodes.get(nobj.id) is nobj:
            # Still held by another live graph: sharing one node object between graphs leaves
            # the other graph's reverse index un-invalidated by later mutations through it (and
            # its accessors resolving CURIEs against *this* graph's prefixes). Warn, then
            # re-point the back-reference here, invalidating the other graph's index one last time.
            warnings.warn(
                f'Node {nobj.id!r} is already in another live graph; it now belongs to this one. '
                "Sharing one node object between graphs isn't supported — the other graph's "
                'indexes will no longer track mutations made through it. Use graph.union() to '
                'combine graphs, or add a copy.',
                stacklevel=2,
            )
            prior.touch()
        self.nodes[nid] = nobj
        nobj._graph = self
        self.touch()

    def resolve(self, label: I | str) -> I | str:
        '''Resolve a label/type argument (full IRI, CURIE, or bare name) against `prefixes`.'''
        return resolve_label(label, self.prefixes)

    def add_prefixes(self, prefixes: dict[str, str] | None) -> None:
        '''
        Fold `prefixes` into this graph's prefix map. Two prefixes for the same namespace are
        fine (both kept). One prefix bound to two different namespaces warns, and the existing
        binding wins — prefixes are non-canonical, so this never affects the data.
        '''
        additions, clashes = fold_prefixes(self.prefixes, prefixes)
        self.prefixes.update(additions)
        warn_prefix_clashes(clashes, stacklevel=3)

    def touch(self) -> None:
        '''
        Invalidate this graph's derived indexes (the reverse-edge index behind `inbound`).
        The API mutators do this automatically, finding the graph through the node's back-
        reference; call it after editing `.edges` or an edge's `.target` directly. A node
        object belongs to one graph at a time: `union` hands nodes over explicitly, and adding
        a node still held by another live graph warns and moves its back-reference here.
        '''
        self._generation += 1

    def __iter__(self) -> Iterator[I | str]:
        return iter(self.nodes)

    def __len__(self) -> int:
        return len(self.nodes)

    def __repr__(self) -> str:
        return f'{type(self).__name__} with {len(self.nodes)} nodes'

    def node(self, nid: I | str, types: I | str | set[I | str] | None = None) -> node:
        '''
        Convenience for constructing, then adding a new node to the graph
        '''
        n = node(nid, types)
        self[nid] = n
        return n

    def locate(self, obj) -> Location | None:
        '''
        Where `obj` (a node or assertion) was written, as a `Location`, or None. Only reads made with
        `track_locations=True` record this, and only for what they created: a copy, or an object made
        by the API, has no location. A node declared by several blocks is located at the first.
        '''
        return self._locations.get(obj) if self._locations is not None else None

    def _track_locations(self, table: Locations) -> None:
        '''Fold a read's location table into this graph's.'''
        if self._locations is None:
            self._locations = Locations()
        self._locations.update(table)

    def dangling(self, allow=None) -> set:
        '''
        Ids of nodes that are referenced but were never declared: the targets of edges that nothing
        in any read so far (or any `graph.node()` call) ever gave a node of its own. These are the
        forward references that stayed forward, usually a typo, occasionally a legitimately
        external resource. Computed over the whole graph, so a node declared by a later read isn't
        reported, and an edge to an assertion `@id` never is.

        allow -- ids that are expected to be undeclared, as an IRI prefix, a list of prefixes or a
            predicate taking the id; matching ids are left out of the result
        '''
        ok = allowed(allow)
        return {nid for nid, n in self.nodes.items() if not n.declared and not ok(nid)}

    def register_assertion_id(self, id_: I | str, assertion_obj: assertion) -> assertion:
        '''
        Bind an explicit identifier to an assertion, enforcing uniqueness among
        assertion ids. Sets `assertion_obj.id` and records it so the assertion can be
        used as an edge target. Raises `AssertionIdConflict` if `id_` is already bound
        to a different assertion. (Collision against node ids shares the same id space
        and is validated separately once all nodes and ids are known.)
        '''
        existing = self.assertion_ids.get(id_)
        if existing is not None and existing is not assertion_obj:
            raise AssertionIdConflict(f'Assertion id {id_!r} is already assigned to another assertion')
        assertion_obj.id = id_
        self.assertion_ids[id_] = assertion_obj
        return assertion_obj

    def merge(self) -> graph:
        '''
        Normalize the graph by collapsing duplicate assertions into a single occurrence,
        per the SPEC identity rules (idempotent graph union). Anonymous assertions with
        equal skeletons merge, unioning their nested assertions recursively; assertions
        sharing an explicit `id` merge and must agree (else `GraphMergeError`); an
        identified assertion never merges with an anonymous one.

        This is an **explicit, on-demand** operation — never called automatically.
        Parsing several overlapping documents into one graph accumulates their assertions
        as distinct occurrences; they collapse only when a consumer calls `merge()`.
        '''
        for n in self.nodes.values():
            _merge_container(n)
        self.touch()
        return self

    def _iter_assertions(self) -> Iterator[assertion]:
        '''Yield every assertion in the graph, at any depth (properties then edges).'''
        for n in self.nodes.values():
            yield from walk_assertions(n)

    def _rebind_node_targets(self) -> None:
        '''
        Point every node-valued edge target at this graph's canonical node object for that
        id. After a `union`, edges brought in from the other graph still reference the other
        graph's node objects; rebinding keeps traversal and `reverse()` consistent. Edge
        targets that are identified assertions are handled in `_reindex_assertion_ids`.
        '''
        for a in self._iter_assertions():
            if is_edge(a):
                tgt = a.target
                if tgt is not None and not isinstance(tgt, assertion):
                    canon = self.nodes.get(tgt.id)
                    if canon is not None:
                        a.target = canon

    def _reindex_assertion_ids(self) -> None:
        '''
        Rebuild `assertion_ids` from the assertions that actually survive in the graph, then
        rebind any edge pointing at an identified assertion to the surviving occurrence. A
        `merge()` collapses same-id duplicates onto one keeper; this makes the id index and
        edge targets agree with that keeper.
        '''
        surviving: dict[I | str, assertion] = {}
        for a in self._iter_assertions():
            if a.id is not None:
                surviving[a.id] = a
        self.assertion_ids = surviving
        for a in self._iter_assertions():
            if is_edge(a) and isinstance(a.target, assertion) and a.target.id is not None:
                canon = surviving.get(a.target.id)
                if canon is not None:
                    a.target = canon

    def validate_id_space(self) -> None:
        '''
        Enforce the shared identifier space (SPEC: Assertion Identifiers): no explicit
        assertion `@id` may equal a node id. Raises `AssertionIdConflict` listing the
        offending ids. The parser checks this at parse time; the store write path calls it
        so a graph assembled programmatically (or by `union`) cannot persist a collision.
        '''
        collisions = set(self.assertion_ids) & set(self.nodes)
        if collisions:
            raise AssertionIdConflict(
                f'Assertion id(s) collide with node id(s): {sorted(map(str, collisions))}'
            )

    def union(self, other: graph) -> graph:
        '''
        Merge `other` into this graph, in place, and normalize per the SPEC identity rules —
        the model-level graph union that every store backend's ``put(merge=True)`` is defined
        against. Nodes present in both graphs combine (types unioned, assertions accumulated);
        nodes only in `other` are adopted. Explicit assertion ids carry over. Node-valued
        edge targets are then rebound to this graph's canonical node objects and the combined
        assertions are collapsed by `merge()`, so the result is observationally identical to
        parsing both sources into one graph and calling `merge()`.

        Raises `GraphMergeError` on a Rule 1 violation (same `@id`, mismatched skeleton or
        conflicting non-absent interp) and `AssertionIdConflict` on a node-id vs
        assertion-id collision.

        Consumes `other`: its node objects are adopted and its assertions are re-parented
        onto this graph, so `other` is left hollowed out and must not be used afterwards.
        Pass a throwaway (e.g. a freshly parsed copy) when the argument must survive; the
        store backends do exactly this so a caller's graph is never mutated.
        '''
        self.add_prefixes(other.prefixes)
        if other._locations is not None:  # adopted objects keep their identity, so their locations stay valid
            self._track_locations(other._locations)
        for nid, onode in other.nodes.items():
            keeper = self.nodes.get(nid)
            if keeper is None:
                onode._graph = None  # an explicit handoff: `other` is consumed (see docstring)
                self[nid] = onode
                continue
            keeper._stub = keeper._stub and onode._stub  # declared on either side is declared
            keeper.types |= set(onode.types)
            for p in list(onode.properties):
                p.origin = keeper
                keeper.properties.add(p)
            for e in list(onode.edges):
                e.origin = keeper
                keeper.edges.add(e)
        for aid, a in other.assertion_ids.items():
            self.assertion_ids.setdefault(aid, a)
        self._rebind_node_targets()
        self.validate_id_space()
        self.merge()
        self._reindex_assertion_ids()
        self.touch()
        other.touch()  # hollowed out; make sure a stale index there can't be served
        return self

    def copy(self) -> graph:
        '''
        A deep copy: new node and assertion objects with the same ids, types, values, interpretations,
        explicit assertion ids and prefixes. Mutating the copy never touches the original (nor the
        reverse), and, unlike `union`, copying consumes nothing. The cheap route to a dry run, or to
        a staged rewrite you may discard.
        '''
        return self._extract(set(self.nodes))

    def subgraph(self, roots, hops: int = 1) -> graph:
        '''
        A deep copy of just the neighborhood of the node ids in `roots`, out to `hops` edges
        (default 1; 0 is the roots alone). Same semantics as `GraphStore.subgraph`:

        - expansion follows each node's own (top-level) edges, outward only; edges nested under
          assertions are copied but not followed;
        - an edge leaving the neighborhood keeps its target as a bare, untyped node;
        - roots that aren't in this graph are ignored.

        An edge to an identified assertion is kept pointing at the copy of that assertion when the
        assertion is in the neighborhood, and at a bare node carrying its id otherwise; expansion
        never follows it.
        '''
        included = {r for r in roots if r in self.nodes}
        frontier = set(included)
        for _ in range(max(hops, 0)):
            reached = {e.target.id for nid in frontier for e in self.nodes[nid].edges
                       if isinstance(e.target, node) and e.target.id in self.nodes} - included
            included |= reached
            frontier = reached
        return self._extract(included)

    def _extract(self, included: set) -> graph:
        '''Copy the nodes in `included` (and everything nested under them) into a fresh graph.'''
        out = graph(prefixes=self.prefixes)
        for nid in self.nodes:  # keep the original's node order
            if nid in included:
                out.node(nid, types=set(self.nodes[nid].types))._stub = self.nodes[nid]._stub
        copies: dict[int, assertion] = {}  # id(original assertion) -> its copy
        late: list[tuple[edge, assertion]] = []  # edges aimed at an assertion: resolved once all exist

        for nid in included:
            # Pre-order, so the copy of each assertion's parent exists before it does
            for parent, a in walk_assertions(self.nodes[nid], with_parent=True):
                dst = copies.get(id(parent), out.nodes[nid])
                if not is_edge(a):
                    new = dst.add_property(a.label, a.value, interp=a.interp)
                elif isinstance(a.target, node):
                    target = out.nodes.get(a.target.id)
                    if target is None:  # outside the neighborhood: bare, and so undeclared in this copy
                        target = out.node(a.target.id)
                        target._stub = True
                    new = dst.add_edge(a.label, target)
                else:
                    new = dst.add_edge(a.label, None)  # placeholder, bound below
                    late.append((a, new))
                copies[id(a)] = new
                if a.id is not None:
                    out.register_assertion_id(a.id, new)
                new.interp = a.interp
        for old, new in late:
            hit = copies.get(id(old.target))
            if hit is None:  # outside the neighborhood: a bare node (shared by every edge that needs it)
                hit = out.nodes.get(old.target.id)
                if hit is None:
                    hit = out.node(old.target.id)
                    hit._stub = True  # named by an edge here, declared nowhere in this graph
            new.target = hit
        out.touch()
        return out

    def typematch(self, types: I | str | set[I | str]) -> Iterator[node]:
        '''Find nodes with matching types (each a full IRI, CURIE, or bare name)'''
        if isinstance(types, (str, I)):
            types = {types}
        types_set = {self.resolve(t) for t in types}
        for n in self.nodes.values():
            if n.types & types_set:
                yield n

    def _inbound(self) -> dict:
        '''The reverse-edge index (target id -> edges), rebuilt lazily after any mutation.'''
        if self._inbound_index is None or self._inbound_generation != self._generation:
            index: dict = {}
            for a in self._iter_assertions():
                if is_edge(a) and a.target is not None:
                    index.setdefault(a.target.id, []).append(a)
            self._inbound_index = index
            self._inbound_generation = self._generation
        return self._inbound_index

    def inbound(self, node_or_id: node | assertion | I | str,
                label: I | str | None = None) -> Iterator[edge]:
        '''
        Yield edge assertions whose target is the given node (or identified assertion),
        including edges nested inside other assertions, optionally restricted to `label`
        (full IRI, CURIE, or bare name). Backed by a reverse index built on first use and
        invalidated by any API mutation, so repeated calls cost a dict lookup, not a scan.
        '''
        tid = node_or_id if isinstance(node_or_id, str) else node_or_id.id
        label = None if label is None else self.resolve(label)
        for e in list(self._inbound().get(tid, ())):
            if label is None or e.label == label:
                yield e

    def search(self, query: str, **kwargs) -> list:
        '''Ranked lookup of nodes by property value; see `onya.query.search` for the parameters.'''
        from onya.query import search  # lazy: onya.query builds on this module
        return search(self, query, **kwargs)

    def select(self, origin: I | str | node | assertion | None = None,
               label: I | str | None = None, *,
               value: str | None = None,
               target: I | str | node | assertion | None = None,
               id: I | str | None = None,
               deep: bool = False) -> Iterator[assertion]:
        '''
        The uniform single-pattern selector: yield the actual assertion objects whose
        components match every supplied constraint, with `None` as a wildcard on each — the
        naive-query floor (cf. 4RDF's `complete()`), returning live objects rather than a
        lossy projection so a caller can read `id`/`interp`/nested assertions off a result,
        or `remove_property`/`remove_edge` it in place.

        Component constraints (all wildcard by default):

        - `origin`: the containing node (or assertion, for nested results). A bare id (`str`
          or `I`) matches by id; a `node`/`assertion` object matches by identity.
        - `label`: the property/edge label IRI.
        - `value`: a property's string value. Supplying it restricts results to **properties**.
        - `target`: an edge's target. A bare id matches the target node id (or an identified
          assertion's `@id`); an object matches by identity. Supplying it restricts results
          to **edges**. `value` and `target` are the two faces of the object slot — Onya's
          structural split of RDF's single object position — so passing both is a `ValueError`.
        - `id`: an assertion's explicit `@id` (SPEC: Assertion Identifiers). This is the
          "select by property/edge id" mode; for a single known id, `assertion_ids[id]` is
          the direct lookup.
        - `deep`: when False (default) only a node's first-level assertions are searched;
          when True the search descends into nested/reified assertions as well.

        Results are drawn from a materialized snapshot per container, so removing a yielded
        assertion from its origin mid-iteration is safe.
        '''
        if value is not None and target is not None:
            raise ValueError('select() takes at most one of value= (properties) or target= (edges)')
        if label is not None:
            label = self.resolve(label)

        want_props = target is None  # a target= constraint can only be satisfied by an edge
        want_edges = value is None   # a value= constraint can only be satisfied by a property

        def origin_ok(a_origin) -> bool:
            if origin is None:
                return True
            if isinstance(origin, str):  # I is a str subclass -> compare by id
                return getattr(a_origin, 'id', None) == origin
            return a_origin is origin  # a node/assertion object -> identity

        def target_ok(tgt) -> bool:
            if isinstance(target, str):
                return getattr(tgt, 'id', None) == target
            return tgt is target

        def keep(a) -> bool:
            if is_edge(a):
                if not want_edges:
                    return False
                if target is not None and not target_ok(a.target):
                    return False
            else:  # property_
                if not want_props:
                    return False
                if value is not None and a.value != value:
                    return False
            if not origin_ok(a.origin):
                return False
            if label is not None and a.label != label:
                return False
            if id is not None and a.id != id:  # `id` names the @id component
                return False
            return True

        walk = walk_assertions if deep else _children  # both iterate snapshots: a caller may remove a yielded assertion

        # Pick the walk roots. The common case — `origin` is an existing node id — is O(1)
        # and preserves match()'s historical performance; anything else walks every node and
        # lets `origin_ok` filter.
        if isinstance(origin, str):
            node_root = self.nodes.get(origin)
            if node_root is not None:
                roots: list = [node_root]
            elif origin in self.assertion_ids:  # an identified-assertion origin, nested somewhere
                roots = list(self.nodes.values())
            else:  # a bare id matching no node and no assertion -> nothing to select
                roots = []
        elif origin is not None and self.nodes.get(getattr(origin, 'id', None)) is origin:
            roots = [origin]  # a node object passed directly
        else:
            roots = list(self.nodes.values())  # origin is None, or an assertion object

        for n in roots:
            for a in walk(n):
                if keep(a):
                    yield a

    def match(self, origin: I | str | None = None,
              label: I | str | None = None,
              ) -> Iterator[tuple[I | str, I | str, str | I, dict]]:
        '''
        The tuple-projection view over `select()`: yield `(origin, relation, target,
        annotations)` for each first-level assertion matching the (wildcard-able) `origin`
        and `label`. Kept for callers that want the flat shape; `select()` is the richer
        primitive (object results, value/target/id constraints, `deep`).

        - origin: the containing node's id
        - relation: the property/edge label (IRI)
        - target: for properties, the string value; for edges, the target ID
        - annotations: dict mapping the assertion's own property labels to values (last wins)

        An edge target ID may name either a node or an *identified assertion* (an edge whose
        RHS was another assertion's `@id`; see SPEC: Assertion Identifiers). To tell them
        apart, resolve the target: `self.assertion_ids.get(target)` yields the assertion (or
        None), and every assertion carries the implicit `onya:Assertion` type — so
        `ONYA_ASSERTION in obj.types` (or `isinstance(obj, assertion)`) is the type check that
        interprets the result.
        '''
        for a in self.select(origin=origin, label=label):
            annotations = {p.label: p.value for p in a.properties}  # last value wins for duplicates
            yield (a.origin.id, a.label, assertion_value(a), annotations)


def drop_document_nodes(g: graph, *, force: bool = False) -> list:
    '''
    Remove the `onya:Document` nodes a read mints for each `@document`: the ones that are *only* that, with no
    other type, no properties or edges of their own, and no edge pointing at them (removing one would leave that
    edge's target undeclared). Edits `g` in place (`g.copy()` first for a dry run) and returns the ids it removed,
    in graph order. (An `@source` assertion from `document_source_assertions=True` holds the document's IRI as a
    value, not an edge, so it does not keep the node.)

    A document node that carries real assertions (anything written on the docheader besides the directives), or that
    is pointed at, stays, and is missing from the returned list, so what was asked for and what happened can be
    compared. `force=True` removes every `onya:Document` node regardless; a node that edges point at is then left
    as an undeclared stub, as for any undescribed target, so those edges stay valid and `g.dangling()` reports it.

    Works on any graph, not just one from `read`: a graph read back from a store has its document nodes too. The
    content digest leaves `onya:Document` nodes out already, so removing them never changes it.
    '''
    docs = [(nid, n) for nid, n in g.nodes.items() if ONYA_DOCUMENT in n.types]
    # Decide first, then delete: every deletion invalidates the reverse index `inbound` reads, so deciding as we go
    # would rebuild it once per document node (a `read_many` over a large directory has one per file).
    gone = [nid for nid, n in docs
            if force or (set(n.types) == {ONYA_DOCUMENT} and not n.properties and not n.edges
                         and next(g.inbound(nid), None) is None)]
    pointed = {nid for nid in gone if next(g.inbound(nid), None) is not None}
    for nid in gone:
        if nid not in pointed:
            del g[nid]
            continue
        n = g.nodes[nid]  # edges still aim at this node: keep it, as the undeclared stub an undescribed target is
        n.types.clear()
        for a in (*n.properties, *n.edges):
            n.remove_property(a) if hasattr(a, 'value') else n.remove_edge(a)
        n._stub = True
    return gone
