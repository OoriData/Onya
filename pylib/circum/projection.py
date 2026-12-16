# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.projection
'''
The projection: tables and columns derived from a graph's shapes.
'''

import graphlib
import re
from dataclasses import dataclass

from onya.graph import graph
from onya.shape import Shapes, load_shapes
from onya.terms import ONYA_COLUMN, ONYA_INTERP, ONYA_TABLE
from onya.util import local_name as _local

UPDATED = 'updated'  # every projected table keeps one: when the row was last inserted or changed
# Interpretation IRI -> column type. Anything else (and no interpretation at all) is `text`: never a guess.
TYPES = {
    str(ONYA_INTERP('integer')): 'integer',
    str(ONYA_INTERP('number')): 'numeric',
    str(ONYA_INTERP('datetime')): 'timestamptz',
    str(ONYA_INTERP('boolean')): 'boolean',
}


class CircumError(ValueError):
    '''
    The projection can't be built or written. `problems` lists everything wrong, each naming its node
    (and line, when the graph tracked locations), so one run reports them all. Raised before anything
    is written.
    '''
    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        shown = '; '.join(self.problems[:3])
        more = f' (and {len(self.problems) - 3} more)' if len(self.problems) > 3 else ''
        super().__init__(shown + more)


@dataclass
class Column:
    '''
    name -- the column name
    type -- `text`, `integer`, `numeric`, `timestamptz` or `boolean`
    kind -- `id` (the node's IRI), `value` (a property), `edge` (a link's target id), `ordinal` (an `@ordering` stamp),
        `qualifier` (a nested value that tells a child table's rows apart: part of its key) or `attribute` (a
        nested value that rides along with the row)
    label -- the assertion label IRI the column is read from (None for `id`)
    ref -- for an edge: the table whose `id` it references, if there is exactly one
    interp -- the interpretation IRI the value is read with, when the column's type came from one
    one_of -- the allowed values (a CHECK), for a single text value
    '''
    name: str
    type: str = 'text'
    nullable: bool = True
    kind: str = 'value'
    label: str | None = None
    ref: str | None = None
    interp: str | None = None
    one_of: tuple = ()
    array: bool = False
    ordered: bool = False  # an array column holds its values in `@ordering` order


@dataclass
class Table:
    '''
    A root table has one row per node of class `cls` (and of `also`, its subclasses), and one column per
    single-valued property. A child table (`parent` set) has one row per value or edge of one label of
    those nodes: its columns are the owner's `id`, then a value or edge column, then its `qualifier` and
    `attribute` columns, or an `ordinal` if the label is ordered. `required` means every owner must have at least
    one row.
    '''
    name: str
    cls: str
    columns: list
    label: str | None = None  # child table: the label whose values or edges are its rows
    parent: str | None = None
    ordered: bool = False
    required: bool = False
    also: frozenset = frozenset()

    @property
    def classes(self) -> frozenset:
        return frozenset({self.cls}) | self.also

    @property
    def key(self) -> tuple:
        '''
        Names of the primary key columns: `id`; or owner plus ordinal (ordered), owner plus qualifiers (when it
        has any: the same value can recur under another qualifier), or owner plus value.
        '''
        if self.parent is None:
            return (self.columns[0].name,)
        if self.ordered:
            return (self.columns[0].name, next(c.name for c in self.columns if c.kind == 'ordinal'))
        quals = tuple(c.name for c in self.columns if c.kind == 'qualifier')
        return (self.columns[0].name, *quals) if quals else (self.columns[0].name, self.columns[1].name)

    @property
    def extras(self) -> list:
        '''The qualifier and attribute columns (empty for a table that has none).'''
        return [c for c in self.columns if c.kind in ('qualifier', 'attribute')]


