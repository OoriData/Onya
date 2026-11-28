# -*- coding: utf-8 -*-
# test/test_util_local_name.py
'''`onya.util.local_name`: the one helper behind circum's and the CLI's display names.'''

import pytest

from onya.util import local_name


@pytest.mark.parametrize('iri, want', [
    ('http://e.o/vocab/name', 'name'),
    ('http://e.o/vocab#name', 'name'),
    ('http://e.o/vocab/name/', 'name'),  # a trailing separator is not a segment
    ('http://e.o/vocab/name#', 'name'),
    ('name', 'name'),
    ('', ''),
])
def test_local_name(iri, want):
    assert local_name(iri) == want
