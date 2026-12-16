# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.load
'''
Writing a projection's rows into a database, and the record of each run.
'''

import datetime as _dt
from dataclasses import dataclass, field
from decimal import Decimal

from onya.circum.backends import _target
from onya.circum.sql import _SQLITE_TYPES, _q, statements
from onya.circum.projection import UPDATED, CircumError, Column, Projection, Table
from onya.circum.extract import _utc, rows
from onya.digest import digest
from onya.interp import DEFAULT

RUNS_TABLE = 'onya_circum_runs'


@dataclass
class Report:
    '''What a `materialize` did: tables created, rows inserted / updated / left unchanged / deleted, and the
    digest of the graph it projected.'''
    created: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    graph_digest: str = ''
    tables: dict = field(default_factory=dict)  # table name -> (inserted, updated, unchanged, deleted)

    def __str__(self) -> str:
        return (f'{self.created} tables created, {self.inserted} rows inserted, {self.updated} updated, '
                f'{self.unchanged} unchanged, {self.deleted} deleted ({self.graph_digest})')


def _norm(col, v):
    '''One comparable form for a stored value and a new value alike, whichever backend stored it.'''
    if v is None:
        return None
    if col.array:
        return [_norm(Column(col.name, col.type), x) for x in v]
    if col.type == 'timestamptz':
        return _utc(_dt.datetime.fromisoformat(v) if isinstance(v, str) else v)
    if col.type == 'numeric':
        return Decimal(str(v))
    if col.type == 'boolean':
        return bool(v)
    return v


def _marks(be, n, start=1):
    return [('?' if be.marker == '?' else f'${i}') for i in range(start, start + n)]


async def materialize(target, p: Projection, g, *, nodes=None, registry=DEFAULT) -> Report:
    '''
    Write the projection of `g` into `target`: create the tables that are missing, then insert, update
    and delete rows until the tables hold exactly what `rows(p, g)` gives. A second run over an
    unchanged graph reports every row `unchanged`. It all happens in one transaction, and the rows are
    built and checked first, so a bad value (a `CircumError` naming its node and line) writes nothing.

    target -- `'sqlite:path'`, `'postgresql://...'` (asyncpg), or an open `onya.store` store, `sqlite3.Connection`
        or asyncpg pool
    nodes -- only (re)project these nodes: rows owned by other nodes are left alone, and rows owned by one of
        `nodes` that no longer exists are deleted. Pass the ids whose `onya.digest.node_digests` changed.

    Tables are created if absent and never altered. A table that no longer matches the projection (a column
    missing, extra or of another type, as after a migration or a hand-made `ALTER TABLE`) is a `CircumError`
    naming the difference, before any row is written: after changing a projection's columns, drop the tables.
    Every row inserted or changed is stamped in its `updated` column with the time of the run.
    The bookkeeping row (`onya_circum_runs`) records the digest of the *whole* graph either way.
    '''
    data = rows(p, g, nodes=nodes, registry=registry)
    wanted = None if nodes is None else {str(g.resolve(n)) for n in nodes}
    report = Report(graph_digest=digest(g))
    now = _dt.datetime.now(_dt.UTC)
    async with _target(target) as be:
        async with be.transaction():
            have = await be.tables()
            for t in p.ordered_tables():
                report.created += t.name not in have
            for sql in statements(p, be.dialect, if_not_exists=True):
                await be.execute(sql)
            await be.execute(_runs_ddl(be))
            await _check_schema(be, p)
            for t in p.ordered_tables():
                stats = await _sync_table(be, t, data[t.name], wanted, now)
                report.tables[t.name] = stats
                totals = (report.inserted, report.updated, report.unchanged, report.deleted)
                report.inserted, report.updated, report.unchanged, report.deleted = (
                    a + b for a, b in zip(totals, stats, strict=True))
            marks = _marks(be, 7)
            await be.execute(f'INSERT INTO {RUNS_TABLE} VALUES ({", ".join(marks)})', (
                now.isoformat() if be.dialect == 'sqlite' else now, p.name, report.graph_digest,
                report.inserted, report.updated, report.unchanged, report.deleted))
    return report


def _runs_ddl(be) -> str:
    when = 'TEXT' if be.dialect == 'sqlite' else 'timestamptz'
    return (f'CREATE TABLE IF NOT EXISTS {RUNS_TABLE} (run_at {when} NOT NULL, projection TEXT NOT NULL, '
            'graph_digest TEXT NOT NULL, inserted INTEGER NOT NULL, updated INTEGER NOT NULL, '
            'unchanged INTEGER NOT NULL, deleted INTEGER NOT NULL)')


_UPDATED_COLUMN = Column(UPDATED, 'timestamptz')
_PG_TYPES = {'text': 'text', 'integer': 'integer', 'numeric': 'numeric', 'timestamptz': 'timestamp with time zone',
             'boolean': 'boolean'}


