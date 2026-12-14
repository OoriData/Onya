# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.store.postgres
'''
PostgreSQL store backend (asyncpg), extras-gated: ``pip install "onya[postgres]"``.

asyncpg is imported **lazily inside** ``from_url`` so that neither importing this module nor
using another backend requires it; its absence raises an instructive ``ImportError``.

One relational projection serves every supported server. The backend probes
``server_version`` at connect time:

- **>= 19**: additionally creates/refreshes the two SQL/PGQ property graph definitions
  (``onya_base``, ``onya_reified``) and the returned store also satisfies ``GraphQueryStore``.
- **17-18**: identical behavior minus PGQ; no user-facing fork.

Concurrency posture: a connection pool (``asyncpg.create_pool``); each write runs in its own
transaction. This is the networked, multi-writer, production backend.

The schema, skeleton hashing, and the interp-amendment decision are shared with SQLite in
``onya.store._relational``; only the I/O plumbing (async, ``$n`` placeholders, ``RETURNING``)
differs here. SQLite is the tested proving ground for the projection's semantics.
'''

import logging
import re

from amara.iri import I

from onya.graph import edge, graph, warn_prefix_clashes
from onya.util import namespace_for_curie
from onya.query import DEFAULT_MIN_SCORE, SearchHit, normalize as query_normalize, rank, score_candidates
from onya.store import _relational as rel
from onya.store.base import combined_version, refuse_transient
from onya.store._relational import (
    MIGRATIONS, POSTGRES, SCHEMA_VERSION, SKELETON_HASH_VERSION, UPGRADE_HINT, ddl_statements, iter_records,
    skeleton_hash,
)
from onya.store.exceptions import StoreError, UnknownSchemaVersion

_IMPORT_HINT = 'PostgreSQL support requires: pip install "onya[postgres]"'

logger = logging.getLogger(__name__)


