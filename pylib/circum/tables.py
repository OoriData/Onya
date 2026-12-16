# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.tables
'''
When a sidecar is a table the projection made, everything a resolver or writer needs is in the `Projection`:
the table, its key, its column types and its foreign keys. SQL comes only from those names (quoted by `_q`),
never from text in the graph (`@table`, `@column`, `@queryDetail`). Sidecars that are some other store, or
a table somebody else built, keep hand-written resolvers.
'''

import datetime as _dt

from onya.circum.backends import _target
from onya.circum.sql import _q
from onya.circum.load import _UPDATED_COLUMN, _check_schema, _marks, _norm
from onya.circum.projection import UPDATED, CircumError, Column, Projection, Table
from onya.circum.extract import _coerce, _content, _key_text
from onya.circum.sidecar import Edge, Node, Text
from onya.interp import DEFAULT, InterpretationError
from onya.util import local_name as _local


def _places(p: Projection) -> dict:
    '''`{label IRI: [(table, column)]}` for each property the projection holds: a root column, or a child payload.'''
    found: dict = {}
    for t in p.tables:
        held = [(str(c.label), c) for c in t.columns[1:]] if t.parent is None else [(str(t.label), t.columns[1])]
        for label, col in held:
            found.setdefault(label, []).append((t, col))
    return {label: where for label, where in found.items()}


def _ambiguous(label, where):
    '''Stands in for a label held in several tables (a property shared by classes): which one is not for us to guess.'''
    names = sorted(t.name for t, _ in where)

    async def refuse(*_):
        raise CircumError(f'{label} is held in several tables {names}: write its resolver or writer by hand')
    return refuse


def _root_of(p: Projection, t: Table) -> Table:
    return t if t.parent is None else next(x for x in p.tables if x.name == t.parent)


def _check_sidecar(ctx, root: Table) -> None:
    '''The declared sidecar's `@table` must be the table the projection holds the property in.'''
    if ctx.sidecar.table is not None and ctx.sidecar.table != root.name:
        raise CircumError(f'{ctx.label}: sidecar {ctx.sidecar.id} declares @table {ctx.sidecar.table!r}, but the '
                          f'projection holds this property in {root.name!r}')


async def _fetch_in(be, t: Table, ids: list) -> list:
    '''Every row of `t` (its columns, then `updated`) whose owner is in `ids`: one query per 500, or one `ANY`.'''
    base = (f'SELECT {", ".join(map(_q, [c.name for c in t.columns] + [UPDATED]))} FROM {_q(t.name)} '
            f'WHERE {_q(t.columns[0].name)} ')
    if be.dialect == 'postgres':
        return await be.fetch(base + '= ANY($1)', (ids,))
    out = []
    for i in range(0, len(ids), 500):  # well under SQLite's limit on variables
        chunk = ids[i:i + 500]
        out += await be.fetch(base + f'IN ({", ".join("?" * len(chunk))})', tuple(chunk))
    return out


def _text_of(col, v) -> str:
    '''The text a stored value was projected from, in a form its interpretation reads back.'''
    n = _norm(Column(col.name, col.type), v)  # one element: an array column's `_norm` would split a string
    if col.type == 'timestamptz':
        return n.isoformat().replace('+00:00', 'Z')
    if col.type == 'numeric':
        return format(n, 'f')
    if col.type == 'boolean':
        return 'true' if n else 'false'
    return str(int(n)) if col.type == 'integer' else str(n)


