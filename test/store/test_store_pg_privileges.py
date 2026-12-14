# -*- coding: utf-8 -*-
# test/store/test_store_pg_privileges.py
'''
A least-privilege application role (data privileges only, no CREATE) can open a PostgreSQL
store someone else provisioned; when the schema is missing, it gets a clear ``StoreError``
naming what's missing. Gated on ``ONYA_TEST_PG_DSN``, which must connect as a role able to
create roles (e.g. the superuser a local container starts with). The temporary role and
schema are dropped afterwards.

    ONYA_TEST_PG_DSN=postgresql://... pytest -m integration test/store/test_store_pg_privileges.py
'''

import os
import secrets
from urllib.parse import urlsplit, urlunsplit

import pytest

from onya.serial import literate
from onya.store import connect
from onya.store.exceptions import StoreError

pytestmark = pytest.mark.integration

PG_DSN = os.environ.get('ONYA_TEST_PG_DSN')
NAME = 'http://example.org/graphs/priv'
DOC = '''# @docheader
* @nodebase: http://example.org/lib/
* @schema: https://schema.org/

# ada [Person]
* name: Ada Lovelace
'''


def _dsn_as(user: str, password: str, query: str = '') -> str:
    parts = urlsplit(PG_DSN)
    host = parts.hostname + (f':{parts.port}' if parts.port else '')
    return urlunsplit((parts.scheme, f'{user}:{password}@{host}', parts.path, query, ''))


@pytest.fixture
async def app_role():
    '''A LOGIN role with only USAGE + DML on the (already provisioned) public schema.'''
    if not PG_DSN:
        pytest.skip('ONYA_TEST_PG_DSN not set')
    asyncpg = pytest.importorskip('asyncpg')
    async with await connect(PG_DSN):  # make sure the schema exists (as the owner)
        pass
    role, pw = f'onya_app_{secrets.token_hex(4)}', secrets.token_hex(16)
    schema = f'{role}_empty'
    admin = await asyncpg.connect(PG_DSN)
    db = admin._params.database
    try:
        await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}'")
        await admin.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {role}')
        await admin.execute(f'GRANT USAGE ON SCHEMA public TO {role}')
        await admin.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}')
        await admin.execute(f'CREATE SCHEMA {schema}')      # empty; the role may use but not create in it
        await admin.execute(f'GRANT USAGE ON SCHEMA {schema} TO {role}')
        yield role, pw, schema
    finally:
        await admin.execute(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        await admin.execute(f'DROP OWNED BY {role}')         # revokes its grants
        await admin.execute(f'DROP ROLE IF EXISTS {role}')
        await admin.close()


async def test_data_only_role_opens_provisioned_store(app_role):
    role, pw, _ = app_role
    async with await connect(_dsn_as(role, pw)) as st:
        assert st.has_trgm                                   # found the existing search objects
        await st.put(NAME, literate.read(DOC).graph)
        g = await st.get(NAME)
        assert g['http://example.org/lib/ada'].any_prop_value('schema:name') == 'Ada Lovelace'
        [hit] = await st.search(NAME, 'ada lovelac')
        assert hit.node_id == 'http://example.org/lib/ada'
        await st.drop(NAME)


async def test_data_only_role_gets_clear_error_when_schema_missing(app_role):
    role, pw, schema = app_role
    with pytest.raises(StoreError) as e:
        await connect(_dsn_as(role, pw, f'search_path={schema}'))  # an empty schema: nothing provisioned
    msg = str(e.value)
    assert 'missing: onya_meta, onya_graph' in msg
    assert 'may not create it' in msg and 'sql/examples/postgres-schema.sql' in msg


async def test_from_pool_without_ensure_opens_what_is_provisioned_and_creates_nothing(app_role):
    asyncpg = pytest.importorskip('asyncpg')
    from onya.store.postgres import PostgresStore
    role, pw, schema = app_role
    pool = await asyncpg.create_pool(_dsn_as(role, pw), min_size=1, max_size=2)
    try:
        async with await PostgresStore.from_pool(pool, ensure=False) as st:
            assert st.has_trgm                                   # detected, not created
            await st.put(NAME, literate.read(DOC).graph)
            await st.drop(NAME)
    finally:
        await pool.close()
    # and against an empty schema it says what is missing instead of creating it
    pool = await asyncpg.create_pool(_dsn_as(role, pw, f'search_path={schema}'), min_size=1, max_size=2)
    try:
        with pytest.raises(StoreError, match='missing: onya_meta, onya_graph'):
            await PostgresStore.from_pool(pool, ensure=False)
        assert await pool.fetchval("SELECT to_regclass('onya_meta')") is None
    finally:
        await pool.close()


# The schema-version-1 anonymous-row index, as 0.7.3 made it (#101)
V1_INDEX = ("CREATE UNIQUE INDEX onya_assertion_skeleton ON onya_assertion (graph_pk, skeleton_hash,"
            " COALESCE(interp, '')) WHERE ident_pk IS NULL")


async def test_a_version_1_store_is_upgraded_by_its_owner_and_refused_with_instructions_to_a_data_only_role(app_role):
    asyncpg = pytest.importorskip('asyncpg')
    from onya.store.exceptions import UnknownSchemaVersion
    from onya.store.postgres import PostgresStore
    role, pw, _ = app_role
    admin = await asyncpg.connect(PG_DSN)
    try:
        # Put the shared store back to version 1, holding some data
        async with await connect(PG_DSN) as st:
            await st.put(NAME, literate.read(DOC).graph)
        await admin.execute('DROP INDEX onya_assertion_anon')
        await admin.execute(V1_INDEX)
        await admin.execute("UPDATE onya_meta SET value = '1' WHERE key = 'schema_version'")

        with pytest.raises(UnknownSchemaVersion, match='Opening it once as a role that may change the schema'):
            await connect(_dsn_as(role, pw))
        pool = await asyncpg.create_pool(_dsn_as(role, pw), min_size=1, max_size=2)
        try:
            with pytest.raises(UnknownSchemaVersion, match='Upgrading a store'):
                await PostgresStore.from_pool(pool, ensure=False)
        finally:
            await pool.close()

        async with await connect(PG_DSN) as st:  # the owner upgrades it
            g = await st.get(NAME)
        assert g['http://example.org/lib/ada'].any_prop_value('schema:name') == 'Ada Lovelace'
        assert await admin.fetchval("SELECT value FROM onya_meta WHERE key = 'schema_version'") == '2'
        assert await admin.fetchval("SELECT to_regclass('onya_assertion_skeleton')") is None
        async with await connect(_dsn_as(role, pw)) as st:  # and now the data-only role opens it
            await st.drop(NAME)
    finally:
        async with await connect(PG_DSN):  # leave the shared store at the current version whatever happened
            pass
        await admin.close()
