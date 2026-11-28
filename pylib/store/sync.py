# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.store.sync
'''
Minimal synchronous facade over the async store protocol, for scripts and REPL use.

This is a convenience only — not a second protocol and not backend-specific. Every call runs
the underlying coroutine on one ``asyncio.Runner`` (one event loop) that lives as long as the
store, and the ``connect`` context manager drives the store's async lifecycle on it. One loop
matters for backends whose resources are bound to a loop: an asyncpg pool is, so a loop per call
(``asyncio.run`` each time) broke ``postgresql:`` on its second call. Calls are blocking and
serial; for concurrency use the async API.

    from onya.store.sync import connect

    with connect('sqlite:app.db') as store:
        store.put('http://example.org/g', my_graph)
        g = store.get('http://example.org/g')
'''

import asyncio
from contextlib import contextmanager

from amara.iri import I

from onya.graph import graph
from onya.store import AssertionStore, OverlayReadStore, SearchStore, VersionedStore, connect as _async_connect


class SyncStore:
    '''
    Blocking wrapper around an already-open async store. Mirrors ``GraphStore`` with plain
    (non-``async``) methods; every streamed/generator call (``names``, ``match``,
    ``match_across``) returns a materialized list rather than an iterator.

    ``AssertionStore``/``OverlayReadStore``/``SearchStore`` methods are wired in only when the wrapped store
    actually satisfies that capability — mirroring the async layer's own "capabilities over
    inheritance" stance rather than raising ``NotImplementedError`` for absent ones. This
    means ``isinstance(sync_store, AssertionStore)`` (etc.) reports the same capability the
    async store itself has: the check is attribute presence (`typing.runtime_checkable`), and
    these methods are bound as instance attributes in ``__init__``, present only when earned.

    All calls run on one event loop, ``runner``'s (default: a new ``asyncio.Runner`` the facade owns and
    ``close()`` releases; use the facade as a context manager to do that). A store opened in some other loop
    can't be used here if its resources are bound to that loop: open it with ``connect`` below.
    '''
    def __init__(self, store, runner: asyncio.Runner | None = None):
        self._store = store
        self._owns_runner = runner is None
        self._runner = asyncio.Runner() if runner is None else runner
        if isinstance(store, AssertionStore):
            self.match = self._match
            self.subgraph = self._subgraph
            self.add = self._add
            self.remove = self._remove
        if isinstance(store, OverlayReadStore):
            self.union = self._union
            self.match_across = self._match_across
            self.subgraph_across = self._subgraph_across
            self.overlay = self._overlay
        if isinstance(store, SearchStore):
            self.search = self._search
            self.nodes_by_type = self._nodes_by_type
        if isinstance(store, VersionedStore):
            self.version = self._version
            self.versions = self._versions

    def _run(self, coro):
        return self._runner.run(coro)

    def close(self) -> None:
        '''Release the event loop, if the facade made it (the wrapped store is not closed).'''
        if self._owns_runner:
            self._runner.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- GraphStore -----------------------------------------------------------------

    def put(self, name: I | str, g: graph, *, merge: bool = True) -> None:
        self._run(self._store.put(name, g, merge=merge))

    def get(self, name: I | str) -> graph:
        return self._run(self._store.get(name))

    def drop(self, name: I | str) -> None:
        self._run(self._store.drop(name))

    def names(self) -> list:
        async def _collect():
            return [n async for n in self._store.names()]
        return self._run(_collect())

    # --- AssertionStore (bound in __init__ only when the store offers it) -----------

    def _match(self, name: I | str, origin: I | str | None = None, label: I | str | None = None,
               where=None, *, target: I | str | None = None) -> list:
        async def _collect():
            return [r async for r in self._store.match(name, origin, label, where, target=target)]
        return self._run(_collect())

    def _subgraph(self, name: I | str, roots: set[I | str], hops: int = 1) -> graph:
        return self._run(self._store.subgraph(name, roots, hops))

    def _add(self, name: I | str, origin: I | str, label: I | str, target_or_value,
             *, kind: str, interp: I | str | None = None, id_: I | str | None = None) -> None:
        self._run(self._store.add(name, origin, label, target_or_value,
                                    kind=kind, interp=interp, id_=id_))

    def _remove(self, name: I | str, origin: I | str, label: I | str, target_or_value,
               *, kind: str) -> None:
        self._run(self._store.remove(name, origin, label, target_or_value, kind=kind))

    # --- OverlayReadStore (bound in __init__ only when the store offers it) ---------

    def _union(self, names) -> graph:
        return self._run(self._store.union(names))

    def _match_across(self, names, origin: I | str | None = None, label: I | str | None = None,
                      where=None) -> list:
        async def _collect():
            return [r async for r in self._store.match_across(names, origin, label, where)]
        return self._run(_collect())

    def _subgraph_across(self, names, roots: set[I | str], hops: int = 1) -> graph:
        return self._run(self._store.subgraph_across(names, roots, hops))

    def _overlay(self, names, *, single_cardinality=frozenset(), key=None,
                precedence=None, prefer_confidence: bool = False):
        return self._run(self._store.overlay(
            names, single_cardinality=single_cardinality, key=key,
            precedence=precedence, prefer_confidence=prefer_confidence))

    # --- SearchStore (bound in __init__ only when the store offers it) --------------

    def _search(self, name: I | str, query: str, **kwargs) -> list:
        return self._run(self._store.search(name, query, **kwargs))

    def _nodes_by_type(self, name: I | str, type_iri: I | str) -> list:
        async def _collect():
            return [n async for n in self._store.nodes_by_type(name, type_iri)]
        return self._run(_collect())

    # --- VersionedStore (bound in __init__ only when the store offers it) -----------

    def _version(self, name: I | str) -> str:
        return self._run(self._store.version(name))

    def _versions(self, names) -> str:
        return self._run(self._store.versions(names))


@contextmanager
def connect(url: str, **options):
    '''Open ``url`` (with the backend ``options`` ``onya.store.connect`` takes) and yield a blocking ``SyncStore``.'''
    with asyncio.Runner() as runner:  # one loop from open to close
        store = runner.run(_async_connect(url, **options))
        runner.run(store.__aenter__())
        try:
            yield SyncStore(store, runner)
        finally:
            runner.run(store.__aexit__(None, None, None))