def _resolver(p: Projection, t: Table, col: Column):
    root = _root_of(p, t)
    classes = {x.name: x.cls for x in p.tables if x.parent is None}  # table name -> class IRI
    ordinal = next((i for i, c in enumerate(t.columns) if c.kind == 'ordinal'), None)
    quals = [(i, c) for i, c in enumerate(t.columns) if c.kind == 'qualifier']
    attrs = [(i, c) for i, c in enumerate(t.columns) if c.kind == 'attribute']

    async def resolve(subjects, ctx):
        _check_sidecar(ctx, root)
        async with _target(ctx.conn) as be:
            await _check_schema(be, p, [t])
            found = await _fetch_in(be, t, [str(s) for s in subjects])
        if t.parent is None:
            at = [c.name for c in t.columns].index(col.name)
            order = lambda r: r[0]  # noqa: E731
        else:
            at = 1
            order = ((lambda r: (r[0], r[ordinal])) if ordinal is not None
                     else (lambda r: (r[0], *(str(r[i]) for i, _ in quals), str(r[1]))))
        out: dict = {}
        for r in sorted(found, key=order):
            when = _norm(_UPDATED_COLUMN, r[-1])  # the row's own time; None leaves the default
            for v in (r[at] or []) if col.array else [r[at]]:
                if v is None:
                    continue
                if col.kind == 'edge':
                    cls = classes.get(col.ref)
                    item = Edge(str(v), Node((cls,)) if cls else None, as_of=when)
                else:
                    item = Text(_text_of(col, v), as_of=when, interp=col.interp)
                # a text qualifier that is '' is "none given"; an attribute that is NULL likewise: neither is asserted
                item.qualifiers = {str(c.label): _text_of(c, r[i]) for i, c in quals if r[i] not in (None, '')}
                item.attributes = {str(c.label): _text_of(c, r[i]) for i, c in attrs if r[i] is not None}
                out.setdefault(r[0], []).append(item)
        return out
    return resolve


def table_resolvers(p: Projection) -> dict:
    '''
    `{label IRI: resolver}` for every property the projection holds in a table, to merge into a `Registry`:
    `registry.resolvers.update(table_resolvers(p))`. Each resolver reads from `ctx.conn`, which takes what
    `materialize` takes (a URL, an `onya.store` store, a `sqlite3.Connection` or an asyncpg pool), in one
    query for all the subjects. Values come back as the text the projection was built from, with the column's
    interpretation, and `@asOf` is the row's `updated`. A label held in several tables (a property shared by
    classes that have their own tables) gets a stand-in that raises `CircumError`: write that one by hand.
    A call raises `CircumError` if the sidecar's `@table` is not the table holding the property, or if the
    table no longer matches the projection.
    '''
    return {label: _resolver(p, *where[0]) if len(where) == 1 else _ambiguous(label, where)
            for label, where in _places(p).items()}


async def _missing_owners(be, root: Table, ids: list) -> set:
    return set(ids) - {r[0] for r in await _fetch_in(be, root, ids)}


def _refuse_new_rows(root: Table, missing, label) -> None:
    '''A row can only be inserted if nothing else in it is required: otherwise the node breaks its cardinality.'''
    needed = [c.name for c in root.columns[1:] if not c.nullable and str(c.label) != str(label)]
    if missing and needed:
        raise CircumError(f'{sorted(missing)[0]}{" and others" if len(missing) > 1 else ""}: no row in {root.name}, '
                          f'and a new one also needs {needed} (@cardinality 1, NOT NULL): the node does not '
                          'satisfy its shape, so there is nothing valid to insert')


def _column_value(col: Column, item, subject):
    '''What to store in `col` for a writer's `Edge` or `Text`: an id, or the value read through its interpretation.'''
    if (col.kind == 'edge') != isinstance(item, Edge):
        raise CircumError(f'{subject}: {_local(col.label)} is {"an edge" if col.kind == "edge" else "a value"} '
                          f'in the table, but the graph has {"an edge" if isinstance(item, Edge) else "a value"}')
    if col.kind == 'edge':
        return str(item.target)
    iri = item.interp if item.interp is not None and item.interp in DEFAULT else col.interp
    interp = DEFAULT.get(iri) if iri is not None else None
    try:
        return _coerce(col, interp.to_python(item.value) if interp is not None else item.value)
    except (InterpretationError, ValueError) as e:
        raise CircumError(f'{subject}: {_local(col.label)}: {getattr(e, "message", None) or e}') from e


