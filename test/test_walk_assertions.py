# -*- coding: utf-8 -*-
# test/test_walk_assertions.py
'''
`onya.graph.walk_assertions`, `is_edge` and `assertion_value`: the one walk over nested assertions, and the two
questions every walker asks of what it meets (#98).

    pytest -s test/test_walk_assertions.py
'''

import sys

import pytest

from onya.graph import assertion_value, graph, is_edge, walk_assertions
from onya.serial import literate

DOC = '''# @docheader
* @nodebase: http://e.o/
* @schema: https://schema.org/

# a
* name: Ada
  * note: first
    * source -> s
* knows -> b
  * since: 2020

# b
* name: Bunmi
'''


def short(a) -> str:
    return str(a.label).rsplit('/', 1)[-1]


@pytest.fixture
def a():
    return literate.read(DOC).graph['http://e.o/a']


def test_pre_order_puts_each_assertion_before_its_nested_ones_and_properties_before_edges(a):
    assert [short(x) for x in walk_assertions(a)] == ['name', 'note', 'source', 'knows', 'since']


def test_post_order_puts_each_assertion_after_its_nested_ones(a):
    assert [short(x) for x in walk_assertions(a, order='post')] == ['source', 'note', 'name', 'since', 'knows']


@pytest.mark.parametrize('order', ['pre', 'post'])
def test_with_parent_gives_the_container_for_its_own_assertions(a, order):
    pairs = {short(x): p for p, x in walk_assertions(a, order=order, with_parent=True)}
    assert pairs['name'] is a and pairs['knows'] is a
    assert short(pairs['note']) == 'name' and short(pairs['source']) == 'note' and short(pairs['since']) == 'knows'


def test_starting_from_an_assertion_walks_only_what_is_nested_under_it(a):
    (name,) = a.getprop('https://schema.org/name')
    assert [short(x) for x in walk_assertions(name)] == ['note', 'source']


def test_a_caller_may_remove_what_it_is_given(a):
    seen = []
    for x in walk_assertions(a):
        seen.append(short(x))
        if short(x) == 'name':
            a.remove_property(x)  # each level is a snapshot, so the walk goes on, under it too
    assert seen == ['name', 'note', 'source', 'knows', 'since'] and not list(a.getprop('https://schema.org/name'))


def test_an_unknown_order_is_refused(a):
    with pytest.raises(ValueError, match="'pre' or 'post'"):
        list(walk_assertions(a, order='level'))


@pytest.mark.parametrize('order', ['pre', 'post'])
def test_depth_is_not_bounded_by_the_recursion_limit(order):
    depth = sys.getrecursionlimit() + 200
    g = graph()
    c = g.node('http://e.o/deep')
    for i in range(depth):
        c = c.add_property('https://schema.org/p', str(i))
    values = [x.value for x in walk_assertions(g['http://e.o/deep'], order=order)]
    assert values == [str(i) for i in (range(depth) if order == 'pre' else reversed(range(depth)))]


def test_is_edge_and_assertion_value(a):
    (name,) = a.getprop('https://schema.org/name')
    (knows,) = a.getedge('https://schema.org/knows')
    assert not is_edge(name) and assertion_value(name) == 'Ada'
    assert is_edge(knows) and assertion_value(knows) == 'http://e.o/b'
    knows.target = None  # an edge not yet bound to a target
    assert assertion_value(knows) is None
