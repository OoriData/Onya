# -*- coding: utf-8 -*-
# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# test/test_deep_nesting.py
'''
Nesting deeper than the interpreter's recursion limit: every walker over nested assertions is iterative (#96).

    pytest -s test/test_deep_nesting.py
'''

import io
import sys

import pytest

from onya import digest, interp, ordering, redact, shape, terms
from onya.graph import graph
from onya.serial.literate import read, write
from onya.store import connect

DEPTH = sys.getrecursionlimit() + 200  # the old recursive walkers failed near 500
NB = 'http://e.o/'


def deep_doc() -> str:
    lines = ['# @docheader', f'* @document: {NB}doc', f'* @nodebase: {NB}', '', '# b [T]', '', '# a [T]']
    lines += ['  ' * i + f'* p{i}: v{i}' for i in range(DEPTH)]
    lines.append('  ' * DEPTH + '* rel -> b')  # an edge at the bottom
    return '\n'.join(lines) + '\n'


@pytest.fixture(scope='module')
def g():
    return read(deep_doc()).graph


def depth(container) -> int:
    d = 0
    while kids := [*container.properties, *container.edges]:
        (container,) = kids
        d += 1
    return d


def test_write_then_read_keeps_every_level(g):
    out = io.StringIO()
    write(g, out)
    back = read(out.getvalue()).graph
    assert depth(back[NB + 'a']) == DEPTH + 1
    assert digest.digest(back) == digest.digest(g)


@pytest.mark.parametrize('op', ['copy', 'merge', 'union', 'subgraph'])
def test_copies_keep_every_level(g, op):
    out = {'copy': lambda: g.copy(), 'merge': lambda: g.copy().merge(), 'union': lambda: graph().union(g.copy()),
           'subgraph': lambda: g.subgraph({NB + 'a'})}[op]()
    assert depth(out[NB + 'a']) == DEPTH + 1


def test_walkers_reach_the_bottom(g):
    assert len(list(g.select(deep=True))) == DEPTH + 1
    assert len(list(g._iter_assertions())) == DEPTH + 1
    assert ordering.resolve(g.copy()) == 0
    assert interp.validate(g).ok and not interp.unknown_interps(g) and not terms.unknown_reserved_terms(g)
    assert not shape.validate(g, g).errors
    assert len(shape.inventory(g, g).nested_labels) == DEPTH  # p1 .. p{DEPTH-1} and rel, each undeclared
    assert depth(redact.redact(g, 'viewer', lambda viewer, level: True)[NB + 'a']) == DEPTH + 1


@pytest.mark.parametrize('url', ['sqlite:{d}/g.db', 'file:{d}/fs'])
async def test_a_store_round_trips_it(g, tmp_path, url):
    async with await connect(url.format(d=tmp_path)) as st:
        await st.put(NB + 'doc', g.copy(), merge=False)
        await st.put(NB + 'doc', g.copy())  # merge path: same content, nothing added
        back = await st.get(NB + 'doc')
    assert depth(back[NB + 'a']) == DEPTH + 1
    assert digest.digest(back) == digest.digest(g)
