# -*- coding: utf-8 -*-
# test/test_shape_constraint.py
'''
Qualified cardinality (`@Constraint`, #102): how many of a property's values must match a `@where`.

    pytest -s test/test_shape_constraint.py
'''

from onya.graph import graph
from onya.serial.literate import read
from onya.shape import load_shapes, validate

HEAD = '''# @docheader
* @document: http://e.o/doc
* @nodebase: http://e.o/
* @schema: http://e.o/
'''

SHAPES = '''
# Book [@Class]
# Person [@Class]

# contributor [@Property]
* @appliesTo -> Book
* @range -> Person
* @qualifier: role

# memberOf [@Property]
* @appliesTo -> Person

# book-has-an-author [@Constraint]
* @on -> contributor
* @where:
  * role: author
* @cardinality: 1..*

# staff [@Constraint]
* @on -> memberOf
* @where -> acme-press
* @cardinality: 1
* @severity: warning
'''


def check(data, shapes=SHAPES):
    g = graph()
    read(HEAD + shapes + data, g)
    return validate(g)


def kinds(report):
    return sorted((f.kind, str(f.node).rsplit('/', 1)[-1], f.severity) for f in report.findings)


def test_an_illustrator_does_not_satisfy_the_author_constraint():
    report = check('''
# b1 [Book]
* contributor -> ann
  * role: illustrator

# ann [Person]
* memberOf -> acme-press

# acme-press [Org]
''')
    assert kinds(report) == [('cardinality', 'b1', 'error')]
    f = report.findings[0]
    assert 'has 0 matching http://e.o/book-has-an-author, declared 1..*' in f.detail
    assert str(f.label) == 'http://e.o/contributor'


def test_an_author_among_others_satisfies_it():
    assert not check('''
# b1 [Book]
* contributor -> ann
  * role: illustrator
* contributor -> bo
  * role: author

# ann [Person]
* memberOf -> acme-press
# bo [Person]
* memberOf -> acme-press
# acme-press [Org]
''').findings


def test_a_book_with_no_contributor_at_all_is_a_finding():
    assert kinds(check('\n# b1 [Book]\n')) == [('cardinality', 'b1', 'error')]


def test_edge_target_and_severity():
    report = check('''
# ann [Person]
* memberOf -> other-press

# bo [Person]
* memberOf -> acme-press
* memberOf -> other-press

# cy [Person]

# acme-press [Org]
# other-press [Org]
''')
    assert kinds(report) == [('cardinality', 'ann', 'warning'), ('cardinality', 'cy', 'warning')]


def test_maximum_counts_only_matches():
    shapes = SHAPES + '''
# one-editor [@Constraint]
* @on -> contributor
* @where:
  * role: editor
* @cardinality: 0..1
'''
    report = check('''
# b1 [Book]
* contributor -> ann
  * role: author
* contributor -> bo
  * role: editor
* contributor -> cy
  * role: editor

# ann [Person]
* memberOf -> acme-press
# bo [Person]
* memberOf -> acme-press
# cy [Person]
* memberOf -> acme-press
# acme-press [Org]
''', shapes)
    assert kinds(report) == [('cardinality', 'b1', 'error')]
    assert 'has 2 matching http://e.o/one-editor, declared 0..1' in report.findings[0].detail


def test_every_condition_must_hold():
    shapes = SHAPES + '''
# lead-author [@Constraint]
* @on -> contributor
* @where:
  * role: author
  * lead: true
* @cardinality: 1
'''
    report = check('''
# b1 [Book]
* contributor -> ann
  * role: author

# ann [Person]
* memberOf -> acme-press
# acme-press [Org]
''', shapes)
    assert [f.detail for f in report.findings] == ['has 0 matching http://e.o/lead-author, declared 1']


def test_constraint_nodes_are_declarations_not_data():
    sh = load_shapes(_parsed(SHAPES))
    assert set(sh.constraints) == {'http://e.o/book-has-an-author', 'http://e.o/staff'}
    c = sh.constraints['http://e.o/book-has-an-author']
    assert (c.on, c.cardinality, c.target, c.severity) == ('http://e.o/contributor', (1, None), None, 'error')
    assert c.conditions == {('http://e.o/role', False, 'author')}
    assert sh.constraints['http://e.o/staff'].target == 'http://e.o/acme-press'
    # No unknown_reserved_term for @Constraint / @on / @where, and the declarations themselves aren't checked
    assert not check('').findings


def _parsed(text):
    g = graph()
    read(HEAD + text, g)
    return g


def test_malformed_constraints_are_bad_shapes():
    bad = '''
# Book [@Class]
# loose [@Property]
# contributor [@Property]
* @appliesTo -> Book

# no-on [@Constraint]
* @where -> x
* @cardinality: 1

# undeclared [@Constraint]
* @on -> nothing
* @where -> x
* @cardinality: 1

# no-applies [@Constraint]
* @on -> loose
* @where -> x
* @cardinality: 1

# no-card [@Constraint]
* @on -> contributor
* @where -> x

# bad-card [@Constraint]
* @on -> contributor
* @where -> x
* @cardinality: lots

# no-where [@Constraint]
* @on -> contributor
* @cardinality: 1

# literal-where [@Constraint]
* @on -> contributor
* @where: author
* @cardinality: 1

# empty-where [@Constraint]
* @on -> contributor
* @where:
* @cardinality: 1
'''
    sh = load_shapes(_parsed(bad))
    assert not sh.constraints
    found = sorted((str(f.node).rsplit('/', 1)[-1], str(f.label).rsplit('/', 1)[-1]) for f in sh.problems)
    assert found == [('bad-card', 'cardinality'), ('empty-where', 'where'), ('literal-where', 'where'),
                     ('no-applies', 'on'), ('no-card', 'cardinality'), ('no-on', 'on'), ('no-where', 'where'),
                     ('undeclared', 'on')]
    assert all(f.kind == 'bad_shape' and f.severity == 'error' for f in sh.problems)


def test_fragment_against_a_base():
    base = _parsed(SHAPES + '''
# b1 [Book]
* contributor -> ann
  * role: author

# ann [Person]
* memberOf -> acme-press
# acme-press [Org]
''')
    frag = graph()
    read(HEAD + '''
# b2 [Book]
* contributor -> ann
  * role: illustrator
''', frag)
    report = validate(frag, against=base)
    assert kinds(report) == [('cardinality', 'b2', 'error')]
    ok = graph()
    read(HEAD + '''
# b1 [Book]
* contributor -> ann
  * role: illustrator
''', ok)
    assert not validate(ok, against=base).findings  # the base's author still counts