def _extra_values(t: Table, item, subject) -> tuple:
    '''
    The values for `t`'s qualifier and attribute columns, from a writer's `item`: absent is `''` for a text
    qualifier and NULL for an attribute. A label the table has no such column for is refused, not dropped: a writer
    that was given it would otherwise lose it silently.
    '''
    given = {'qualifier': {str(k): v for k, v in item.qualifiers.items()},
             'attribute': {str(k): v for k, v in item.attributes.items()}}
    for kind, d in given.items():
        if stray := sorted(set(d) - {str(c.label) for c in t.extras if c.kind == kind}):
            raise CircumError(f'{subject}: {_local(t.label or "")}: table {t.name} has no {kind} column for '
                              f'{[_local(x) for x in stray]}')
    out = []
    for c in t.extras:
        v = given[c.kind].get(str(c.label))
        if v is None or (v == '' and c.kind == 'qualifier'):
            if c.kind == 'qualifier' and c.type != 'text':
                raise CircumError(f'{subject}: {_local(c.label)} is part of the key of {t.name} and has no value')
            out.append('' if c.kind == 'qualifier' else None)
        else:
            out.append(_column_value(c, Text(v), subject))
    return tuple(out)


async def _check_targets_exist(be, p: Projection, col: Column, ids) -> None:
    '''An edge column is a foreign key: its target needs a row in the referenced table.'''
    if col.kind != 'edge' or not col.ref or not p.foreign_keys:
        return
    ref = next(x for x in p.tables if x.name == col.ref)
    missing = await _missing_owners(be, ref, sorted(set(ids)))
    if missing:
        raise CircumError(f'{_local(col.label)} points at {sorted(missing)}, which are not in table {ref.name}')


def _writer(p: Projection, t: Table, col: Column):
    root = _root_of(p, t)

    async def write(rows, ctx):
        _check_sidecar(ctx, root)
        now = _dt.datetime.now(_dt.UTC)
        async with _target(ctx.conn) as be:
            stamp = be.encode(_UPDATED_COLUMN, now)
            async with be.transaction():
                await _check_schema(be, p, [root] if t is root else [root, t])
                subjects = sorted(map(str, rows))
                values = {s: [_column_value(col, i, s) for i in rows[s]] for s in subjects}
                extras = {s: [_extra_values(t, i, s) for i in rows[s]] for s in subjects}
                await _check_targets_exist(be, p, col, [v for vs in values.values() for v in vs])
                missing = await _missing_owners(be, root, subjects)
                _refuse_new_rows(root, missing, col.label if t is root else None)
                if t.parent is None:
                    await _write_root(be, root, col, values, missing, stamp)
                elif t.extras:
                    await _write_keyed(be, root, t, values, extras, missing, stamp)
                else:
                    await _write_child(be, root, t, values, missing, stamp)
    return write


async def _write_root(be, root, col, values, missing, stamp) -> None:
    '''Set a root-table column for each subject; insert the row if the table has none. Unchanged values are left.'''
    for s, vs in values.items():
        if len(vs) > 1 and not col.array:
            raise CircumError(f'{s}: {_local(col.label)} has {len(vs)} values, but its column holds one')
    stored = {r[0]: r for r in await _fetch_in(be, root, [s for s in values if s not in missing])}
    at = [c.name for c in root.columns].index(col.name)
    ins, upd = [], []
    for s, vs in values.items():
        new = vs if col.array else vs[0]
        if s in missing:
            ins.append((s, be.encode(col, new), stamp))
        elif _norm(col, stored[s][at]) != _norm(col, new):  # idempotent: a value already there is not rewritten
            upd.append((be.encode(col, new), stamp, s))
    if upd:
        m = _marks(be, 3)
        await be.executemany(f'UPDATE {_q(root.name)} SET {_q(col.name)} = {m[0]}, {_q(UPDATED)} = {m[1]} '
                             f'WHERE {_q(root.columns[0].name)} = {m[2]}', upd)
    if ins:
        await be.executemany(f'INSERT INTO {_q(root.name)} ({_q(root.columns[0].name)}, {_q(col.name)}, '
                             f'{_q(UPDATED)}) VALUES ({", ".join(_marks(be, 3))})', ins)