class PostgresStore:
    '''PostgreSQL-backed store. Satisfies ``GraphStore`` + ``AssertionStore`` + ``OverlayReadStore``
    + ``SearchStore`` (``pg_trgm``-indexed when the extension is available).'''

    dialect = POSTGRES

    def __init__(self, pool, server_major: int, *, has_trgm: bool = False, owns_pool: bool = True,
                 trgm_schema: str | None = None):
        self._pool = pool
        self._owns_pool = owns_pool  # closing the store closes the pool only if the store made it
        self.server_major = server_major
        self.has_trgm = has_trgm  # pg_trgm available -> indexed search; else in-process fallback
        # How search names pg_trgm: '' when it is on the connection's search_path, else the (quoted) schema it is
        # installed in, which the indexed SQL then qualifies. Only meaningful when `has_trgm`.
        self._trgm_schema = (trgm_schema or '') if has_trgm else None
        # Fast path (INSERT ... ON CONFLICT DO SELECT) is a PG19 feature; feature-detected by
        # version, not try/except. Currently the portable case-analysis path is used on every
        # version pending PG19-final verification (see the filed follow-up); the flag is kept so
        # the fast path can be switched on without re-plumbing.
        self._supports_upsert_select = server_major >= 19

    # --- construction / lifecycle ---------------------------------------------------

    @classmethod
    async def from_url(cls, url: str, *, min_size: int | None = None, max_size: int | None = None,
                       **pool_options) -> PostgresStore:
        '''
        Open a pool on ``url`` (``min_size`` / ``max_size`` and any other ``asyncpg.create_pool`` option are
        passed through: behind a session-mode pooler, ``max_size`` must stay under its cap) and a store on it.
        The store owns the pool and closes it.
        '''
        try:
            import asyncpg
        except ImportError as e:  # extras-gated; feature-detected, not silently degraded
            raise ImportError(_IMPORT_HINT) from e

        if max_size is not None and min_size is None:
            min_size = min(max_size, 10)  # asyncpg's default min_size is 10, which would refuse any smaller max_size
        sizes = {k: v for k, v in (('min_size', min_size), ('max_size', max_size)) if v is not None}
        pool = await asyncpg.create_pool(url, **sizes, **pool_options)
        try:
            return await cls.from_pool(pool, owns_pool=True)
        except BaseException:
            await pool.close()  # a pool we made must not outlive a failed open
            raise

    @classmethod
    async def from_pool(cls, pool, *, ensure: bool = True, owns_pool: bool = False) -> PostgresStore:
        '''
        A store on an asyncpg pool the caller made, for when ``connect`` can't build the pool (a size the
        pooler allows, its own ``init`` or ``ssl`` settings). The caller keeps the pool: closing the store
        leaves it open, unless ``owns_pool=True``.

        ensure -- True (default) creates what is missing, as ``connect`` does: the schema, the search
            objects and, on PostgreSQL 19 where the server accepts it, the property graphs. False only
            looks: for a role with data privileges on a schema someone else provisioned. Missing core
            tables raise ``StoreError`` naming them; missing search objects or property graphs just
            leave ``has_trgm`` False and the ``GraphQueryStore`` capability off.
        '''
        async with pool.acquire() as conn:
            ver = conn.get_server_version()
            major = ver[0] if isinstance(ver, tuple) else ver.major
            if ensure:
                async with conn.transaction():
                    await _ensure_schema(conn)
                    trgm = await _ensure_search(conn)
                    has_pgq = await _ensure_pgq(conn) if major >= 19 else False
            else:
                await _check_schema(conn)
                trgm = await _detect_search(conn)
                has_pgq = major >= 19 and not await _missing_relations(conn, ['onya_base', 'onya_reified'])
        store_cls = PostgresGraphQueryStore if has_pgq else cls
        return store_cls(pool, major, has_trgm=trgm is not None, owns_pool=owns_pool, trgm_schema=trgm)

    async def __aenter__(self) -> PostgresStore:
        return self

    async def __aexit__(self, *exc) -> None:
        if self._owns_pool:
            await self._pool.close()

    async def _reset_for_tests(self) -> None:
        '''Empty every graph (used by the conformance fixture); leaves the schema in place.'''
        async with self._pool.acquire() as conn:
            await conn.execute('DELETE FROM onya_graph')

    # --- GraphStore -----------------------------------------------------------------

    async def put(self, name: I | str, g: graph, *, merge: bool = True) -> None:
        g.validate_id_space()
        refuse_transient(g)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                clashes = await _write_graph(conn, str(name), g, merge=merge)
        warn_prefix_clashes(clashes, stacklevel=2)

    async def get(self, name: I | str) -> graph:
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                raise KeyError(str(name))
            return await _build_graph(conn, gpk)

    async def drop(self, name: I | str) -> None:
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                raise KeyError(str(name))
            await conn.execute('DELETE FROM onya_graph WHERE graph_pk = $1', gpk)
            await conn.execute(rel.bump_rev_sql('$1'), str(name))  # outlives the graph: see onya_graph_rev

    # --- VersionedStore -------------------------------------------------------------

    async def version(self, name: I | str) -> str:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow('SELECT r.rev FROM onya_graph g LEFT JOIN onya_graph_rev r ON r.name = g.name'
                                      ' WHERE g.name = $1', str(name))
        if row is None:
            raise KeyError(str(name))
        return str(row['rev'] or 0)  # stored before revisions were kept: 0 until it is written

    async def versions(self, names) -> str:
        return await combined_version(self, names)

    async def names(self):
        async with self._pool.acquire() as conn:
            rows = await conn.fetch('SELECT name FROM onya_graph ORDER BY name')
        for r in rows:
            yield I(r['name'])

    # --- AssertionStore -------------------------------------------------------------

    async def match(self, name: I | str, origin: I | str | None = None,
                    label: I | str | None = None, where=None, *, target: I | str | None = None):
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                return
            sql = (
                'SELECT a.assertion_pk, a.kind, a.label, a.value, ti.id AS target_id, i.id AS origin_id'
                ' FROM onya_assertion a'
                ' JOIN onya_node n ON n.node_pk = a.origin_node'
                ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
                ' LEFT JOIN onya_ident ti ON ti.ident_pk = a.target_ident'
                ' WHERE a.graph_pk = $1'
            )
            args = [gpk]
            if origin is not None:
                args.append(str(origin))
                sql += f' AND i.id = ${len(args)}'
            if label is not None:
                args.append(str(label))
                sql += f' AND a.label = ${len(args)}'
            if target is not None:
                args.append(str(target))
                sql += f" AND a.kind = 'E' AND ti.id = ${len(args)}"
            rows = await conn.fetch(sql, *args)
            pks = [r['assertion_pk'] for r in rows]
            if where is not None:  # one round trip for every candidate, not one each
                nested = await _nested_prop_values(conn, pks, str(where[0]))
                rows = [r for r in rows if rel.where_matches_values(nested.get(r['assertion_pk'], []), where)]
                pks = [r['assertion_pk'] for r in rows]
            annotations: dict = {}  # assertion_pk -> {label: value} of its direct properties, in one round trip
            for a in await conn.fetch("SELECT origin_assertion, label, value FROM onya_assertion"
                                      " WHERE origin_assertion = ANY($1::bigint[]) AND kind = 'P'", pks):
                annotations.setdefault(a['origin_assertion'], {})[I(a['label'])] = a['value']
            results = [(I(r['origin_id']), I(r['label']), r['value'] if r['kind'] == 'P' else I(r['target_id']),
                        annotations.get(r['assertion_pk'], {})) for r in rows]
        for row in results:
            yield row

    # --- OverlayReadStore -------------------------------------------------------------

    async def union(self, names) -> graph:
        async with self._pool.acquire() as conn:
            gpks = await _resolve_graph_pks(conn, [str(n) for n in names])
            return await _with_prefixes(conn, await _build_union(conn, gpks), gpks)

    async def match_across(self, names, origin: I | str | None = None,
                           label: I | str | None = None, where=None):
        '''
        Built over ``select()`` rather than ``match()`` so ``where=`` can walk each
        candidate's own nested properties recursively (``rel.where_matches_object``) --
        ``match()``'s tuple projection only exposes direct-child annotations, which would
        silently miss e.g. `@confidence` nested under `@method`.
        '''
        async with self._pool.acquire() as conn:
            gpks = await _resolve_graph_pks(conn, [str(n) for n in names])
            g = await _build_union(conn, gpks)
        o = I(origin) if origin is not None else None
        lbl = I(label) if label is not None else None
        for a in g.select(origin=o, label=lbl):
            if not rel.where_matches_object(a, where):
                continue
            target = a.target.id if isinstance(a, edge) else a.value
            annotations = {p.label: p.value for p in a.properties}
            yield (a.origin.id, a.label, target, annotations)

    async def subgraph_across(self, names, roots: set[I | str], hops: int = 1) -> graph:
        async with self._pool.acquire() as conn:
            gpks = await _resolve_graph_pks(conn, [str(n) for n in names])
            g = await _build_union(conn, gpks)
            pmaps = [await _read_prefixes(conn, gpk) for gpk in gpks]
        out = rel.extract_subgraph(g, {str(r) for r in roots}, int(hops))
        for pmap in pmaps:
            out.add_prefixes(pmap)
        return out

    async def overlay(self, names, *, single_cardinality=frozenset(), key=None,
                      precedence=None, prefer_confidence: bool = False):
        str_names = [str(n) for n in names]
        async with self._pool.acquire() as conn:
            gpks = await _resolve_graph_pks(conn, str_names)
            gpk_to_name = dict(zip(gpks, str_names, strict=True))
            is_single = rel.normalize_cardinality_predicate(single_cardinality)
            resolved_key = key if key is not None else rel.make_overlay_key(
                precedence=[str(p) for p in precedence] if precedence is not None else None,
                prefer_confidence=prefer_confidence)
            idents, nodes, node_types, assertions = await _fetch_overlay_rows(conn, gpk_to_name)
            pmaps = [await _read_prefixes(conn, gpk) for gpk in gpks]
        g, conflicts = rel.build_overlay(idents, nodes, node_types, assertions, is_single=is_single,
                                         key=resolved_key)
        for pmap in pmaps:
            g.add_prefixes(pmap)
        return g, conflicts

    async def subgraph(self, name: I | str, roots: set[I | str], hops: int = 1) -> graph:
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                raise KeyError(str(name))
            included: set[int] = set()
            frontier: set[int] = set()
            for rid in {str(r) for r in roots}:
                ipk = await conn.fetchval(
                    'SELECT ident_pk FROM onya_ident WHERE graph_pk = $1 AND id = $2', gpk, rid)
                if ipk is not None:
                    included.add(ipk)
                    frontier.add(ipk)
            for _ in range(max(hops, 0)):
                if not frontier:
                    break
                rows = await conn.fetch(
                    'SELECT DISTINCT target_ident FROM onya_edge_hop WHERE source_ident = ANY($1::bigint[])',
                    list(frontier))
                targets = {r['target_ident'] for r in rows}
                frontier = targets - included
                included |= frontier
            return await _build_graph(conn, gpk, node_idents=included)

    async def add(self, name, origin, label, target_or_value, *, kind,
                  interp=None, id_=None) -> None:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await _add_one(conn, str(name), str(origin), str(label), str(target_or_value),
                               kind=kind, interp=None if interp is None else str(interp),
                               id_=None if id_ is None else str(id_))
                await conn.execute(rel.bump_rev_sql('$1'), str(name))

    async def remove(self, name, origin, label, target_or_value, *, kind) -> None:
        payload = str(target_or_value)
        sk = skeleton_hash(kind, str(origin), str(label), payload)
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                return
            async with conn.transaction():
                await conn.execute(
                    'DELETE FROM onya_assertion WHERE graph_pk = $1 AND skeleton_hash = $2'
                    ' AND ident_pk IS NULL', gpk, sk)
                await conn.execute(rel.bump_rev_sql('$1'), str(name))


    # --- SearchStore ------------------------------------------------------------------

    async def search(self, name: I | str, query: str, *, labels=None, types=None, limit=None,
                     min_score: float = DEFAULT_MIN_SCORE, per_node: bool = True, normalize=None,
                     similarity=None) -> list:
        '''
        With ``pg_trgm`` (and the default normalization): tiers computed in SQL against
        ``onya_normalize(value)`` — exact ``=``, prefix/word via ``LIKE`` patterns, fuzzy via
        the ``%`` / ``<%`` trigram operators with thresholds set to ``min_score`` — all served
        by the GIN trigram index, so no graph is loaded. Scores: 1.0 for exact, ``similarity``
        for prefix/word, ``greatest(similarity, word_similarity)`` for fuzzy.

        Trigram scores are not difflib/rapidfuzz scores: non-fuzzy hits and tiers match the
        other backends, but fuzzy-tier inclusion near ``min_score`` and fuzzy-tier order can
        differ (see ``SearchStore``). Without ``pg_trgm``, or given a custom ``normalize`` or
        ``similarity``, the label/type-filtered property rows are instead ranked in-process
        with ``onya.query``'s scorer — unindexed, but identical to an in-memory search.
        '''
        lbls = None if labels is None else [str(x) for x in labels]
        typs = None if types is None else [str(t) for t in types]
        async with self._pool.acquire() as conn:
            gpk = await _graph_pk(conn, str(name))
            if gpk is None:
                return []
            if not self.has_trgm or normalize is not None or similarity is not None:  # in-process path
                rows = await _search_candidates(conn, gpk, lbls, typs)
                cands = ((I(r['node_id']), I(r['label']), r['value'], None, None) for r in rows)
                hits = score_candidates(query, cands, min_score=min_score,
                                        normalize=normalize or query_normalize, similarity=similarity)
                return rank(hits, per_node=per_node, limit=limit)
            async with conn.transaction():
                rows = await _search_trgm(conn, gpk, query, lbls, typs, min_score, self._trgm_schema)
        hits = (SearchHit(I(r['node_id']), I(r['label']), r['value'], r['tier'], float(r['score']))
                for r in rows if r['tier'] != 'fuzzy' or r['score'] >= min_score)
        return rank(hits, per_node=per_node, limit=limit)

    async def nodes_by_type(self, name: I | str, type_iri: I | str):
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                'SELECT i.id FROM onya_node_type nt'
                ' JOIN onya_node n ON n.node_pk = nt.node_pk'
                ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
                ' JOIN onya_graph g ON g.graph_pk = i.graph_pk'
                ' WHERE g.name = $1 AND nt.type_iri = $2 ORDER BY i.id',
                str(name), str(type_iri))
        for r in rows:
            yield I(r['id'])


