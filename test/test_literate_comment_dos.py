# -*- coding: utf-8 -*-
# test/test_literate_comment_dos.py
'''
The HTML-comment handling in the Onya Literate parser is linear in the length of a line. The regexes it replaced
rescanned to the end of the line from every `<!--`, so a line of unclosed comment openers took quadratic time: a hang
on untrusted input. Each helper is also checked against the regex it replaced, which stays here as the reference.
'''

import re
import time

from hypothesis import given, strategies as st

from onya.graph import graph
from onya.serial import _literate_parse as lp
from onya.serial.literate import read

_OLD_TRAILING = re.compile(r'(?:\s*<!--.*?-->)+\s*$', re.DOTALL)
_OLD_SPAN = re.compile(r'(<!--.*?-->)', re.DOTALL)

# an alphabet that makes comment openers, closers, near-misses (`<!-->`, `<!--->`) and whitespace common
PIECES = st.sampled_from(['<!--', '-->', '<!', '--', '->', '>', '<', '!', '-', ' ', '\t', '\n', 'x', 'ab'])
TEXT = st.lists(PIECES, max_size=14).map(''.join)


@given(TEXT)
def test_trailing_comments_match_the_regex_they_replaced(value):
    assert lp._strip_trailing_comments(value) == _OLD_TRAILING.sub('', value)


@given(TEXT)
def test_comment_spans_match_the_regex_they_replaced(line):
    assert list(lp._comment_spans(line)) == [m.span() for m in _OLD_SPAN.finditer(line)]


def test_known_shapes():
    f = lp._strip_trailing_comments
    assert f('x <!-- a --> <!-- b -->  ') == 'x'
    assert f('x <!-- a --> y <!-- b -->') == 'x'  # the old regex took the text between two comments along
    assert f('x <!-->') == 'x <!-->' and f('x <!--->') == 'x <!--->'  # no room for both the opener and the closer
    assert f('x <!-- never closed') == 'x <!-- never closed'
    assert lp._outside_comments('a <!-- --> b') == 'a ' + ' ' * 8 + ' b'
    assert lp._fix_arrows('a ➡ b <!-- ➡ and --> ➡ c') == 'a -> b <!-- ➡ and --> -> c'


def _took(fn, n):
    start = time.perf_counter()
    fn(n)
    return time.perf_counter() - start


def test_a_line_of_unclosed_comment_openers_is_not_quadratic():
    n = 200_000  # the old regex needed minutes for this; the linear scan, a few milliseconds
    line = 'x ' + '<!-- ' * n
    assert _took(lambda _: lp._strip_trailing_comments(line), n) < 2
    assert _took(lambda _: lp._outside_comments(line), n) < 2
    assert _took(lambda _: lp._fix_arrows(line), n) < 2


def test_such_a_line_parses_in_reasonable_time():
    head = '# @docheader\n* @nodebase: http://e.o/\n* @schema: http://e.o/\n\n# a [T]\n'
    text = head + '* p: x ' + '<!-- ' * 100_000 + '\n'
    assert _took(lambda _: read(text, graph()), 0) < 5
