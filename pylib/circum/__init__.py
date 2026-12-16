# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.circum
'''
Circumstances: the data that surrounds the things a knowledge graph is about, kept in tables.

A graph is the place for what a thing *is*; what is true of it this quarter, in volume, belongs in a
relational table. `onya.circum` projects a graph into such tables, and reads them back at the edge of
a graph. The tables are derived from the graph and can be rebuilt from it; the graph stays the source
of truth. See `doc/design-circum.md`.

    p = from_shapes(g, 'https://example.org/Person')    # columns from the class's @Property shapes
    print(ddl(p))                                       # CREATE TABLE ...
    report = await materialize('sqlite:circ.db', p, g)  # create, then insert / update / delete rows
    print(report)                                       # 5 inserted, 0 updated, 0 unchanged, ...

A projection can be written by hand (`Projection([Table(...)])`), but is normally derived from the
shape layer (`onya.shape`). Every `materialize` records the content digest of the graph it projected
(`onya.digest`) in `onya_circum_runs`, so "which graph version produced these tables" is a lookup.

The write side: `projection` (the tables), `sql` (their DDL), `extract` (their rows from a graph), `backends`
and `load` (`materialize`). The read side: `sidecar` (`augment`, `strip`, `emit`) and `tables` (resolvers and
writers for the projected tables). Import from `onya.circum`; the submodules are its layout, not its API.
'''

from onya.circum.sql import ddl, statements
from onya.circum.load import RUNS_TABLE, Report, last_run, materialize
from onya.circum.projection import (
    TYPES, UPDATED, CircumError, Column, Projection, Table, check_names, from_shapes, single_valued,
)
from onya.circum.extract import rows
from onya.circum.sidecar import (
    CircumAccessDenied, CircumDerivedError, CircumProperty, Context, Declarations, Edge, EmitReport, Node, Registry,
    Sidecar, Text, asked, augment, catalog, check_persistable, declarations, derived, emit, is_view, strip,
    view_findings,
)
from onya.circum.tables import table_resolvers, table_writers

__all__ = [
    'RUNS_TABLE', 'TYPES', 'UPDATED',
    'CircumAccessDenied', 'CircumDerivedError', 'CircumError', 'CircumProperty', 'Column', 'Context', 'Declarations',
    'Edge', 'EmitReport', 'Node', 'Projection', 'Registry', 'Report', 'Sidecar', 'Table', 'Text',
    'asked', 'augment', 'catalog', 'check_names', 'check_persistable', 'ddl', 'declarations', 'derived', 'emit',
    'from_shapes', 'is_view', 'last_run', 'materialize', 'rows', 'single_valued', 'statements', 'strip',
    'table_resolvers', 'table_writers', 'view_findings',
]