class PostgresGraphQueryStore(PostgresStore):
    '''PostgreSQL >= 19: additionally satisfies ``GraphQueryStore`` (SQL/PGQ escape hatch).'''

    async def graph_table(self, sql: str, *args) -> list[tuple]:
        '''
        Execute a user query containing ``GRAPH_TABLE(...)`` against this store's PGQ graph
        definitions. The SQL is the caller's own; ``$n`` parameters are supported. Onya does
        not wrap PGQ in a query language — this is the documented escape hatch.
        '''
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [tuple(r) for r in rows]


# --- schema / PGQ -------------------------------------------------------------------

# Relations the canonical DDL creates, read off the DDL itself so there is no second list to
# keep in sync. Checked with `to_regclass`, which resolves through the connection's search_path.
_DDL_OBJECT = re.compile(r'^CREATE (?:UNIQUE )?(?:TABLE|INDEX) IF NOT EXISTS (\w+)')
_SQL_EXAMPLE_HINT = ('Provision it once as a role that can (e.g. the schema owner, or with '
                     'sql/examples/postgres-schema.sql from the onya repository), then reconnect.')


def _core_objects() -> list[str]:
    return [m.group(1) for stmt in ddl_statements(POSTGRES) if (m := _DDL_OBJECT.match(stmt))]


def _is_privilege_error(e: Exception) -> bool:
    return getattr(e, 'sqlstate', None) == '42501'  # insufficient_privilege (incl. "must be owner")


def _is_syntax_error(e: Exception) -> bool:
    return getattr(e, 'sqlstate', None) == '42601'  # syntax_error: the server doesn't know the statement


async def _missing_relations(conn, names: list[str]) -> list[str]:
    rows = await conn.fetch('SELECT n FROM unnest($1::text[]) AS n WHERE to_regclass(n) IS NULL', names)
    return [r['n'] for r in rows]


async def _try_ddl(conn, *stmts: str) -> Exception | None:
    '''Run DDL in a savepoint (a failure must not abort the bootstrap); return the error, if any.'''
    try:
        async with conn.transaction():
            for stmt in stmts:
                await conn.execute(stmt)
    except Exception as e:  # asyncpg.PostgresError; asyncpg itself is imported lazily
        return e
    return None