@dataclass
class Projection:
    '''Tables, plus a `name` that identifies the projection in the bookkeeping table (default: the root classes).'''
    tables: list
    name: str | None = None
    foreign_keys: bool = True

    def __post_init__(self):
        if self.name is None:
            self.name = ','.join(sorted({t.cls for t in self.tables if t.parent is None}))
        names = [t.name for t in self.tables]
        for n in {n for n in names if names.count(n) > 1}:
            raise CircumError(f'two tables are named {n!r}')
        for t in self.tables:
            if UPDATED in {c.name for c in t.columns}:
                raise CircumError(f'table {t.name} has a column named {UPDATED!r}, which every projected table '
                                  'keeps for the row\'s timestamp; rename it with @column')

    def ordered_tables(self) -> list:
        '''The tables in the order they can be created: every table after the ones its foreign keys reference.'''
        deps = {t.name: set() for t in self.tables}
        for t in self.tables:
            if t.parent:
                deps[t.name].add(t.parent)
            deps[t.name] |= {c.ref for c in t.columns if c.ref}
            deps[t.name].discard(t.name)  # a table may reference itself (a deferred FK handles the row order)
        unknown = {d for ds in deps.values() for d in ds} - set(deps)
        if unknown:
            raise CircumError(f'a column references {sorted(unknown)}, which is not in the projection')
        ts = graphlib.TopologicalSorter()
        for name in sorted(deps):
            ts.add(name, *sorted(deps[name]))
        try:
            order = list(ts.static_order())
        except graphlib.CycleError as e:
            raise CircumError(f'tables reference each other in a cycle {e.args[1]}; '
                              'build the Projection with foreign_keys=False') from e
        by_name = {t.name: t for t in self.tables}
        return [by_name[n] for n in order]


def _snake(name: str) -> str:
    s = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', name)
    s = re.sub(r'[^A-Za-z0-9_]+', '_', s).strip('_').lower()
    return s if s and not s[0].isdigit() else f'_{s}'


def single_valued(shapes) -> frozenset:
    '''
    The label IRIs whose `@cardinality` allows at most one value: what `store.overlay(single_cardinality=)`
    wants, so that a later layer *replaces* a single-valued label rather than adding a second value.
    `shapes` is a `Shapes` or a graph holding the declarations.
    '''
    sh = shapes if isinstance(shapes, Shapes) else load_shapes(shapes)
    return frozenset(k for k, p in sh.properties.items() if p.cardinality and p.cardinality[1] == 1)


def from_shapes(g, cls, *, shapes=None, array_columns: bool = False) -> Projection:
    '''
    Derive the projection for class `cls` (and the classes its edges point at) from the `@Property`
    shapes that apply to it, in `shapes` (a graph or `Shapes`) or else in `g` itself.

    A property with `@as` becomes a column typed from it (`integer`, `number` -> numeric, `datetime`
    -> timestamptz, `boolean`; anything else, and no `@as`, is text). `@cardinality` 1 is `NOT NULL`;
    `0..1`, or none declared, is nullable. A maximum above one becomes a child table, or with
    `array_columns` (PostgreSQL only) an array column. `@range -> C` becomes a foreign key column to
    C's table, which is included too; `@ordered: true` adds an `ordinal`. A property with no
    `@appliesTo` names no class, so it gives no column. `@table` and `@column` on a declaration
    override the derived names. A `@oneOf` becomes a CHECK.

    A property with several values may declare `@qualifier -> q` (a nested label that tells its values apart)
    and `@attribute -> a` (one that rides along): each becomes a column of its child table, typed from its
    own `@as`. The qualifiers, not the value, are then the key, so the same value can recur under another
    qualifier. A qualifier a value lacks is the empty string (text qualifiers only); an attribute it lacks is NULL.
    '''
    sg = shapes if isinstance(shapes, graph) else g
    sh = shapes if isinstance(shapes, Shapes) else load_shapes(sg)
    todo_root = str(g.resolve(cls))  # names the projection, as the root class
    tables, todo, seen = [], [todo_root], set()
    while todo:
        c = todo.pop(0)
        if c in seen:
            continue
        seen.add(c)
        root, children = _class_tables(sg, sh, c, array_columns)
        tables += [root, *children]
        todo += [x for t in (root, *children) for x in _range_classes(sh, t) if x not in seen]
    # edge columns reference the table of their class: resolve class ids to table names
    names = {t.cls: t.name for t in tables if t.parent is None}
    for t in tables:
        for col in t.columns:
            if col.kind == 'edge':
                col.ref = names.get(col.ref) if col.ref in names else None
    return Projection(tables, name=todo_root)


