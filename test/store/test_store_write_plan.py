# -*- coding: utf-8 -*-
# test/store/test_store_write_plan.py
'''
`_relational.plan_assertions`: the write-path merge decided in memory, which PostgresStore then writes in a fixed
number of round trips. Pure, no database: the stored rows are given as the `anon` / `named` lookups.

    pytest -s test/store/test_store_write_plan.py
'''

import pytest

from onya.graph import GraphMergeError
from onya.store._relational import iter_records, plan_assertions
from onya.terms import ONYA_INTERP
from store_helpers import DOCHEADER, parse

A = 'http://e.o/a'
NUMBER, INTEGER = str(ONYA_INTERP('number')), str(ONYA_INTERP('integer'))


def plan(body: str, anon=None, named=None):
    '''Plan `body` (one node, `a`) against the given stored rows. Returns (plan, records, ident).'''
    recs = iter_records(parse(DOCHEADER + body)[A])
    ids = [A] + [i for r in recs for i in (r.target_id, r.explicit_id) if i is not None]
    ident = {i: n for n, i in enumerate(dict.fromkeys(ids), start=1)}
    p = plan_assertions([(A, recs)], {A: 1}, {A: ident[A]}, ident, anon or {}, named or {})
    return p, recs, ident


def test_a_fresh_node_plans_every_row_parent_first():
    p, recs, ident = plan('# a\n* name: Ada\n  * note: x\n* knows -> b\n  * since: 2020\n')
    rows = {(r.rec.label.rsplit('/', 1)[-1]): r for r in p.rows}
    assert [r.rec for r in p.rows] == recs and not p.interp_updates
    assert rows['note'].origin_assertion == rows['name'].key < 0  # under a row this plan inserts
    assert rows['name'].origin_node == 1 and rows['note'].origin_node is None
    assert rows['knows'].edge_source == ident[A] and rows['knows'].target_ident == ident['http://e.o/b']
    assert rows['since'].edge_source is None  # only node-level edges get a hop row


def test_an_occurrence_with_an_interp_is_planned_before_a_contract_free_one_which_merges_into_it():
    p, recs, _ = plan('# a\n* age: 36\n* age: 36\n  * @as: number\n')
    assert [r.interp for r in recs] == [NUMBER, None]
    assert [(r.rec.value, r.interp) for r in p.rows] == [('36', NUMBER)] and not p.interp_updates


def test_a_stored_row_without_an_interp_adopts_the_incoming_one():
    body = '# a\n* age: 36\n  * @as: number\n'
    (rec,) = iter_records(parse(DOCHEADER + body)[A])
    p, _, _ = plan(body, anon={(None, rec.skeleton): [(100, None)]})
    assert not p.rows and p.interp_updates == {100: NUMBER}


def test_a_contract_free_occurrence_among_two_contracts_is_dropped_with_everything_under_it():
    body = '# a\n* age: 36\n  * note: under it\n'
    rec = iter_records(parse(DOCHEADER + body)[A])[0]
    p, _, _ = plan(body, anon={(None, rec.skeleton): [(100, NUMBER), (101, INTEGER)]})
    assert not p.rows and not p.interp_updates


def test_a_stored_row_without_an_interp_meeting_two_contracts_is_deleted_and_both_inserted():
    body = '# a\n* age: 36\n  * @as: number\n* age: 36\n  * @as: integer\n* age: 36\n'
    rec = iter_records(parse(DOCHEADER + body)[A])[0]
    p, _, _ = plan(body, anon={(None, rec.skeleton): [(100, None)]})
    assert p.deletes == [100] and not p.interp_updates
    assert sorted(r.interp for r in p.rows) == sorted([NUMBER, INTEGER])  # the contract-free one is dropped


def test_a_stored_row_under_another_parent_is_not_matched():
    body = '# a\n* age: 36\n  * note: x\n'
    note = iter_records(parse(DOCHEADER + body)[A])[1]
    p, _, _ = plan(body, anon={(999, note.skeleton): [(100, None)]})  # the same note, under some other row
    assert [r.rec.label.rsplit('/', 1)[-1] for r in p.rows] == ['age', 'note']


def test_children_of_a_merged_row_go_under_the_stored_row():
    body = '# a\n* age: 36\n  * note: new\n'
    rec = iter_records(parse(DOCHEADER + body)[A])[0]
    p, _, _ = plan(body, anon={(None, rec.skeleton): [(100, None)]})
    (note,) = p.rows
    assert note.origin_assertion == 100 and note.origin_node is None


def test_an_identified_row_is_matched_on_its_id():
    body = '# a\n* knows -> b [=k1]\n'
    (rec,) = iter_records(parse(DOCHEADER + body)[A])
    _, _, ident = plan(body)
    k1 = ident['http://e.o/k1']
    p, _, _ = plan(body, named={k1: (100, rec.skeleton, None)})
    assert not p.rows and not p.interp_updates
    with pytest.raises(GraphMergeError, match='stored skeleton differing'):
        plan(body, named={k1: (100, b'some other skeleton', None)})


def test_an_identified_row_adopts_an_interp_and_refuses_a_different_one():
    body = '# a\n* age: 36 [=a1]\n  * @as: number\n'
    (rec,) = iter_records(parse(DOCHEADER + body)[A])
    a1 = plan(body)[2]['http://e.o/a1']
    p, _, _ = plan(body, named={a1: (100, rec.skeleton, None)})
    assert p.interp_updates == {100: NUMBER}
    with pytest.raises(GraphMergeError, match='differing interpretation'):
        plan(body, named={a1: (100, rec.skeleton, INTEGER)})