async def _ensure_schema(conn) -> None:
    '''
    Create the schema only if something is missing. PostgreSQL checks CREATE privilege even for
    `CREATE ... IF NOT EXISTS` on an existing object, so running the DDL unconditionally would
    lock out an application role that only has data privileges on a schema someone else
    provisioned. When DDL is needed but not permitted, fail with the objects that are missing.
    '''
    missing = await _missing_relations(conn, _core_objects())
    if missing:
        err = await _try_ddl(conn, *ddl_statements(POSTGRES))
        if err is not None:
            if _is_privilege_error(err):
                await _refuse_older_version(conn, err)
                raise StoreError(
                    f'The onya store schema is incomplete (missing: {", ".join(missing)}) and the '
                    f'connecting role may not create it ({err}). {_SQL_EXAMPLE_HINT}'
                ) from err
            raise err
    version = await conn.fetchval("SELECT value FROM onya_meta WHERE key = 'schema_version'")
    while version in MIGRATIONS:
        err = await _try_ddl(conn, *MIGRATIONS[version])
        if err is not None:
            if _is_privilege_error(err):
                raise UnknownSchemaVersion(found=version, expected=SCHEMA_VERSION, hint=UPGRADE_HINT) from err
            raise err
        version = str(int(version) + 1)
        await conn.execute("UPDATE onya_meta SET value = $1 WHERE key = 'schema_version'", version)
    for key, expected in (('schema_version', SCHEMA_VERSION),
                          ('skeleton_hash_version', SKELETON_HASH_VERSION)):
        val = await conn.fetchval('SELECT value FROM onya_meta WHERE key = $1', key)
        if val is None:
            await conn.execute('INSERT INTO onya_meta (key, value) VALUES ($1, $2)', key, expected)
        elif val != expected:
            raise UnknownSchemaVersion(found=val, expected=expected)


async def _refuse_older_version(conn, cause: Exception | None = None) -> None:
    '''Raise `UnknownSchemaVersion`, saying how to upgrade, if an older onya made this store.'''
    if await _missing_relations(conn, ['onya_meta']):
        return
    found = await conn.fetchval("SELECT value FROM onya_meta WHERE key = 'schema_version'")
    if found in MIGRATIONS:
        raise UnknownSchemaVersion(found=found, expected=SCHEMA_VERSION, hint=UPGRADE_HINT) from cause


async def _check_schema(conn) -> None:
    '''`_ensure_schema` without the DDL: every core table must exist and carry the version this build speaks.'''
    await _refuse_older_version(conn)
    missing = await _missing_relations(conn, _core_objects())
    if missing:
        raise StoreError(f'The onya store schema is incomplete (missing: {", ".join(missing)}), and from_pool('
                         f'ensure=False) creates nothing. {_SQL_EXAMPLE_HINT}')
    for key, expected in (('schema_version', SCHEMA_VERSION), ('skeleton_hash_version', SKELETON_HASH_VERSION)):
        val = await conn.fetchval('SELECT value FROM onya_meta WHERE key = $1', key)
        if val != expected:
            raise UnknownSchemaVersion(found=val, expected=expected)


