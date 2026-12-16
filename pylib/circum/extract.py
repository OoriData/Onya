# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.extract
'''
The rows a projection takes from a graph, with values coerced to their column types.
'''

import datetime as _dt
from decimal import Decimal

from onya.circum.projection import CircumError, Projection, Table
from onya.graph import is_edge
from onya.interp import DEFAULT, InterpretationError
from onya.locations import describe
from onya.ordering import OrderingError, ordered
from onya.util import local_name as _local


def _utc(v) -> _dt.datetime:
    '''A date or datetime as an aware UTC datetime: a column of timestamptz has no naive values.'''
    if not isinstance(v, _dt.datetime):
        v = _dt.datetime(v.year, v.month, v.day)
    return v.replace(tzinfo=_dt.UTC) if v.tzinfo is None else v.astimezone(_dt.UTC)


def _coerce(col, value):
    '''A Python value from the interpretation, shaped for the column type (or ValueError).'''
    if col.type == 'integer':
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or value != int(value):
            raise ValueError(f'{value!r} is not an integer')
        return int(value)
    if col.type == 'numeric':
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
            raise ValueError(f'{value!r} is not a number')
        return value
    if col.type == 'timestamptz':
        if not isinstance(value, (_dt.date, _dt.datetime)):
            raise ValueError(f'{value!r} is not a date or datetime')
        return _utc(value)
    if col.type == 'boolean':
        if not isinstance(value, bool):
            raise ValueError(f'{value!r} is not a boolean')
        return value
    return value if isinstance(value, str) else str(value)


def _read(g, registry, col, a):
    '''The value of property assertion `a` for `col`: converted with its own `@as`, else the column's.'''
    iri = a.interp if a.interp is not None and a.interp in registry else col.interp
    interp = registry.get(iri) if iri is not None else None
    return _coerce(col, interp.to_python(a.value) if interp is not None else a.value)


def _claims(n, label) -> list:
    '''The distinct claims `n` makes under `label`, a value or an edge each, sorted for determinism.'''
    seen = {}
    for a in (*n.getprop(label), *n.getedge(label)):
        seen.setdefault(('e', str(a.target.id)) if is_edge(a) else ('p', a.value), a)
    return [seen[k] for k in sorted(seen)]


