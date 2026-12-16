# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.sql
'''
DDL for a projection: `CREATE TABLE` statements for SQLite or PostgreSQL.
'''

import re

from onya.circum.projection import UPDATED, CircumError, Projection

_SQLITE_TYPES = {'text': 'TEXT', 'integer': 'INTEGER', 'numeric': 'NUMERIC', 'timestamptz': 'TEXT',
                 'boolean': 'INTEGER'}
_SAFE_NAME = re.compile(r'^[a-z_][a-z0-9_]*$')
# Enough of the SQL reserved words that a label or class can plausibly be called, to quote them
_RESERVED = frozenset('''all and any as asc between by case check column constraint create default desc distinct
    do else end except false for foreign from group having in index intersect into is join key like limit not
    null offset on or order primary references select table then to true union unique user using value values
    when where with'''.split())


def _q(name: str) -> str:
    return name if _SAFE_NAME.match(name) and name not in _RESERVED else '"' + name.replace('"', '""') + '"'


def _type(col, dialect: str) -> str:
    if col.array:
        if dialect != 'postgres':
            raise CircumError(f'array column {col.name}: arrays need PostgreSQL (use a child table for sqlite)')
        return f'{col.type}[]'
    return col.type if dialect == 'postgres' else _SQLITE_TYPES[col.type]


def statements(p: Projection, dialect: str = 'postgres', *, if_not_exists: bool = False) -> list:
    '''One `CREATE TABLE` per table, in an order where each follows the tables its foreign keys name.'''
    if dialect not in ('postgres', 'sqlite'):
        raise ValueError(f"dialect must be 'postgres' or 'sqlite', not {dialect!r}")
    ine = 'IF NOT EXISTS ' if if_not_exists else ''
    out = []
    for t in p.ordered_tables():
        lines = []
        for c in t.columns:
            line = f'{_q(c.name)} {_type(c, dialect)}' + ('' if c.nullable else ' NOT NULL')
            lines.append(line)
        lines.append(f'{_q(UPDATED)} ' + ('TEXT' if dialect == 'sqlite' else 'timestamptz'))
        lines.append(f'PRIMARY KEY ({", ".join(map(_q, t.key))})')
        if p.foreign_keys:
            if t.parent:
                lines.append(f'FOREIGN KEY ({_q(t.columns[0].name)}) REFERENCES {_q(t.parent)} (id) '
                             'ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED')
            lines += [f'FOREIGN KEY ({_q(c.name)}) REFERENCES {_q(c.ref)} (id) DEFERRABLE INITIALLY DEFERRED'
                      for c in t.columns if c.ref]
        for c in t.columns:
            if c.one_of:
                vals = ', '.join("'" + v.replace("'", "''") + "'" for v in c.one_of)
                lines.append(f'CHECK ({_q(c.name)} IN ({vals}))')
        out.append(f'CREATE TABLE {ine}{_q(t.name)} (\n    ' + ',\n    '.join(lines) + '\n);')
    return out


def ddl(p: Projection, dialect: str = 'postgres') -> str:
    '''The projection's `CREATE TABLE` statements as one script (`dialect` is `postgres` or `sqlite`).'''
    return '\n\n'.join(statements(p, dialect))