async def _trgm_mode(conn) -> str | None:
    '''
    How this connection can use `pg_trgm` for indexed search, or None if it can't:

    - `''`: `onya_normalize` and the trigram operators `search` uses (`%` and `<%`) resolve on the connection's own
      `search_path`, and the SQL names them unqualified.
    - a quoted schema name: `pg_trgm` is installed in a schema the path excludes (Supabase's `extensions`) that
      this role may use, so the SQL qualifies every `pg_trgm` name with it.
    - None: `onya_normalize` is missing, `pg_trgm` isn't installed, or the role has no USAGE on its schema.

    `pg_extension` alone isn't the question: an extension in a schema the path excludes has no operators *here*,
    `gin_trgm_ops` can't be named unqualified, and an unqualified `search` fails.
    '''
    if not await conn.fetchval("SELECT to_regprocedure('onya_normalize(text)') IS NOT NULL"):
        return None
    if await conn.fetchval("SELECT to_regoperator('%(text,text)') IS NOT NULL "
                           "AND to_regoperator('<%(text,text)') IS NOT NULL"):
        return ''
    row = await conn.fetchrow("SELECT quote_ident(n.nspname) AS schema, has_schema_privilege(n.oid, 'USAGE') AS usable "
                              "FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                              "WHERE e.extname = 'pg_trgm'")
    return row['schema'] if row is not None and row['usable'] else None


async def _trgm_unavailable_why(conn) -> str:
    '''Why `_trgm_mode` said no, for the log (the extension's schema, or its absence).'''
    row = await conn.fetchrow("SELECT n.nspname AS schema FROM pg_extension e JOIN pg_namespace n "
                              "ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'")
    if row is None:
        return 'pg_trgm unavailable'
    return (f"pg_trgm is installed in schema {row['schema']!r}, but this role has no USAGE on it (and it is not on "
            "the search_path)")


def _trgm_names(schema: str) -> dict:
    '''The `pg_trgm` names `search` and the index use, qualified with `schema` unless that is `''` (on the path).'''
    if not schema:
        return {'sim_op': '%', 'word_op': '<%', 'sim': 'similarity', 'word_sim': 'word_similarity',
                'ops': 'gin_trgm_ops'}
    return {'sim_op': f'OPERATOR({schema}.%)', 'word_op': f'OPERATOR({schema}.<%)', 'sim': f'{schema}.similarity',
            'word_sim': f'{schema}.word_similarity', 'ops': f'{schema}.gin_trgm_ops'}


async def _detect_search(conn) -> str | None:
    '''`_ensure_search` without the DDL: how can this connection use indexed search (see `_trgm_mode`)?'''
    return await _trgm_mode(conn)


# Mirror of `onya.query.normalize` in SQL: lowercase, collapse non-alphanumeric runs to one
# space, trim. IMMUTABLE so it can back an expression index. (`lower` rather than Python's
# `casefold`: they differ only for a few characters such as `ß`.)
_NORMALIZE_FN = '''
    CREATE OR REPLACE FUNCTION onya_normalize(t text) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$ SELECT btrim(regexp_replace(lower(t), '[^[:alnum:]]+', ' ', 'g')) $$
'''


async def _ensure_search(conn) -> bool:
    '''
    Bootstrap search support, creating only what's missing: the ``onya_normalize`` function,
    the ``pg_trgm`` extension (stock PostgreSQL and the usual hosted offerings ship it), and a
    GIN trigram index over normalized property values. Returns how indexed-path search can use ``pg_trgm`` on
    this connection (``_trgm_mode``: unqualified, qualified with the extension's schema when the path excludes
    it, or None for in-process ranking). Search is optional, so nothing here fails the open: each
    step runs in a savepoint, and a role that can't create a missing object just gets a logged
    notice and, at worst, in-process ranking.

    An existing ``onya_normalize`` is left as is (not ``CREATE OR REPLACE``d, which would need
    ownership); if its definition ever changes, this must compare definitions before skipping.
    '''
    async def has_fn() -> bool:
        return bool(await conn.fetchval("SELECT to_regprocedure('onya_normalize(text)') IS NOT NULL"))

    async def has_ext() -> bool:
        return bool(await conn.fetchval("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'"))

    if not await has_fn() and (err := await _try_ddl(conn, _NORMALIZE_FN)) is not None:
        logger.info('onya_normalize() could not be created (%s); onya search will rank in-process', err)
    if not await has_ext() and (err := await _try_ddl(conn, 'CREATE EXTENSION IF NOT EXISTS pg_trgm')) is not None:
        logger.info('pg_trgm could not be enabled (%s); onya search will rank in-process', err)
    mode = await _trgm_mode(conn)
    if mode is None:
        logger.info('%s; onya search will rank in-process (unindexed)', await _trgm_unavailable_why(conn))
        return None
    if mode:
        logger.info('pg_trgm is installed in schema %s, which is not on this connection\'s search_path; onya search '
                    'qualifies its names with it', mode)
    if await _missing_relations(conn, ['onya_assertion_value_trgm']):
        err = await _try_ddl(conn, 'CREATE INDEX IF NOT EXISTS onya_assertion_value_trgm ON onya_assertion'
                                   f" USING gin (onya_normalize(value) {_trgm_names(mode)['ops']}) WHERE kind = 'P'")
        if err is not None:
            logger.info('onya search trigram index could not be created (%s); trigram search runs unindexed', err)
    return mode


def _search_filters(args: list, labels, types) -> str:
    '''SQL fragment for the SearchStore label/interp and type filters, appending to ``args``.'''
    sql = ''
    if labels is not None:
        args.append(labels)
        sql += f' AND a.label = ANY(${len(args)}::text[])'
    else:
        args.append(str(rel.TEXT_INTERP))
        sql += f' AND (a.interp IS NULL OR a.interp = ${len(args)})'
    if types is not None:
        args.append(types)
        sql += (' AND EXISTS (SELECT 1 FROM onya_node_type nt WHERE nt.node_pk = a.origin_node'
                f' AND nt.type_iri = ANY(${len(args)}::text[]))')
    return sql


async def _search_candidates(conn, gpk: int, labels, types) -> list:
    '''Unindexed fallback: every first-level property row the search should score.'''
    args: list = [gpk]
    sql = (
        'SELECT i.id AS node_id, a.label, a.value FROM onya_assertion a'
        ' JOIN onya_node n ON n.node_pk = a.origin_node'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
        " WHERE a.graph_pk = $1 AND a.kind = 'P'"
    ) + _search_filters(args, labels, types)
    return await conn.fetch(sql, *args)


async def _search_trgm(conn, gpk: int, query: str, labels, types, min_score: float, schema: str = '') -> list:
    '''
    Indexed search (call inside a transaction: the trigram thresholds are ``SET LOCAL``). `schema` is how
    `pg_trgm` is named (see `_trgm_mode`): '' for unqualified, else the quoted schema it lives in.
    '''
    n = _trgm_names(schema)
    q = await conn.fetchval('SELECT onya_normalize($1)', query)  # same normalization as the index
    if not q:
        return []
    for knob in ('pg_trgm.similarity_threshold', 'pg_trgm.word_similarity_threshold'):
        await conn.execute('SELECT set_config($1, $2, true)', knob, str(min_score))
    # $2 query; $3 contains-pattern (index-served; also covers exact/prefix/word); $4 prefix
    # pattern; $5 whole-word pattern. A normalized query holds only alphanumerics and spaces,
    # so it needs no LIKE escaping.
    args: list = [gpk, q, f'%{q}%', f'{q} %', f'% {q} %']
    filters = _search_filters(args, labels, types)
    sql = f'''
        WITH c AS (
            SELECT i.id AS node_id, a.label, a.value, onya_normalize(a.value) AS nv
            FROM onya_assertion a
            JOIN onya_node n ON n.node_pk = a.origin_node
            JOIN onya_ident i ON i.ident_pk = n.ident_pk
            WHERE a.graph_pk = $1 AND a.kind = 'P'{filters}
              AND (onya_normalize(a.value) LIKE $3
                   OR $2 {n['sim_op']} onya_normalize(a.value)
                   OR $2 {n['word_op']} onya_normalize(a.value))
        ), t AS (
            SELECT node_id, label, value, nv,
                   CASE WHEN nv = $2 THEN 'exact'
                        WHEN nv LIKE $4 THEN 'prefix'
                        WHEN (' ' || nv || ' ') LIKE $5 THEN 'word'
                        ELSE 'fuzzy' END AS tier
            FROM c
        )
        SELECT node_id, label, value, tier,
               CASE tier WHEN 'exact' THEN 1.0
                         WHEN 'fuzzy' THEN greatest({n['sim']}($2, nv), {n['word_sim']}($2, nv))
                         ELSE {n['sim']}($2, nv) END AS score
        FROM t
    '''
    return await conn.fetch(sql, *args)


async def _ensure_pgq(conn) -> bool:
    '''
    Returns whether both property graphs exist afterwards. They're left as is when present
    (refreshing needs ownership); when missing and not creatable, the store opens without the
    ``GraphQueryStore`` capability instead of failing. So does a server that doesn't know the syntax:
    PostgreSQL 19rc1 (the ``postgres:19rc1`` image) answers ``CREATE PROPERTY GRAPH`` with a syntax
    error, so a version number alone doesn't say that SQL/PGQ is there.
    '''
    if not await _missing_relations(conn, ['onya_base', 'onya_reified']):
        return True
    err = await _try_ddl_pgq(conn)
    if err is not None:
        if not (_is_privilege_error(err) or _is_syntax_error(err)):
            raise err
        logger.info('SQL/PGQ property graphs could not be created (%s); GraphQueryStore unavailable', err)
        return False
    return True


async def _try_ddl_pgq(conn) -> Exception | None:
    try:
        async with conn.transaction():
            await _create_pgq(conn)
    except Exception as e:  # asyncpg.PostgresError
        return e
    return None


async def _create_pgq(conn) -> None:
    '''
    Create/refresh the two SQL/PGQ property graph definitions over the existing tables
    (PostgreSQL >= 19). ``onya_edge_hop`` is a driver-maintained companion table rather than a
    view because whether the initial PG19 PGQ accepts views/predicated subsets as element
    tables is unverified — the companion table is the version that certainly works. Verifying
    the view-backed alternative against PG19-final is tracked as a follow-up issue.
    '''
    await conn.execute('DROP PROPERTY GRAPH IF EXISTS onya_base')
    await conn.execute('''
        CREATE PROPERTY GRAPH onya_base
          VERTEX TABLES (onya_ident LABEL resource PROPERTIES (id))
          EDGE TABLES (
            onya_edge_hop
              SOURCE KEY (source_ident) REFERENCES onya_ident (ident_pk)
              DESTINATION KEY (target_ident) REFERENCES onya_ident (ident_pk)
              LABEL asserted PROPERTIES (label))
    ''')
    await conn.execute('DROP PROPERTY GRAPH IF EXISTS onya_reified')
    await conn.execute('''
        CREATE PROPERTY GRAPH onya_reified
          VERTEX TABLES (
            onya_ident LABEL resource PROPERTIES (id),
            onya_assertion LABEL assertion PROPERTIES (label, kind))
          EDGE TABLES (
            onya_edge_hop
              SOURCE KEY (source_ident) REFERENCES onya_ident (ident_pk)
              DESTINATION KEY (target_ident) REFERENCES onya_ident (ident_pk)
              LABEL hop PROPERTIES (label))
    ''')


async def _nested_prop_values(conn, apks: list[int], label: str) -> dict[int, list]:
    '''
    For each of ``apks``, every property value at ANY nesting depth under it sharing ``label`` -- what
    ``where=`` actually needs to search (see ``rel.where_matches_values``): `@confidence`
    nests under `@method`, itself nested under the matched assertion, so a direct-children
    search would silently never find it. One recursive-CTE round trip for all of them, each
    descendant carrying the candidate it is under; a candidate with no such value is absent.
    '''
    rows = await conn.fetch(
        '''
        WITH RECURSIVE descendants(root, apk) AS (
            SELECT origin_assertion, assertion_pk FROM onya_assertion WHERE origin_assertion = ANY($1::bigint[])
            UNION ALL
            SELECT d.root, a.assertion_pk FROM onya_assertion a
            JOIN descendants d ON a.origin_assertion = d.apk
        )
        SELECT d.root, a.value FROM descendants d JOIN onya_assertion a ON a.assertion_pk = d.apk
        WHERE a.label = $2 AND a.kind = 'P'
        ''',
        apks, label,
    )
    out: dict[int, list] = {}
    for r in rows:
        out.setdefault(r['root'], []).append(r['value'])
    return out


# --- write path (async mirror of _relational.write_graph) ---------------------------

async def _graph_pk(conn, name: str):
    return await conn.fetchval('SELECT graph_pk FROM onya_graph WHERE name = $1', name)


async def _get_or_create_graph(conn, name: str) -> int:
    pk = await _graph_pk(conn, name)
    if pk is not None:
        return pk
    return await conn.fetchval('INSERT INTO onya_graph (name) VALUES ($1) RETURNING graph_pk', name)


async def _ensure_idents(conn, gpk: int, ids: list[str]) -> dict[str, int]:
    '''`{id: ident_pk}` for `ids`, making the missing ones: two round trips however many there are.'''
    found = {r['id']: r['ident_pk'] for r in await conn.fetch(
        'SELECT id, ident_pk FROM onya_ident WHERE graph_pk = $1 AND id = ANY($2::text[])', gpk, ids)}
    missing = [i for i in dict.fromkeys(ids) if i not in found]
    if missing:
        found.update({r['id']: r['ident_pk'] for r in await conn.fetch(
            'INSERT INTO onya_ident (graph_pk, id) SELECT $1, unnest($2::text[]) RETURNING id, ident_pk',
            gpk, missing)})
    return found


async def _ensure_nodes(conn, ident_pks: list[int]) -> dict[int, int]:
    '''`{ident_pk: node_pk}` for `ident_pks`, making the missing nodes: two round trips however many there are.'''
    found = {r['ident_pk']: r['node_pk'] for r in await conn.fetch(
        'SELECT ident_pk, node_pk FROM onya_node WHERE ident_pk = ANY($1::bigint[])', ident_pks)}
    missing = [i for i in dict.fromkeys(ident_pks) if i not in found]
    if missing:
        found.update({r['ident_pk']: r['node_pk'] for r in await conn.fetch(
            'INSERT INTO onya_node (ident_pk) SELECT unnest($1::bigint[]) RETURNING ident_pk, node_pk', missing)})
    return found


async def _write_assertions(conn, gpk: int, recs_by_node: list, node_pk: dict, node_ident: dict, ident: dict) -> None:
    '''
    Write `recs_by_node` (``[(node id, iter_records(node)), ...]``) under graph `gpk` by the write-path merge, in a
    fixed number of round trips: read the stored rows the records could merge with, decide every insert and update in
    memory (``_relational.plan_assertions``, the same decisions as writing them one at a time), then write them.
    '''
    recs = [r for _, rs in recs_by_node for r in rs]
    anon: dict = {}
    for r in await conn.fetch('SELECT assertion_pk, origin_assertion, skeleton_hash, interp FROM onya_assertion'
                              ' WHERE graph_pk = $1 AND ident_pk IS NULL AND skeleton_hash = ANY($2::bytea[])',
                              gpk, list({r.skeleton for r in recs if r.explicit_id is None})):
        anon.setdefault((r['origin_assertion'], bytes(r['skeleton_hash'])), []).append((r['assertion_pk'], r['interp']))
    named = {r['ident_pk']: (r['assertion_pk'], bytes(r['skeleton_hash']), r['interp']) for r in await conn.fetch(
        'SELECT ident_pk, assertion_pk, skeleton_hash, interp FROM onya_assertion'
        ' WHERE graph_pk = $1 AND ident_pk = ANY($2::bigint[])',
        gpk, [ident[r.explicit_id] for r in recs if r.explicit_id is not None])}
    plan = rel.plan_assertions(recs_by_node, node_pk, node_ident, ident, anon, named)

    if plan.deletes:  # contract-free rows two contracts displace; their children go with them (ON DELETE CASCADE)
        await conn.execute('DELETE FROM onya_assertion WHERE assertion_pk = ANY($1::bigint[])', plan.deletes)
    # Updates before inserts: a new row may share a skeleton with a stored row whose adopted interp is what keeps the
    # two apart in the unique (parent, skeleton, interp) index, as it was when they were written one at a time.
    if plan.interp_updates:
        await conn.execute('UPDATE onya_assertion a SET interp = u.interp FROM unnest($1::bigint[], $2::text[])'
                           ' AS u(pk, interp) WHERE a.assertion_pk = u.pk',
                           list(plan.interp_updates), list(plan.interp_updates.values()))
    # One INSERT per nesting level, parents first: a level's rows need their parents' real keys, and the keys the
    # identity column assigns then ascend from parent to child, as the readers' ORDER BY assertion_pk expects. Each key
    # comes back matched to its row by what is unique per graph: an identified row's ident_pk, an anonymous row's
    # (parent, skeleton, interp) (the partial unique index). So no privilege on the sequence is needed.
    real: dict[int, int] = {}  # provisional key -> assigned key
    depth: dict[int, int] = {}
    levels: dict[int, list] = {}
    for r in plan.rows:  # a parent is seen before its children
        parent = r.origin_assertion
        depth[r.key] = depth[parent] + 1 if parent is not None and parent < 0 else 0  # a planned parent
        levels.setdefault(depth[r.key], []).append(r)
    for level in levels.values():
        origin = [real.get(r.origin_assertion, r.origin_assertion) for r in level]
        returned = await conn.fetch(
            'INSERT INTO onya_assertion (graph_pk, kind, origin_node, origin_assertion, label, target_ident, value,'
            ' ident_pk, interp, skeleton_hash)'
            ' SELECT $1, * FROM unnest($2::text[], $3::bigint[], $4::bigint[], $5::text[], $6::bigint[], $7::text[],'
            ' $8::bigint[], $9::text[], $10::bytea[])'
            ' RETURNING assertion_pk, ident_pk, origin_assertion, skeleton_hash, interp',
            gpk, [r.rec.kind for r in level], [r.origin_node for r in level], origin, [r.rec.label for r in level],
            [r.target_ident for r in level], [r.rec.value for r in level], [r.ident_pk for r in level],
            [r.interp for r in level], [r.rec.skeleton for r in level])
        by_row = {x['ident_pk'] or (x['origin_assertion'], bytes(x['skeleton_hash']), x['interp']): x['assertion_pk']
                  for x in returned}
        for r, parent in zip(level, origin):
            real[r.key] = by_row[r.ident_pk or (parent, r.rec.skeleton, r.interp)]
    hops = [r for r in plan.rows if r.rec.kind == 'E' and r.edge_source is not None]
    if hops:
        await conn.execute('INSERT INTO onya_edge_hop (assertion_pk, source_ident, target_ident, label)'
                           ' SELECT * FROM unnest($1::bigint[], $2::bigint[], $3::bigint[], $4::text[])',
                           [real[r.key] for r in hops], [r.edge_source for r in hops],
                           [r.target_ident for r in hops], [r.rec.label for r in hops])


async def _write_graph(conn, name: str, g, *, merge: bool) -> list:
    if not merge:
        await conn.execute('DELETE FROM onya_graph WHERE name = $1', name)
    gpk = await _get_or_create_graph(conn, name)
    recs_by_node = [(str(nid), iter_records(n)) for nid, n in g.nodes.items()]
    # Every id the write needs (nodes, edge targets, assertion ids), every node row and every type: a few round trips
    ident = await _ensure_idents(conn, gpk, [nid for nid, _ in recs_by_node] + [
        i for _, rs in recs_by_node for r in rs for i in (r.target_id, r.explicit_id) if i is not None])
    node_ident = {nid: ident[nid] for nid, _ in recs_by_node}
    npk_by_ipk = await _ensure_nodes(conn, list(node_ident.values()))
    node_pk = {nid: npk_by_ipk[ipk] for nid, ipk in node_ident.items()}
    typed = [(node_pk[str(nid)], str(t)) for nid, n in g.nodes.items() for t in sorted(n.types, key=str)]
    if typed:
        await conn.execute('INSERT INTO onya_node_type (node_pk, type_iri)'
                           ' SELECT * FROM unnest($1::bigint[], $2::text[]) ON CONFLICT DO NOTHING',
                           [pk for pk, _ in typed], [t for _, t in typed])
    await _write_assertions(conn, gpk, recs_by_node, node_pk, node_ident, ident)
    await conn.execute(rel.bump_rev_sql('$1'), name)
    return await _write_prefixes(conn, gpk, getattr(g, 'prefixes', None))


async def _read_prefixes(conn, gpk: int) -> dict[str, str]:
    rows = await conn.fetch(
        'SELECT prefix, namespace FROM onya_graph_prefix WHERE graph_pk = $1 ORDER BY prefix', gpk)
    return {r['prefix']: r['namespace'] for r in rows}


async def _write_prefixes(conn, gpk: int, prefixes: dict | None) -> list:
    '''
    Fold ``prefixes`` into the stored map (stored binding wins; ``_relational.write_prefixes``
    rule). Insert-if-absent then read back, so concurrent writers converge on one binding and
    the clash report reflects whichever binding actually won.
    '''
    for k, v in sorted((prefixes or {}).items()):
        await conn.execute('INSERT INTO onya_graph_prefix (graph_pk, prefix, namespace)'
                           ' VALUES ($1, $2, $3) ON CONFLICT DO NOTHING', gpk, k, v)
    stored = await _read_prefixes(conn, gpk)
    return [(k, stored[k], v) for k, v in sorted((prefixes or {}).items())
            if namespace_for_curie(stored[k]) != namespace_for_curie(v)]


async def _add_one(conn, name, origin, label, payload, *, kind, interp, id_):
    from onya.store._relational import ARecord
    gpk = await _get_or_create_graph(conn, name)
    ident = await _ensure_idents(conn, gpk, [origin] + ([payload] if kind == 'E' else []) + ([id_] if id_ else []))
    npk = (await _ensure_nodes(conn, [ident[origin]]))[ident[origin]]
    rec = ARecord(obj=object(), parent=None, kind=kind, label=label,
                  target_id=payload if kind == 'E' else None,
                  value=None if kind == 'E' else payload, interp=interp,
                  explicit_id=id_, skeleton=skeleton_hash(kind, origin, label, payload))
    await _write_assertions(conn, gpk, [(origin, [rec])], {origin: npk}, {origin: ident[origin]}, ident)


# --- build a graph from rows (async mirror of sqlite._build_graph) ------------------

async def _build_graph(conn, gpk: int, node_idents: set[int] | None = None) -> graph:
    g = graph(prefixes=await _read_prefixes(conn, gpk))

    ident_rows = await conn.fetch('SELECT ident_pk, id FROM onya_ident WHERE graph_pk = $1', gpk)
    id_by_ipk = {r['ident_pk']: r['id'] for r in ident_rows}

    node_rows = await conn.fetch(
        'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = $1', gpk)
    id_by_npk: dict[int, str] = {}
    wanted_npks: set[int] = set()
    for r in node_rows:
        if node_idents is not None and r['ident_pk'] not in node_idents:
            continue
        nid = id_by_ipk[r['ident_pk']]
        id_by_npk[r['node_pk']] = nid
        wanted_npks.add(r['node_pk'])
        if nid not in g.nodes:
            g.node(I(nid))
    # one query for every node's types, not one per node (a round trip each, on PostgreSQL)
    for tr in await conn.fetch(
            'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
            ' JOIN onya_node n ON n.node_pk = nt.node_pk'
            ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = $1', gpk):
        if tr['node_pk'] in wanted_npks:
            g[I(id_by_npk[tr['node_pk']])].types.add(I(tr['type_iri']))

    arows = await conn.fetch(
        'SELECT assertion_pk, kind, origin_node, origin_assertion, label, target_ident,'
        ' value, ident_pk, interp FROM onya_assertion WHERE graph_pk = $1 ORDER BY assertion_pk', gpk)
    obj_by_apk: dict[int, object] = {}
    pending_edges: list[tuple[object, int]] = []
    for r in arows:
        if r['origin_node'] is not None:
            if node_idents is not None and r['origin_node'] not in wanted_npks:
                continue
            origin = g[I(id_by_npk[r['origin_node']])]
        else:
            origin = obj_by_apk.get(r['origin_assertion'])
            if origin is None:
                continue
        if r['kind'] == 'P':
            obj = origin.add_property(I(r['label']), r['value'])
        else:
            obj = origin.add_edge(I(r['label']), None)
            pending_edges.append((obj, r['target_ident']))
        if r['interp'] is not None:
            obj.interp = I(r['interp'])
        if r['ident_pk'] is not None:
            g.register_assertion_id(I(id_by_ipk[r['ident_pk']]), obj)
        obj_by_apk[r['assertion_pk']] = obj

    for edge_obj, tident in pending_edges:
        tid = id_by_ipk[tident]
        if tid in g.assertion_ids:
            edge_obj.target = g.assertion_ids[tid]
        elif tid in g.nodes:
            edge_obj.target = g[tid]
        else:
            edge_obj.target = g.node(I(tid))
            edge_obj.target._stub = True  # undeclared here, as the parser leaves an undescribed target
    return g


# --- OverlayReadStore: bulk row fetch + shared reduction (onya.store._relational) ---

async def _resolve_graph_pks(conn, names: list[str]) -> list[int]:
    if not names:
        raise ValueError('union()/match_across()/subgraph_across() need at least one name')
    gpks = []
    for name in names:
        gpk = await _graph_pk(conn, name)
        if gpk is None:
            raise KeyError(name)
        gpks.append(gpk)
    return gpks


async def _with_prefixes(conn, g: graph, gpks: list[int]) -> graph:
    '''Attach the named graphs' stored prefixes, folded in `names` order (first wins, warns on a
    clash, as chaining `graph.union()` would).'''
    for gpk in gpks:
        g.add_prefixes(await _read_prefixes(conn, gpk))
    return g


async def _build_union(conn, gpks: list[int]) -> graph:
    ident_rows = await conn.fetch(
        'SELECT ident_pk, id FROM onya_ident WHERE graph_pk = ANY($1::bigint[])', gpks)
    idents = [(r['ident_pk'], r['id']) for r in ident_rows]

    node_rows = await conn.fetch(
        'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ANY($1::bigint[])', gpks)
    nodes = [(r['node_pk'], r['ident_pk']) for r in node_rows]

    type_rows = await conn.fetch(
        'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
        ' JOIN onya_node n ON n.node_pk = nt.node_pk'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ANY($1::bigint[])', gpks)
    node_types = [(r['node_pk'], r['type_iri']) for r in type_rows]

    arows = await conn.fetch(
        'SELECT assertion_pk, kind, origin_node, origin_assertion, label, target_ident,'
        ' value, ident_pk, interp FROM onya_assertion WHERE graph_pk = ANY($1::bigint[])'
        ' ORDER BY assertion_pk', gpks)
    assertions = [
        (r['assertion_pk'], r['kind'], r['origin_node'], r['origin_assertion'], r['label'],
         r['target_ident'], r['value'], r['ident_pk'], r['interp'])
        for r in arows
    ]
    return rel.build_union(idents, nodes, node_types, assertions)


async def _fetch_overlay_rows(conn, gpk_to_name: dict[int, str]):
    '''Like ``_build_union``'s row fetch, but the assertion rows carry each row's source
    graph name (``build_overlay`` needs it for `key()`; ``build_union`` never does).'''
    gpks = list(gpk_to_name)
    ident_rows = await conn.fetch(
        'SELECT ident_pk, id FROM onya_ident WHERE graph_pk = ANY($1::bigint[])', gpks)
    idents = [(r['ident_pk'], r['id']) for r in ident_rows]

    node_rows = await conn.fetch(
        'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ANY($1::bigint[])', gpks)
    nodes = [(r['node_pk'], r['ident_pk']) for r in node_rows]

    type_rows = await conn.fetch(
        'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
        ' JOIN onya_node n ON n.node_pk = nt.node_pk'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ANY($1::bigint[])', gpks)
    node_types = [(r['node_pk'], r['type_iri']) for r in type_rows]

    arows = await conn.fetch(
        'SELECT assertion_pk, graph_pk, kind, origin_node, origin_assertion, label, target_ident,'
        ' value, ident_pk, interp FROM onya_assertion WHERE graph_pk = ANY($1::bigint[])'
        ' ORDER BY assertion_pk', gpks)
    assertions = [
        (r['assertion_pk'], gpk_to_name[r['graph_pk']], r['kind'], r['origin_node'], r['origin_assertion'],
         r['label'], r['target_ident'], r['value'], r['ident_pk'], r['interp'])
        for r in arows
    ]
    return idents, nodes, node_types, assertions


# --- canned transitive-reachability helper ------------------------------------------

async def reachable(store: PostgresStore, name: I | str, root: I | str,
                    label: I | str, max_hops: int) -> list:
    '''
    Transitive reachability from ``root`` following edges of ``label``, up to ``max_hops``,
    via a recursive CTE over ``onya_edge_hop``. PGQ in PG19 is fixed-depth only, so transitive
    traversals still mean a recursive CTE at this layer (quantified path patterns are expected
    in a later PostgreSQL release). Returns the list of reachable node ids (IRIs).
    '''
    async with store._pool.acquire() as conn:
        gpk = await _graph_pk(conn, str(name))
        if gpk is None:
            raise KeyError(str(name))
        rows = await conn.fetch(
            '''
            WITH RECURSIVE reach(ident_pk, depth) AS (
                SELECT ident_pk, 0 FROM onya_ident WHERE graph_pk = $1 AND id = $2
                UNION
                SELECT h.target_ident, r.depth + 1
                FROM reach r
                JOIN onya_edge_hop h ON h.source_ident = r.ident_pk AND h.label = $3
                WHERE r.depth < $4
            )
            SELECT DISTINCT i.id
            FROM reach r JOIN onya_ident i ON i.ident_pk = r.ident_pk
            WHERE r.depth > 0
            ''',
            gpk, str(root), str(label), int(max_hops))
    return [I(r['id']) for r in rows]
