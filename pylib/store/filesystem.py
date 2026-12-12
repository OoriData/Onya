# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.store.filesystem
'''
Filesystem store backend — one Onya Literate file per named graph.

This is the default backend and the executable specification the SQL backends are tested
against: ``put(merge=True)`` is literally *parse the existing file, union in memory via the
model's merge, re-serialize*, so a round trip through it is by construction indistinguishable
from an in-memory graph union. It doubles as the zero-dependency fake for downstream test
suites.

Layout: ``<root>/<slug>.onya`` where ``<slug>`` is a filesystem-safe, digest-suffixed
rendering of the graph IRI. The slug is *write-only* — the authoritative name is the file's
own ``@docheader`` ``@document``; on read we trust that, never the filename. ``.onya.md`` is
accepted on read (for Markdown-editor affordances); we always emit ``.onya``.

Concurrency posture: an OS lock (``flock``; ``msvcrt.locking`` on Windows) on a ``.lock``
sidecar, with bounded retry, serializes writers to a single graph file. The OS drops the lock
when its holder dies, so a killed writer never leaves a stale lock. This is a **testing and
small-tool backend**, not a contended one — for real concurrency reach for SQLite or PostgreSQL.
Writes are atomic (temp file + ``os.replace``).
'''

import asyncio
import contextlib
import hashlib
import io
import os
import re
import secrets
import time
from dataclasses import replace
from pathlib import Path

from amara.iri import I

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

from onya.graph import fold_prefixes, graph, warn_prefix_clashes
from onya.util import namespace_for_curie
from onya.query import DEFAULT_MIN_SCORE, normalize as query_normalize, search as query_search
from onya.serial.literate import LITERATE_SUFFIXES, LiterateParser, write as literate_write
from onya.store.exceptions import StoreError
from onya.store.base import combined_version, refuse_transient

# Deterministic slug: safe characters from the IRI, truncated, plus a short digest of the
# full IRI so distinct IRIs that sanitize to the same prefix never collide. Deterministic so
# the file for a name can be located directly, with a scan fallback for externally-renamed files.
_SAFE_RE = re.compile(r'[^A-Za-z0-9._-]+')
_SLUG_MAX = 80

# Docheader @document line, for cheaply reading a file's authoritative name without a full parse.
_DOC_RE = re.compile(r'^\s*\*\s*@document\s*:\s*(\S+)', re.MULTILINE)

_LOCK_RETRIES = 100
_LOCK_SLEEP = 0.02  # seconds between lock attempts (~2s bounded wait)


def _try_lock(fd: int) -> None:
    '''Take an exclusive lock on fd without waiting; raise OSError if another process holds it.'''
    if os.name == 'nt':
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _slug(name: str) -> str:
    safe = _SAFE_RE.sub('_', name).strip('_')[:_SLUG_MAX] or 'graph'
    digest = hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]
    return f'{safe}-{digest}'


def _url_to_root(url: str) -> Path:
    '''Turn a ``file:`` URL into a root directory path. Accepts ``file:/abs``, ``file:rel``,
    and ``file:///abs`` forms.'''
    raw = url.partition(':')[2]
    if raw.startswith('//'):  # file://host/path or file:///abs -> drop the authority slashes
        raw = raw[2:]
    if not raw:
        raise ValueError(f'file: URL {url!r} has no path')
    return Path(raw)