def _stored_type(col, dialect: str) -> str:
    '''The type a backend reports for `col`'s column (`PRAGMA table_info` declared type, or `data_type`).'''
    if dialect == 'sqlite':
        return _SQLITE_TYPES[col.type].lower()
    return 'array' if col.array else _PG_TYPES[col.type]


async def _check_schema(be, p: Projection, tables=None) -> None:
    '''
    `CircumError` unless each table (of `tables`, default all) is what `p` says: every column, its `updated`,
    and nothing else, with the types `statements` gives. The tables are an agreed contract between the
    projection, `augment` and `emit`; one that a migration or a hand-made `ALTER TABLE` changed can't be
    trusted to be read or written.
    '''
    problems = []
    for t in tables or p.tables:
        found = await be.columns(t.name)
        if not found:
            problems.append(f'table {t.name} does not exist')
            continue
        want = {c.name: _stored_type(c, be.dialect) for c in t.columns}
        want[UPDATED] = _stored_type(_UPDATED_COLUMN, be.dialect)
        missing, extra = sorted(set(want) - set(found)), sorted(set(found) - set(want))
        wrong = [f'{n} is {found[n]}, expected {want[n]}' for n in sorted(set(want) & set(found))
                 if found[n] != want[n]]
        if missing or extra or wrong:
            bits = ([f'missing {missing}'] if missing else []) + ([f'unexpected {extra}'] if extra else []) + wrong
            hint = (f' (a table made before 0.6.1 has no {UPDATED!r}: it can be added with ALTER TABLE, or the '
                    'tables rebuilt)') if UPDATED in missing else ''
            problems.append(f'table {t.name} no longer follows the projection: {"; ".join(bits)}{hint}')
    if problems:
        raise CircumError(problems)


async def _sync_table(be, t: Table, new: list, wanted, now) -> tuple:
    '''Make the stored rows of `t` match `new` (for the owners in `wanted`, or all); counts of changes.'''
    names = [c.name for c in t.columns]
    cols = {c.name: c for c in t.columns}
    kix = [names.index(k) for k in t.key]
    key = lambda r: tuple(r[i] for i in kix)  # noqa: E731
    stored = {}
    for r in await be.fetch(f'SELECT {", ".join(map(_q, names))} FROM {_q(t.name)}'):
        if wanted is None or r[0] in wanted:
            stored[key(r)] = r
    ins, upd, dele, same = [], [], [], 0
    wanted_keys = {key(r) for r in new}
    for r in new:
        old = stored.get(key(r))
        if old is None:
            ins.append(r)
        elif all(_norm(cols[n], a) == _norm(cols[n], b) for n, a, b in zip(names, old, r, strict=False)):
            same += 1
        else:
            upd.append(r)
    dele = [k for k in stored if k not in wanted_keys]
    enc = lambda r: tuple(be.encode(cols[n], v) for n, v in zip(names, r, strict=False))  # noqa: E731
    stamp = be.encode(_UPDATED_COLUMN, now)
    nonkey = [n for n in names if n not in t.key]
    if dele:
        cond = ' AND '.join(f'{_q(k)} = {m}' for k, m in zip(t.key, _marks(be, len(t.key)), strict=True))
        await be.executemany(f'DELETE FROM {_q(t.name)} WHERE {cond}', [k for k in dele])
    if upd and nonkey:
        sets = ', '.join(f'{_q(n)} = {m}' for n, m in zip([*nonkey, UPDATED], _marks(be, len(nonkey) + 1), strict=True))
        where_marks = _marks(be, len(t.key), len(nonkey) + 2)
        cond = ' AND '.join(f'{_q(k)} = {m}' for k, m in zip(t.key, where_marks, strict=True))
        await be.executemany(f'UPDATE {_q(t.name)} SET {sets} WHERE {cond}', [
            (*(enc(r)[names.index(n)] for n in nonkey), stamp, *(enc(r)[i] for i in kix)) for r in upd])
    if ins:
        await be.executemany(f'INSERT INTO {_q(t.name)} ({", ".join(map(_q, [*names, UPDATED]))}) '
                             f'VALUES ({", ".join(_marks(be, len(names) + 1))})', [(*enc(r), stamp) for r in ins])
    return len(ins), len(upd), same, len(dele)


async def last_run(target, p: Projection | str) -> dict | None:
    '''The most recent bookkeeping row for projection `p` (or its name), as a dict, or None if it never ran.'''
    name = p if isinstance(p, str) else p.name
    async with _target(target) as be:
        if RUNS_TABLE not in await be.tables():
            return None
        found = await be.fetch(f'SELECT run_at, projection, graph_digest, inserted, updated, unchanged, deleted '
                               f'FROM {RUNS_TABLE} WHERE projection = {_marks(be, 1)[0]} ORDER BY run_at DESC', (name,))
    if not found:
        return None
    keys = ('run_at', 'projection', 'graph_digest', 'inserted', 'updated', 'unchanged', 'deleted')
    return dict(zip(keys, found[0], strict=True))
