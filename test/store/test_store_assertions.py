# -*- coding: utf-8 -*-
# test/store/test_store_assertions.py
'''
Behavioral tests for the ``AssertionStore`` capability (fine-grained access without
materializing the whole graph). Runs against every backend from the ``store`` fixture that
offers the capability — SQLite always, PostgreSQL when ``ONYA_TEST_PG_DSN`` is set; the
filesystem backend is skipped (it is not an ``AssertionStore``).

    pytest -s test/store/test_store_assertions.py
'''

import io

import pytest

from onya.serial.literate import read, write
from onya.store import AssertionStore
from onya.terms import ONYA_CONFIDENCE_REL
from store_helpers import DOCHEADER, NAME, parse


FRIENDS = DOCHEADER + '''
# A [Person]

* name: Ada
* knows -> B

# B [Person]

* name: Bee
* knows -> C

# C [Person]

* name: Cee
'''

KNOWS = 'https://schema.org/knows'
NAME_P = 'https://schema.org/name'


@pytest.fixture(autouse=True)
def _require_assertion_store(store):
    if not isinstance(store, AssertionStore):
        pytest.skip('backend does not offer the AssertionStore capability')


async def test_match_by_origin(store):
    await store.put(NAME, parse(FRIENDS))
    rows = [(str(o), str(r), str(t)) async for o, r, t, ann in store.match(NAME, 'http://e.o/A')]
    assert (str('http://e.o/A'), NAME_P, 'Ada') in rows
    assert (str('http://e.o/A'), KNOWS, 'http://e.o/B') in rows


async def test_match_by_origin_and_label(store):
    await store.put(NAME, parse(FRIENDS))
    rows = [t async for o, r, t, ann in store.match(NAME, 'http://e.o/A', KNOWS)]
    assert [str(t) for t in rows] == ['http://e.o/B']


async def test_match_unknown_graph_is_empty(store):
    rows = [r async for r in store.match('http://e.o/nope', 'http://e.o/A')]
    assert rows == []


async def test_subgraph_bounded_expansion(store):
    await store.put(NAME, parse(FRIENDS))
    one = await store.subgraph(NAME, {'http://e.o/A'}, hops=1)
    # A fully described; B reached; C only as a dangling bare target of B's edge
    assert 'http://e.o/A' in one.nodes and 'http://e.o/B' in one.nodes
    assert list(one['http://e.o/A'].traverse(KNOWS))
    # A's own name survives; C carries no assertions at 1 hop (dangling)
    assert {p.value for p in one['http://e.o/A'].getprop(NAME_P)} == {'Ada'}
    assert not list(one['http://e.o/C'].getprop(NAME_P))


async def test_subgraph_edge_nodes_are_undeclared_and_written_partial(store):
    '''A store subgraph's cut-off neighbor is undeclared, as in graph.subgraph, so write lists it @partial.'''
    await store.put(NAME, parse(FRIENDS))
    one = await store.subgraph(NAME, {'http://e.o/A'}, hops=1)
    assert one.dangling() == {'http://e.o/C'}
    out = io.StringIO()
    write(one, out, nodebase='http://e.o/')
    assert '* @partial -> C\n' in out.getvalue()
    assert read(out.getvalue()).graph.dangling() == {'http://e.o/C'}


async def test_match_where_reaches_confidence_nested_under_method(store):
    '''
    Regression test: `@confidence` nests under `@method` per SPEC (#36), two levels below the
    matched assertion -- not a direct child. A direct-children-only `where=` search would
    silently find nothing here, even against data tagged exactly the recommended way.
    '''
    doc = DOCHEADER + '''
# Filing [Thing]

* value: "100"
    * @method -> XbrlTag
        * @confidence: 0.95
* value: "200"
    * @method -> NerTag
        * @confidence: 0.5
'''
    await store.put(NAME, parse(doc))
    high = [t async for o, r, t, ann in
           store.match(NAME, label='https://schema.org/value',
                       where=(ONYA_CONFIDENCE_REL, '>', 0.8))]
    assert high == ['100']



async def test_match_keeps_each_rows_annotations_and_where_apart(store):
    '''Each row's annotations, and what its `where=` looks at, are its own, however many rows match.'''
    doc = DOCHEADER + '''
# Filing [Thing]

* value: "100"
    * unit: USD
    * @method -> XbrlTag
        * @confidence: 0.95
* value: "200"
    * unit: EUR
    * @method -> NerTag
        * @confidence: 0.5
* value: "300"
    * unit: GBP
* value: "400"
    * @method -> XbrlTag
        * @confidence: 0.9
'''
    await store.put(NAME, parse(doc))
    unit = 'https://schema.org/unit'
    rows = {t: ann.get(unit) async for o, r, t, ann in store.match(NAME, label='https://schema.org/value')}
    assert rows == {'100': 'USD', '200': 'EUR', '300': 'GBP', '400': None}
    high = {t: ann.get(unit) async for o, r, t, ann in
            store.match(NAME, label='https://schema.org/value', where=(ONYA_CONFIDENCE_REL, '>', 0.8))}
    assert high == {'100': 'USD', '400': None}

async def test_add_and_remove_roundtrip(store):
    await store.put(NAME, parse(DOCHEADER + '\n# A [Person]\n\n* name: Ada\n'))
    await store.add(NAME, 'http://e.o/A', 'https://schema.org/age', '40', kind='P')
    got = [str(t) async for o, r, t, ann in store.match(NAME, 'http://e.o/A', 'https://schema.org/age')]
    assert got == ['40']
    await store.remove(NAME, 'http://e.o/A', 'https://schema.org/age', '40', kind='P')
    got2 = [str(t) async for o, r, t, ann in store.match(NAME, 'http://e.o/A', 'https://schema.org/age')]
    assert got2 == []
