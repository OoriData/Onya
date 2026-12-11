# test/test_partial.py
'''
The docheader `@partial` directive: a node the document doesn't describe in full. `write` lists every node
the graph doesn't declare, and `read` leaves those nodes as undeclared as they were (SPEC: Partial nodes).
'''

import io
import warnings

from onya.serial.literate import read, read_many, write
from onya.terms import ONYA_PARTIAL

HEAD = '''# @docheader

* @document: http://e.o/doc
* @nodebase: http://e.o/
* @schema: https://schema.org/
'''

FRIENDS = HEAD + '''
# A [Person]

* name: Ada
* knows -> B

# B [Person]

* name: Bee
* knows -> C

# C [Person]

* name: Cee
'''

NAME = 'https://schema.org/name'
COMMENT = '<!-- @partial: not described in full in this document -->'


def written(g, **kw):
    out = io.StringIO()
    write(g, out, nodebase='http://e.o/', schema='https://schema.org/', **kw)
    return out.getvalue()


def test_subgraph_edge_node_is_written_partial_and_read_back_undeclared():
    sub = read(FRIENDS).graph.subgraph(['http://e.o/A'], hops=1)
    text = written(sub)
    assert '* @partial -> C\n' in text
    assert f'# C  {COMMENT}\n' in text
    assert '@partial' not in text.split('# A')[1].split('# C')[0]  # A and B are declared: not listed
    back = read(text).graph
    assert back.dangling() == {'http://e.o/C'}
    assert not list(back['http://e.o/C'].getprop(ONYA_PARTIAL))  # a directive, not an assertion


def test_partial_comments_off_keeps_the_directive():
    text = written(read(FRIENDS).graph.subgraph(['http://e.o/A'], hops=1), partial_comments=False)
    assert '* @partial -> C\n' in text
    assert '<!--' not in text


def test_enriched_edge_node_stays_partial_across_round_trip():
    '''Facts added to a cut-off node in the copy don't make it declared there.'''
    sub = read(FRIENDS).graph.subgraph(['http://e.o/A'], hops=1)
    c = sub['http://e.o/C']
    c.types.add('https://schema.org/Person')
    c.add_property(NAME, 'Cee')
    text = written(sub)
    assert '* @partial -> C\n' in text
    assert f'# C [Person]  {COMMENT}\n' in text
    back = read(text).graph['http://e.o/C']
    assert back._stub and back.declared  # partial, though not dangling: it has facts
    assert [p.value for p in back.getprop(NAME)] == ['Cee']


def test_fully_declared_graph_is_written_as_before():
    text = io.StringIO()
    write(read(FRIENDS).graph, text)
    assert '@partial' not in text.getvalue() and '# @docheader' not in text.getvalue()


def test_listed_node_with_no_block_is_created_undeclared():
    g = read(HEAD + '* @partial -> Z\n').graph
    assert g.dangling() == {'http://e.o/Z'}


def test_partial_block_does_not_undeclare_a_node_already_declared():
    g = read(FRIENDS).graph
    read(HEAD + '* @partial -> C\n\n# C\n', g)
    assert g['http://e.o/C'].declared and not g['http://e.o/C']._stub


def test_read_many_declared_in_either_order(tmp_path):
    (tmp_path / 'full.onya').write_text(FRIENDS)
    (tmp_path / 'extract.onya').write_text(HEAD + '* @partial -> C\n\n# B\n\n* knows -> C\n\n# C [Person]\n')
    for order in (['full.onya', 'extract.onya'], ['extract.onya', 'full.onya']):
        g = read_many([tmp_path / f for f in order]).graph
        assert not g['http://e.o/C']._stub, order


def test_union_with_an_extract_keeps_the_full_description_declared():
    full = read(FRIENDS).graph
    extract = read(written(read(FRIENDS).graph.subgraph(['http://e.o/A'], hops=1))).graph
    full.union(extract)
    c = full['http://e.o/C']
    assert not c._stub and not list(c.getprop(ONYA_PARTIAL))
    assert [p.value for p in c.getprop(NAME)] == ['Cee']


def test_no_empty_block_warning_for_a_partial_node():
    text = written(read(FRIENDS).graph.subgraph(['http://e.o/A'], hops=1))
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        read(text)