def _range_classes(sh, table) -> list:
    return [c.ref for c in table.columns if c.kind == 'edge' and c.ref]


def _name_of(sg, ident, term, default) -> str:
    n = sg.nodes.get(sg.resolve(ident)) if hasattr(sg, 'nodes') else None
    found = n.values(term) if n is not None else []
    return found[0] if found else default


def _extra_columns(sg, sh, p, pid) -> list:
    '''The qualifier columns, then the attribute columns, a property's declarations ask for.'''
    out = []
    for kind, ids in (('qualifier', p.qualifiers), ('attribute', p.attributes)):
        for qid in ids:
            q = sh.properties.get(qid)
            if q is None:
                raise CircumError(f'{_local(pid)}: @{kind} -> {_local(qid)}, which is not declared as a @Property')
            if q.range:
                raise CircumError(f'{_local(pid)}: @{kind} {_local(qid)} has a @range: a {kind} is a value')
            name = _name_of(sg, qid, ONYA_COLUMN, _snake(q.label or _local(qid)))
            ctype = TYPES.get(str(q.interp), 'text') if q.interp is not None else 'text'
            out.append(Column(name, ctype, kind == 'attribute', kind, qid, None,
                              str(q.interp) if q.interp is not None else None))
    return out


def _class_tables(sg, sh, cls, array_columns):
    '''The root table for `cls`, and a child table for each of its properties with several values.'''
    tname = _name_of(sg, cls, ONYA_TABLE, _snake(_local(cls)))
    ancestors = sh.closure([cls])
    descendants = frozenset(k for k in sh.classes if cls in sh.closure([k])) - {cls}
    cols = [Column('id', 'text', False, 'id')]
    children = []
    for pid in sorted(sh.properties):
        p = sh.properties[pid]
        if not {str(a) for a in p.applies_to} & ancestors:
            continue
        cname = _name_of(sg, pid, ONYA_COLUMN, _snake(p.label or _local(pid)))
        lo, hi = p.cardinality if p.cardinality else (0, 1)
        if p.range:
            # one range class: a foreign key to its table (resolved to a table name once all classes are read)
            ref = next(iter(p.range)) if len(p.range) == 1 else None
            proto = Column(f'{cname}_id', 'text', lo == 0, 'edge', pid, ref)
        else:
            ctype = TYPES.get(str(p.interp), 'text') if p.interp is not None else 'text'
            proto = Column(cname, ctype, lo == 0, 'value', pid, None, str(p.interp) if p.interp is not None else None,
                           tuple(sorted(p.one_of)) if hi == 1 and ctype == 'text' else ())
        extras = _extra_columns(sg, sh, p, pid)
        if extras and (hi == 1 or p.ordered or (array_columns and not p.range)):
            raise CircumError(f'{_local(pid)}: @qualifier and @attribute need a property that holds several values '
                              'in a child table (a @cardinality above 1, not ordered, and no array_columns)')
        if hi == 1:
            cols.append(proto)
        elif array_columns and not p.range:
            proto.array, proto.ordered = True, p.ordered
            cols.append(proto)
        else:
            payload = Column('target_id' if p.range else 'value', proto.type, False, proto.kind, pid, proto.ref,
                             proto.interp)
            kids = [Column(f'{tname}_id', 'text', False, 'id'), payload]
            kids += extras
            if p.ordered:
                kids.append(Column('ordinal', 'integer', False, 'ordinal'))
            children.append(Table(f'{tname}_{cname}', cls, kids, pid, tname, p.ordered, lo >= 1,
                                  frozenset(descendants)))
    root = Table(tname, cls, cols, also=frozenset(descendants))
    for t in children:
        t.also = root.also
    check_names(root, children)
    return root, children


def check_names(root, children):
    for t in (root, *children):
        names = [c.name for c in t.columns]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise CircumError(f'table {t.name} would have more than one column named {dup}; rename one with @column')
