# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum.backends
'''
Thin on purpose: three operations and a transaction. SQLite goes through the stdlib; PostgreSQL
through asyncpg, imported only when used (`pip install "onya[postgres]"`).
'''

import asyncio
import contextlib
import sqlite3

from onya.circum.sql import _q


class _Sqlite:
    dialect, marker = 'sqlite', '?'

    def __init__(self, conn, lock=None):
        self.conn, self.lock = conn, lock or asyncio.Lock()

    async def _run(self, fn):
        return await asyncio.to_thread(fn)

    async def fetch(self, sql, params=()):
        return await self._run(lambda: [tuple(r) for r in self.conn.execute(sql, params).fetchall()])

    async def execute(self, sql, params=()):
        await self._run(lambda: self.conn.execute(sql, params))

    async def executemany(self, sql, rows):
        await self._run(lambda: self.conn.executemany(sql, rows))

    async def tables(self):
        return {r[0] for r in await self.fetch("SELECT name FROM sqlite_master WHERE type = 'table'")}

    async def columns(self, table):
        '''`{column name: declared type, lowercase}` of a table (empty if there is none).'''
        return {r[1]: (r[2] or '').lower() for r in await self.fetch(f'PRAGMA table_info({_q(table)})')}

    @contextlib.asynccontextmanager
    async def transaction(self):
        async with self.lock:
            await self.execute('BEGIN')
            try:
                yield
            except BaseException:
                await self.execute('ROLLBACK')
                raise
            await self.execute('COMMIT')

    def encode(self, col, v):
        if v is None:
            return None
        if col.type == 'timestamptz':
            return v.isoformat()
        if col.type == 'numeric':
            return str(v)
        return int(v) if col.type == 'boolean' else v


class _Postgres:
    dialect = 'postgres'
    marker = '$'

    def __init__(self, conn):
        self.conn = conn  # one connection for the whole call, so reads outside a transaction work too

    async def fetch(self, sql, params=()):
        return [tuple(r) for r in await self.conn.fetch(sql, *params)]

    async def execute(self, sql, params=()):
        await self.conn.execute(sql, *params)

    async def executemany(self, sql, rows):
        await self.conn.executemany(sql, rows)

    async def tables(self):
        found = await self.fetch('SELECT table_name FROM information_schema.tables '
                                 'WHERE table_schema = current_schema()')
        return {r[0] for r in found}

    async def columns(self, table):
        found = await self.fetch('SELECT column_name, data_type FROM information_schema.columns '
                                 'WHERE table_schema = current_schema() AND table_name = $1', (table,))
        return {name: kind.lower() for name, kind in found}

    @contextlib.asynccontextmanager
    async def transaction(self):
        async with self.conn.transaction():
            yield

    def encode(self, col, v):
        return v


@contextlib.asynccontextmanager
async def _target(target):
    '''Open `target` (a URL, an `onya.store` store, a `sqlite3.Connection` or an asyncpg pool) as a backend.'''
    if isinstance(target, str):
        scheme = target.partition(':')[0].lower()
        if scheme == 'sqlite':
            from onya.store.sqlite import _url_to_path
            conn = await asyncio.to_thread(lambda: sqlite3.connect(_url_to_path(target), check_same_thread=False))
            await asyncio.to_thread(lambda: conn.execute('PRAGMA foreign_keys=ON'))
            try:
                yield _Sqlite(conn)
            finally:
                await asyncio.to_thread(conn.close)
            return
        if scheme in ('postgres', 'postgresql'):
            try:
                import asyncpg
            except ImportError as e:
                raise ImportError('PostgreSQL support requires: pip install "onya[postgres]"') from e
            conn = await asyncpg.connect(target)
            try:
                yield _Postgres(conn)
            finally:
                await conn.close()
            return
        raise ValueError(f'Unknown target URL scheme {scheme!r}; known: sqlite, postgresql')
    if isinstance(target, sqlite3.Connection):
        yield _Sqlite(target)
    elif hasattr(target, '_conn') and isinstance(target._conn, sqlite3.Connection):  # an onya.store SqliteStore
        yield _Sqlite(target._conn, target._lock)
    elif hasattr(target, '_pool') or hasattr(target, 'acquire'):  # an onya.store PostgresStore, or an asyncpg pool
        async with (getattr(target, '_pool', None) or target).acquire() as conn:
            yield _Postgres(conn)
    else:
        raise TypeError(f'cannot project into {target!r}: expected a URL, an onya.store store or a connection')