class FileStore:
    '''
    A directory of Onya Literate files, one per named graph. Satisfies ``GraphStore`` and
    ``SearchStore`` (in-process, over the parsed graph — no index). Does not satisfy
    ``AssertionStore`` or ``OverlayReadStore`` -- no pushdown is possible (a file must be
    parsed whole anyway). For a union across named graphs on this backend,
    compose ``get()`` + ``graph.union()`` (see ``OverlayReadStore``'s docstring).
    '''

    def __init__(self, root: Path):
        self.root = Path(root)

    # --- construction / lifecycle ---------------------------------------------------

    @classmethod
    async def from_url(cls, url: str) -> FileStore:
        root = _url_to_root(url)
        await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
        return cls(root)

    async def __aenter__(self) -> FileStore:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    # --- path helpers ---------------------------------------------------------------

    def _write_path(self, name: str) -> Path:
        return self.root / f'{_slug(name)}.onya'

    def _existing_path(self, name: str) -> Path | None:
        slug = _slug(name)
        for suffix in LITERATE_SUFFIXES:
            p = self.root / f'{slug}{suffix}'
            if p.exists():
                return p
        return None

    def _lock_path(self, name: str) -> Path:
        return self.root / f'{_slug(name)}.lock'

    # --- Onya Literate (de)serialization --------------------------------------------

    @staticmethod
    def _to_literate(g: graph, name: str, *, schema=None, nodebase=None, prefixes=None) -> str:
        out = io.StringIO()
        # Namespaces default to None -> a fully-explicit `<full-iri>` form, which round-trips
        # unconditionally. When an authored/seeded file already declares a convention, put()
        # threads it back through here so re-serialization stays compact and diff-clean.
        literate_write(g, out, document=str(name), schema=schema, nodebase=nodebase, prefixes=prefixes)
        return out.getvalue()

    # Internal parses read this backend's *own* serialization, where a bare block for a
    # target-only node is an expected, documented artifact (write() emits one) — not an
    # authoring slip. Silence the empty-block warning so get()/put() don't emit spurious
    # noise for a graph that legitimately references undescribed nodes.
    _reader = LiterateParser(warn_empty_blocks=False)

    @classmethod
    def _from_literate(cls, text: str) -> graph:
        g = graph()
        cls._reader.parse(text, g)
        return g

    @staticmethod
    def _merged_convention(schema, prefixes, incoming: dict | None, *, merge: bool):
        '''
        The (schema, prefixes, clashes) to write: the existing file's convention folded with the
        graph's own `prefixes` by the `graph.add_prefixes` rule (file's binding wins) under
        `merge`; under replace, the graph's prefixes when it has any, else the file's convention
        (a file must be written with *some* convention, and it's a serialization choice only).
        '''
        existing = dict(prefixes or {})
        if schema:
            existing['schema'] = namespace_for_curie(schema)
        if merge:
            additions, clashes = fold_prefixes(existing, incoming)
            merged = {**existing, **additions}
        else:
            merged, clashes = (dict(incoming) if incoming else existing), []
        out_schema = merged.pop('schema', None)
        if out_schema is not None:
            if schema and namespace_for_curie(schema) == namespace_for_curie(out_schema):
                out_schema = schema  # keep the file's own spelling of @schema
            elif not out_schema.endswith(('/', '#', '?')):
                out_schema += '/'   # bare names join by concatenation: needs its separator back
        return out_schema, merged, clashes

    def _existing_convention(self, name: str):
        '''
        Namespace convention (schema, nodebase, prefixes) declared by an existing stored file,
        or ``(None, None, None)`` if there is none — so a wholesale replace preserves an
        authored file's compact form instead of reverting it to explicit IRIs.
        '''
        existing = self._existing_path(name)
        if existing is None:
            return None, None, None
        with open(existing, encoding='utf-8') as f:
            r = self._reader.parse(f.read(), graph())
        return r.schema, r.nodebase, r.prefixes

    # --- locking (blocking; called inside to_thread) --------------------------------

    def _acquire_lock(self, name: str) -> tuple[Path, int]:
        lock = self._lock_path(name)
        for _ in range(_LOCK_RETRIES):
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o666)
            try:
                _try_lock(fd)
                # A releasing holder unlinks the file while still locking it: a lock won on that unlinked file
                # guards nothing, so it only counts if the path still names the file we locked.
                if os.path.samestat(os.fstat(fd), os.stat(lock)):
                    return lock, fd
            except OSError:  # held by another writer, or unlinked between our open and stat
                pass
            os.close(fd)  # also drops a lock won on an unlinked file
            time.sleep(_LOCK_SLEEP)
        raise StoreError(
            f'Could not acquire lock {lock} after {_LOCK_RETRIES} tries: another writer holds it '
            f'(this backend is not built for contended writers).'
        )

    @staticmethod
    def _release_lock(lock: Path, fd: int) -> None:
        if os.name == 'nt':  # Windows won't unlink a file that is open, so close first; a waiter that has it open
            os.close(fd)     # makes the unlink fail, and keeps the file, which is harmless
            with contextlib.suppress(OSError):
                lock.unlink()
        else:  # unlink while still holding the lock, so no waiter can win it on a file that is about to vanish
            with contextlib.suppress(FileNotFoundError):
                lock.unlink()
            os.close(fd)

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        # A name no one can predict, created exclusively (`O_EXCL` also refuses to follow a symlink planted at it), with
        # the default permissions a plain `open(..., 'w')` would give.
        tmp = path.with_name(f'{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            os.replace(tmp, path)  # atomic on POSIX and Windows for same-dir replace
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()  # don't leave a half-written temp file behind
            raise

    # --- blocking put implementation (runs in a worker thread) ----------------------

    def _put_blocking(self, name: str, g: graph, merge: bool) -> list:
        refuse_transient(g)  # before taking the lock: a view or a @transient graph must never be written
        lock, fd = self._acquire_lock(name)
        try:
            if merge:
                # "Parse existing, union in memory, re-serialize." The incoming graph is copied
                # through a serialize/parse round trip first, so (a) the caller's graph is never
                # mutated by union's reparenting, and (b) same-`@id` assertions across the two
                # sources go through the *model* union (Rule 1 merge) rather than the parser's
                # one-document repeated-`@id` guard.
                stored = graph()
                existing = self._existing_path(name)
                schema = nodebase = prefixes = None
                if existing is not None:
                    with open(existing, encoding='utf-8') as f:
                        r = self._reader.parse(f.read(), stored)
                    # Preserve the stored file's authoring convention across the round trip
                    # (keeps git diffs reviewable); a graph itself carries no convention.
                    schema, nodebase, prefixes = r.schema, r.nodebase, r.prefixes
                incoming = self._from_literate(self._to_literate(g, name))
                stored.union(incoming)
                schema, prefixes, clashes = self._merged_convention(schema, prefixes, g.prefixes, merge=True)
                text = self._to_literate(stored, name, schema=schema, nodebase=nodebase, prefixes=prefixes)
            else:
                g.validate_id_space()  # wholesale replace, but never persist an id-space collision
                schema, nodebase, prefixes = self._existing_convention(name)
                schema, prefixes, clashes = self._merged_convention(schema, prefixes, g.prefixes, merge=False)
                text = self._to_literate(g, name, schema=schema, nodebase=nodebase, prefixes=prefixes)
            self._atomic_write(self._write_path(name), text)
            return clashes
        finally:
            self._release_lock(lock, fd)

    # --- GraphStore -----------------------------------------------------------------

    async def put(self, name: I | str, g: graph, *, merge: bool = True) -> None:
        warn_prefix_clashes(await asyncio.to_thread(self._put_blocking, str(name), g, merge), stacklevel=2)

    async def get(self, name: I | str) -> graph:
        name = str(name)

        def _read() -> graph:
            path = self._existing_path(name)
            if path is None:
                raise KeyError(name)
            with open(path, encoding='utf-8') as f:
                return self._from_literate(f.read())

        return await asyncio.to_thread(_read)

    async def drop(self, name: I | str) -> None:
        name = str(name)

        def _drop() -> None:
            slug = _slug(name)
            removed = False
            for suffix in LITERATE_SUFFIXES:
                p = self.root / f'{slug}{suffix}'
                if p.exists():
                    p.unlink()
                    removed = True
            if not removed:
                raise KeyError(name)

        await asyncio.to_thread(_drop)

    # --- VersionedStore -------------------------------------------------------------

    async def version(self, name: I | str) -> str:
        '''The graph file's modification time (ns), size and inode. A write through the store changes it (every
        write replaces the file, so the inode changes too); so does an edit to the file by hand, which is the
        point of a file store. Two same-size writes inside one timestamp tick of a coarse filesystem that also
        reuse an inode would look alike: the token is a cheap check, not a guarantee.'''
        name = str(name)

        def _stat() -> str:
            path = self._existing_path(name)
            if path is None:
                raise KeyError(name)
            st = path.stat()
            return f'{st.st_mtime_ns}-{st.st_size}-{st.st_ino}'

        return await asyncio.to_thread(_stat)

    async def versions(self, names) -> str:
        return await combined_version(self, names)

    async def names(self):
        def _scan() -> list[str]:
            found: list[str] = []
            seen: set[str] = set()
            for suffix in LITERATE_SUFFIXES:
                for p in sorted(self.root.glob(f'*{suffix}')):
                    try:
                        text = p.read_text(encoding='utf-8')
                    except OSError:  # pragma: no cover - race with a concurrent drop
                        continue
                    m = _DOC_RE.search(text)
                    if m and m.group(1) not in seen:
                        seen.add(m.group(1))
                        found.append(m.group(1))
            return found

        for name in await asyncio.to_thread(_scan):
            yield I(name)

    # --- SearchStore (in-process: a file is parsed whole anyway) ----------------------

    async def _get_or_none(self, name: I | str) -> graph | None:
        try:
            return await self.get(name)
        except KeyError:
            return None

    async def search(self, name: I | str, query: str, *, labels=None, types=None, limit=None,
                     min_score: float = DEFAULT_MIN_SCORE, per_node: bool = True, normalize=None,
                     similarity=None) -> list:
        g = await self._get_or_none(name)
        if g is None:
            return []
        # Store-level labels/types are full IRIs (SearchStore contract); wrapping in `I` skips
        # CURIE/bare-name resolution against the parsed file's prefixes, matching the SQL backends.
        hits = query_search(g, query, labels=None if labels is None else [I(str(x)) for x in labels],
                            types=None if types is None else [I(str(t)) for t in types],
                            limit=limit, min_score=min_score, per_node=per_node,
                            normalize=normalize or query_normalize, similarity=similarity)
        return [replace(h, node=None, assertion=None) for h in hits]

    async def nodes_by_type(self, name: I | str, type_iri: I | str):
        g = await self._get_or_none(name)
        if g is None:
            return
        for n in g.typematch(I(str(type_iri))):
            yield n.id
