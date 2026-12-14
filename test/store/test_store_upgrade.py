# -*- coding: utf-8 -*-
# test/store/test_store_upgrade.py
'''
Opening a store an older onya made upgrades its schema. Version 1 -> 2 (#101): the anonymous-row unique index is
per parent row, not per graph. (PostgreSQL, and a role that may not upgrade: test_store_pg_privileges.py.)

    pytest -s test/store/test_store_upgrade.py
'''

import sqlite3

from onya.store import connect
from store_helpers import DOCHEADER, NAME, canon, parse, reference

V1_INDEX = ("CREATE UNIQUE INDEX onya_assertion_skeleton ON onya_assertion (graph_pk, skeleton_hash,"
            " COALESCE(interp, '')) WHERE ident_pk IS NULL")
A = DOCHEADER + '\n# Chuks\n\n* age: 28\n  * @as: number\n  * note: x\n'
B = DOCHEADER + '\n# Chuks\n\n* age: 28\n  * @as: text\n  * note: x\n'


def _indexes(path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


async def test_opening_a_version_1_sqlite_store_upgrades_it(tmp_path):
    path = f'{tmp_path}/v1.db'
    async with await connect(f'sqlite:{path}') as st:
        await st.put(NAME, parse(A))
    conn = sqlite3.connect(path)  # as 0.7.3 left it
    conn.execute('DROP INDEX onya_assertion_anon')
    conn.execute(V1_INDEX)
    conn.execute("UPDATE onya_meta SET value = '1' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    async with await connect(f'sqlite:{path}') as st:
        await st.put(NAME, parse(B))  # under version 1's index, B's note collided with A's
        assert canon(await st.get(NAME)) == canon(reference(A, B))
    assert 'onya_assertion_anon' in _indexes(path) and 'onya_assertion_skeleton' not in _indexes(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM onya_meta WHERE key = 'schema_version'").fetchone() == ('2',)