def rows(p: Projection, g, *, nodes=None, registry=DEFAULT) -> dict:
    '''
    `{table name: [row tuples]}` for the nodes of `g` (or just `nodes`), sorted by key. Values are Python
    values read through their interpretation (an `@as: integer` is an `int`); `timestamptz` values are
    aware UTC. Raises `CircumError`, listing every problem, for a value that is not valid for its
    column, a missing required value, a single-valued label with several values, or an edge to a node
    that is in no table.
    '''
    wanted = None if nodes is None else {str(g.resolve(n)) for n in nodes}
    out, problems = {t.name: [] for t in p.tables}, []

    def bad(n, a, label, why):
        where = describe(g.locate(a if a is not None else n)) if hasattr(g, 'locate') else ''
        problems.append(f'{n.id}: {_local(label)}: {why} {where}'.rstrip())

    def one(n, col, a):
        if is_edge(a) != (col.kind == 'edge'):
            why = 'is an edge, not a value' if is_edge(a) else 'is a value, not an edge'
            return bad(n, a, col.label, why)
        try:
            return _read(g, registry, col, a) if col.kind == 'value' else str(a.target.id)
        except (InterpretationError, ValueError) as e:
            bad(n, a, col.label, str(getattr(e, 'message', None) or e))

    for t in p.tables:
        for n in sorted(g.nodes.values(), key=lambda n: str(n.id)):
            if wanted is not None and str(n.id) not in wanted:
                continue
            if not t.classes & {str(x) for x in n.types}:
                continue
            if t.parent is None:
                row = [str(n.id)]
                for col in t.columns[1:]:
                    found = _claims(n, col.label)
                    if col.array:
                        vals = _ordered_or_sorted(n, col, found, bad) if col.ordered else found
                        row.append([v for v in (one(n, col, a) for a in vals) if v is not None])
                    elif len(found) > 1:
                        bad(n, found[1], col.label, f'{len(found)} values, but the shape allows one')
                        row.append(None)
                    elif not found:
                        if not col.nullable:
                            bad(n, None, col.label, 'required, but the node has none')
                        row.append(None)
                    else:
                        row.append(one(n, col, found[0]))
                out[t.name].append(tuple(row))
                continue
            payload = t.columns[1]
            if t.extras:
                found = [a for a in (*n.getprop(t.label), *n.getedge(t.label))]
                if t.required and not found:
                    bad(n, None, t.label, 'required (at least one), but the node has none')
                names = [c.name for c in t.columns]
                seen = {}  # key -> the row it holds
                for a in found:
                    v = one(n, payload, a)
                    if v is None:
                        continue
                    try:
                        row = (str(n.id), v, *(_nested_value(g, registry, c, a) for c in t.extras))
                    except (InterpretationError, ValueError) as e:
                        bad(n, a, t.label, str(getattr(e, 'message', None) or e))
                        continue
                    k = tuple(row[names.index(x)] for x in t.key)
                    if k not in seen:
                        seen[k] = row
                    elif seen[k] != row:  # the same key, different content: a human decides which is right
                        bad(n, a, t.label, f'conflict: {_key_text(t, k)} holds {_content(t, seen[k])} '
                                           f'and {_content(t, row)}')
                out[t.name] += list(seen.values())
                continue
            found = _claims(n, t.label)
            if t.required and not found:
                bad(n, None, t.label, 'required (at least one), but the node has none')
            if t.ordered:
                try:
                    found = ordered(n, t.label, found)
                except OrderingError as e:
                    bad(n, None, t.label, e.problem)
                    continue
            for a in found:
                v = one(n, payload, a)
                if v is not None:
                    out[t.name].append((str(n.id), v, _stamp(a)) if t.ordered else (str(n.id), v))
    for t in p.tables:
        out[t.name].sort(key=lambda r: tuple(r[[c.name for c in t.columns].index(k)] for k in t.key))
    if problems:
        raise CircumError(problems)
    if wanted is None and p.foreign_keys:
        _check_targets(p, out, g)
    return out


def _nested_value(g, registry, col, a):
    '''
    What the value assertion `a` says in qualifier or attribute column `col`: a Python value. Absent is NULL for
    an attribute, and for a text qualifier the empty string (a key can't be NULL); a typed qualifier can't be absent.
    '''
    if any(True for _ in a.getedge(col.label)):
        raise ValueError(f'{_local(col.label)} is an edge, not a value')
    found = {c.value: c for c in a.getprop(col.label)}
    if len(found) > 1:
        raise ValueError(f'{_local(col.label)} has {len(found)} different values on one value')
    if not found:
        if col.kind == 'attribute':
            return None
        if col.type == 'text':
            return ''
        raise ValueError(f'{_local(col.label)} is missing: a {col.type} qualifier is part of the key, so required')
    return _read(g, registry, col, next(iter(found.values())))


def _content(t: Table, row: tuple) -> tuple:
    '''A child row without its owner and key: the value and attributes, which are what can disagree.'''
    return tuple(v for c, v in zip(t.columns, row, strict=False) if c.name not in t.key)


def _key_text(t: Table, key: tuple) -> str:
    '''`period='2026', unit='hour'`: a child table's key, past the owner, as a reader would say it.'''
    return ', '.join(f'{n}={v!r}' for n, v in zip(t.key[1:], key[1:], strict=True))


def _ordered_or_sorted(n, col, found, bad):
    try:
        return ordered(n, col.label, found)
    except OrderingError as e:
        bad(n, None, col.label, e.problem)
        return []


def _stamp(a) -> int:
    from onya.ordering import stamp_of
    return stamp_of(a)


def _check_targets(p, out, g):
    '''A foreign key to a table needs a row there: report edges to nodes that are not in it, naming the source.'''
    ids = {t.name: {r[0] for r in out[t.name]} for t in p.tables if t.parent is None}
    problems = []
    for t in p.tables:
        for i, c in enumerate(t.columns):
            if c.kind == 'edge' and c.ref in ids:
                problems += [f'{r[0]}: {_local(c.label)}: points at {r[i]}, which is not in table {c.ref}'
                             for r in out[t.name] if r[i] is not None and r[i] not in ids[c.ref]]
    if problems:
        raise CircumError(problems)
