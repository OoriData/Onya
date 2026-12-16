# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# test/test_circum_package.py
'''
`onya.circum` is a package (#99): every public name the single module exported is still importable from it.
'''

import onya.circum

# The public names of onya.circum before the split (0.7.4)
NAMES = '''
    RUNS_TABLE TYPES UPDATED
    CircumAccessDenied CircumDerivedError CircumError CircumProperty Column Context Declarations Edge EmitReport Node
    Projection Registry Report Sidecar Table Text
    asked augment catalog check_names check_persistable ddl declarations derived emit from_shapes is_view last_run
    materialize rows single_valued statements strip table_resolvers table_writers view_findings
'''.split()


def test_public_names():
    assert sorted(onya.circum.__all__) == sorted(NAMES)
    missing = [n for n in NAMES if not hasattr(onya.circum, n)]
    assert not missing


def test_names_are_the_functions_not_submodules():
    # `ddl`, `rows` and `materialize` are functions; no submodule takes their place on the package
    assert all(callable(getattr(onya.circum, n)) for n in ('ddl', 'rows', 'materialize'))