async def _write_child(be, root, t, values, missing, stamp) -> None:
    '''Add the rows a child table lacks: one per (owner, value), never deleting any.'''
    if missing:  # the owners need a row of their own first
        await be.executemany(f'INSERT INTO {_q(root.name)} ({_q(root.columns[0].name)}, {_q(UPDATED)}) '
                             f'VALUES ({", ".join(_marks(be, 2))})', [(s, stamp) for s in sorted(missing)])
    col = t.columns[1]
    have = {(r[0], r[1]) for r in await _fetch_in(be, t, list(values))}
    new = [(s, be.encode(col, v), stamp) for s, vs in values.items() for v in vs
           if (s, be.encode(col, v)) not in have]
    if new:
        await be.executemany(f'INSERT INTO {_q(t.name)} ({_q(t.columns[0].name)}, {_q(col.name)}, {_q(UPDATED)}) '
                             f'VALUES ({", ".join(_marks(be, 3))})', new)


async def _write_keyed(be, root, t, values, extras, missing, stamp) -> None:
    '''
    Add the rows a qualified child table lacks, one per (owner, qualifiers). A row that is already there is left
    alone if it says the same, and is a conflict if it doesn't (a changed amount is for a person to see), as is
    one batch giving a key two different contents. Nothing is written when there is a conflict, and nothing is deleted.
    '''
    names = [c.name for c in t.columns]
    cols = {c.name: c for c in t.columns}
    kix = [names.index(k) for k in t.key]
    norm = lambda r: tuple(_norm(cols[n], v) for n, v in zip(names, r, strict=False))  # noqa: E731
    have = {tuple(norm(r)[i] for i in kix): norm(r) for r in await _fetch_in(be, t, list(values))}
    new, seen, conflicts = [], {}, []
    for s in sorted(values):
        for v, ex in zip(values[s], extras[s], strict=True):
            row = (s, v, *ex)
            r = norm(row)
            k = tuple(r[i] for i in kix)
            held = seen.get(k) or have.get(k)
            if held is None:
                new.append(row)
            elif held[:len(names)] != r:
                conflicts.append(f'{s}: {_local(t.label)}: {_key_text(t, k)} holds {_content(t, held)}, '
                                 f'not {_content(t, r)}: a changed value is for a person to decide')
            seen[k] = held if held is not None else r
    if conflicts:
        raise CircumError(conflicts)
    if missing:  # the owners need a row of their own first
        await be.executemany(f'INSERT INTO {_q(root.name)} ({_q(root.columns[0].name)}, {_q(UPDATED)}) '
                             f'VALUES ({", ".join(_marks(be, 2))})', [(s, stamp) for s in sorted(missing)])
    if new:
        await be.executemany(f'INSERT INTO {_q(t.name)} ({", ".join(map(_q, [*names, UPDATED]))}) '
                             f'VALUES ({", ".join(_marks(be, len(names) + 1))})',
                             [(*(be.encode(cols[n], v) for n, v in zip(names, row, strict=False)), stamp)
                              for row in new])


def table_writers(p: Projection) -> dict:
    '''
    `{label IRI: writer}` for the properties `emit` can write into the projection's tables: the inverse of
    `table_resolvers`. A writer sets a single-valued column (or adds the missing rows of a child table),
    stamps what it changes with `updated`, is idempotent, and never deletes. A child table with `@qualifier`s
    adds a row per (owner, qualifiers), and a key that already holds a different value or attribute is a
    `CircumError` naming it (a changed amount is for a person to decide), with nothing written. A node with no
    row gets one only if every other column may be NULL; otherwise `CircumError` names the columns it would need.
    An edge to a node that has no row in the referenced table is refused. Properties whose order matters (an
    ordered child table or array) get no writer: `emit` leaves ordered values in the graph for review.
    '''
    return {label: _writer(p, *where[0]) if len(where) == 1 else _ambiguous(label, where)
            for label, where in _places(p).items() if not any(t.ordered or col.ordered for t, col in where)}
