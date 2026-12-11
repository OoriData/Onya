# -*- coding: utf-8 -*-
# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.serial._literate_parse
'''
Internal implementation of the Onya Literate parser.

Public API is exposed via ``onya.serial.literate`` (``LiterateParser``, ``read``, ``write``,
``ParseResult``, ``SchemaPrefixConflict``). Import from there, not from this module.

Onya Literate, or Onya Lit, is a Markdown-based format.

see: the [Onya Literate format documentation](https://github.com/OoriData/Onya/blob/main/SPEC.md#onya-literate-serialization)
'''

import contextvars
import re
from bisect import bisect_right
import textwrap
import warnings
from dataclasses import dataclass, field
from enum import Enum

from amara import iri  # for absolutize & matches_uri_syntax

from onya import I, ONYA_BASEIRI, ONYA_NULL, LITERAL
from onya.graph import AssertionIdConflict, allowed, edge as edge_cls, node as node_cls
from onya.terms import (
    ONYA_AS, ONYA_DOCUMENT, ONYA_INTERP, ONYA_ORDERING, ONYA_SOURCE_REL, RESERVED_INTERP_NAMES, INTERP_NONE,
)
from onya.locations import Location, Locations, describe
from onya.util import join_namespace, namespace_for_curie

from pyparsing import (
    ParserElement, Literal, html_comment, Optional, Word, alphas, alphanums,
    Combine, MatchFirst, QuotedString, Regex, ZeroOrMore, White, Suppress,
    Group, DelimitedList, Forward, OneOrMore, rest_of_line, ParseBaseException
)  # pip install pyparsing
ParserElement.set_default_whitespace_chars(' \t')

URI_EXPLICIT_PAT = re.compile('<(.+)>', re.DOTALL)
# Compact CURIE: prefix:localName (prefix is a QName NCName; not an absolute IRI scheme)
CURIE_PAT = re.compile(r'^([A-Za-z][\w.\-]*):([^:]+)$')
# A node header `[…]` holds a set of types, whitespace-separated. `<…>` wrappers
# (explicit IRIs/CURIEs) are kept whole even if they contain whitespace.
TYPE_REF_PAT = re.compile(r'<[^>]*>|\S+')

SOURCE_REL = ONYA_SOURCE_REL


class value_type(Enum):
    '''
    Basic typing info for values (really just text vs node reference)
    '''
    TEXT_VAL = 1
    RES_VAL = 2
    UNKNOWN_VAL = 3


# For parse trees
@dataclass
class prop_info:
    indent: int = None      # 
    key: str = None         # 
    value: list = None      # 
    children: list = None   # 
    is_text_ref: bool = False  # True if this is a text reference (uses ::)
    is_edge: bool = False   # True if this is an edge (uses ->)
    multiline_text: str = None  # For storing multiline text content
    loc: int = None         # character offset in the parsed text where the bullet starts (for locations)


@dataclass
class doc_info:
    iri: str = None         # iri of the doc being parsed, itself
    nodebase: str = None    # used to resolve relative node IRIs
    schemabase: str = None  # used to resolve relative schema IRIs
    typebase: str = None    # used to resolve relative type IRIs 
    lang: str = None        # other IRI abbreviations
    iris: dict = None       # iterpretations of untyped values (e.g. string vs list of strs vs IRI)
    text_refs: dict = None  # text references defined with :name = """content"""
    pending_edges: list = None  # deferred (edge, target_id) links resolved after all @ids are known
    interp_defaults: dict = None  # docheader @interpretations: resolved label IRI -> interp IRI/_CANCEL
    interp_defaults_raw: list = None  # raw (label_str, interp_raw) pairs, resolved after header parse
    ordered_raw: list = None  # docheader @ordered: raw label names, resolved after header parse
    ordered: frozenset = frozenset()  # resolved label IRIs whose occurrences get an `@ordering` stamp
    partial_raw: list = None  # docheader @partial: raw node ids, resolved after header parse
    partial: dict = None  # resolved @partial node id -> whether it was undeclared before this read
    ordering_counts: dict = None  # (id(parent), label) -> occurrences seen so far (the next stamp is count + 1)
    ordering_seen: set = None  # (id(parent), label, kind, value): spots a repeated claim under an ordered label
    text: str = None        # the text the grammar saw: same line numbering as the source
    track: object = None    # a `_Tracker` when locations are being recorded, else None


class SchemaPrefixConflict(ValueError):
    '''Raised when ``schema:`` under ``@iri`` disagrees with top-level ``@schema``.'''


class InterpretationParseError(ValueError):
    '''
    Raised for `@as` / `@interpretations` authoring errors: a second `@as` on one
    property, or a repeated label within an `@interpretations` stanza. An *unknown*
    interpretation name is never an error — the IRI is recorded and travels with the data
    (see SPEC: @as).
    '''


class LiterateParseError(ValueError):
    '''
    Base for *friendly* Onya Literate parse diagnostics: a structural failure translated into
    an actionable message (which construct is at fault, and how to fix it) instead of
    pyparsing's raw ``Expected end of text`` / grammar dump. Subclasses `ValueError`, so
    existing ``except ValueError`` handlers keep working. See `EdgeArrowError` and
    `LiterateSyntaxError`.
    '''


class EdgeArrowError(LiterateParseError):
    '''
    Raised (in the default strict mode) when a list item uses a rightward arrow that is
    *not* a valid Onya edge connector — e.g. ``➡`` (U+27A1) or an ASCII ``=>`` where ``->``
    or ``→`` (U+2192) was meant. The message names the offending character and shows the
    corrected line for easy cut & paste. `LiterateParser(lenient_arrows=True)` accepts the
    stray arrow, warns, and parses on. See `BAD_EDGE_ARROWS`.
    '''


class LiterateSyntaxError(LiterateParseError):
    '''
    A structural parse failure rendered as an actionable message. It names the construct at
    fault — node header, node identifier, `[Type]` bracket, assertion, code fence, preamble
    prose — and, where it can, suggests the fix (e.g. `Capt. Doran` → `CaptDoran`). Falls
    back to a generic-but-clean message that still says what the parser expected, never the
    raw grammar dump. Like `EdgeArrowError` it is gated on an *actual* parse failure, so it
    never fires on valid input. Carries `lineno`, `line`, and a `category` slug for callers.
    '''
    def __init__(self, message, *, lineno=None, line=None, category=None):
        super().__init__(message)
        self.lineno = lineno
        self.line = line
        self.category = category


# Sentinel for the reserved bare name `none`: it names no interpretation. Its only role is
# to cancel a docheader default on one property (precedence: inline `@as` > docheader >
# nothing); it is never stored, so a property resolving to `_CANCEL` keeps `interp` unset.
class _Cancel:
    def __repr__(self):
        return '<interp none>'


_CANCEL = _Cancel()


def _resolve_interp(raw, doc: doc_info):
    '''
    Resolve an interpretation name (the RHS of `@as` or an `@interpretations` line) to an
    IRI, or to `_CANCEL` for the bare name `none`. Reserved bare names resolve into the
    Onya interpretation vocabulary; everything else resolves through the document's IRI
    machinery (absolute IRIs pass through, `@iri` abbreviations apply). An unknown name is
    not an error — the IRI is recorded regardless.
    '''
    name = str(raw).strip()
    if name == INTERP_NONE:
        return _CANCEL
    if name in RESERVED_INTERP_NAMES:
        return ONYA_INTERP(name)
    # Non-reserved: an IRI reference. base=None so absolute IRIs and CURIEs pass through
    # without being joined to a node/schema base (an interpretation is not a schema label).
    return expand_iri(name, None, doc=doc)


def _resolve_interp_defaults(doc: doc_info) -> None:
    '''
    Resolve a docheader `@interpretations` stanza's raw (label, interp-name) pairs into
    `doc.interp_defaults` (resolved label IRI -> interp IRI or `_CANCEL`). Labels resolve
    against `@schema` exactly as assertion labels do; interp names resolve as `@as` does.
    A repeated resolved label within the stanza is a parse error.
    '''
    if not doc.interp_defaults_raw:
        return
    doc.interp_defaults = {}
    for label_raw, interp_raw in doc.interp_defaults_raw:
        label_iri = expand_iri(label_raw, doc.schemabase, doc=doc)
        if label_iri in doc.interp_defaults:
            raise InterpretationParseError(
                f'Duplicate label {str(label_iri)!r} in @interpretations stanza'
            )
        doc.interp_defaults[label_iri] = _resolve_interp(interp_raw, doc)


class NamespaceBaseError(ValueError):
    '''Raised when a bare-name base (``@nodebase``/``@schema``/``@typebase``) lacks a
    trailing separator (``/``, ``#``, or ``?``) and would mint mashed IRIs.'''


# Bare node ids / labels / types concatenate onto these bases (see ``_lexical_join``),
# so a base must end in one of these or base and local name silently mash together.
_NAMESPACE_BASE_TERMINATORS = ('/', '#', '?')


def _check_namespace_bases(doc: doc_info, *, strict: bool) -> None:
    '''
    Validate the document's bare-name bases end in a separator.

    Unlike ``@iri`` CURIE prefixes (which get RDF/XML separator insertion via
    ``join_namespace``), ``@nodebase`` / ``@schema`` / ``@typebase`` join bare node
    ids, labels, and types by pure concatenation (``_lexical_join``). A base lacking a
    trailing ``/``, ``#``, or ``?`` therefore mints mashed IRIs — e.g.
    ``@nodebase https://ex.org/g`` + ``Node`` -> ``https://ex.org/gNode``.

    Strict (the default since 0.7.0) raises ``NamespaceBaseError``; ``strict=False`` only emits a
    ``DeprecationWarning`` and carries on with the mashing base. Only explicitly-declared
    bases are checked — the ``@nodebase`` -> ``@document`` fallback is out of scope, since
    ``@document`` is an identity IRI that conventionally carries no trailing separator.
    '''
    for name, base in (('@nodebase', doc.nodebase),
                       ('@schema', doc.schemabase),
                       ('@typebase', doc.typebase)):
        if not base or base.endswith(_NAMESPACE_BASE_TERMINATORS):
            continue
        msg = (
            f'{name} base {base!r} does not end in a separator (`/`, `#`, or `?`). '
            f'Onya joins bare node ids, labels, and types to this base by concatenation, '
            f'so it will mint mashed IRIs such as {base + "Local"!r}. Add a trailing `/` '
            f'(or `#`/`?`).'
        )
        if strict:
            raise NamespaceBaseError(msg)
        warnings.warn(
            msg + ' (accepted only because strict_namespace_bases=False.)',
            DeprecationWarning, stacklevel=2,
        )


def ensure_namespace_separator(name: str, base: str | None, *, strict: bool) -> str | None:
    '''
    Return `base` guaranteed to end in a bare-name separator (`/`, `#`, or `?`), for *emitting*
    a `@nodebase`/`@schema`/`@typebase` directive that round-trips.

    Bare node ids, labels, and types join their base by pure concatenation, so a separator-less
    base would mint mashed IRIs on reparse (`…/vocab` + `title` -> `…/vocabtitle`). This is the
    write-side counterpart of `_check_namespace_bases`: a base lacking a separator is normalized
    by appending `/` and — unless `strict` — a `UserWarning` is emitted; `strict=True` raises
    `NamespaceBaseError`. A falsy or already-terminated base is returned unchanged.
    '''
    if not base or base.endswith(_NAMESPACE_BASE_TERMINATORS):
        return base
    msg = (
        f'{name} base {base!r} does not end in a separator (`/`, `#`, or `?`); bare names join '
        f'by concatenation, so emitting it as-is would mint mashed IRIs such as '
        f'{base + "Local"!r}.'
    )
    if strict:
        raise NamespaceBaseError(msg)
    warnings.warn(
        msg + f' Normalizing to {base + "/"!r} so the output round-trips.',
        UserWarning, stacklevel=3,
    )
    return base + '/'


def _warn_base_alias() -> None:
    '''`@base` is the old spelling of `@nodebase`; FutureWarning so a file's author sees it by default.'''
    warnings.warn(
        '`@base` is deprecated; write `@nodebase` instead (same meaning). `@base` will be removed in Onya 0.8.0.',
        FutureWarning, stacklevel=2,
    )


def _register_iri_prefix(doc: doc_info, prefix: str, uri: str | None) -> None:
    if uri is None:
        return
    if doc.iris is None:
        doc.iris = {}
    uri_norm = uri if uri.endswith('#') else namespace_for_curie(uri)
    if prefix == 'schema':
        if doc.schemabase:
            expected = namespace_for_curie(doc.schemabase)
            if uri_norm != expected:
                raise SchemaPrefixConflict(
                    f'@iri prefix `schema` ({uri!r}) does not match @schema ({doc.schemabase!r}); '
                    f'after normalization: {uri_norm!r} vs {expected!r}'
                )
        doc.iris['schema'] = uri_norm
    else:
        doc.iris[prefix] = uri_norm


def _sync_schema_prefix(doc: doc_info) -> None:
    '''Register ``schema`` in ``doc.iris`` from ``@schema``; raise if ``@iri`` disagrees.'''
    if not doc.schemabase:
        return
    if doc.iris is None:
        doc.iris = {}
    canonical = namespace_for_curie(doc.schemabase)
    if 'schema' in doc.iris and doc.iris['schema'] != canonical:
        raise SchemaPrefixConflict(
            f'@iri prefix `schema` ({doc.iris["schema"]!r}) does not match '
            f'@schema ({doc.schemabase!r}); after normalization: '
            f'{doc.iris["schema"]!r} vs {canonical!r}'
        )
    doc.iris['schema'] = canonical


@dataclass
class value_info:
    verbatim: int = None    # Literal value input text
    typeindic: int = None   # Value type indicator (from value_type enum)
    inline_id: str = None   # `[=name]` suffix: sugar for a nested `@id: name` (see SPEC: Assertion Identifiers)


class _Header(str):
    '''A node header's `#` marks, remembering the character offset where the header starts.'''
    loc: int = None


def _make_header(string, location, tokens):
    h = _Header(tokens[0])
    h.loc = location
    return h


class _Tracker:
    '''
    Records where each node and assertion of one parse was written, into a `Locations` table.
    `text` is what the grammar parsed (tab-expanded and continuation-folded, which keeps its line
    numbering identical to the source); `lines` are the source's own lines, for `Location.line`.
    '''
    def __init__(self, source_text: str, parsed_text: str, source: str | None):
        self.lines = source_text.split('\n')
        self.starts = [0]  # character offset where each line starts
        for ln in parsed_text.split('\n')[:-1]:
            self.starts.append(self.starts[-1] + len(ln) + 1)
        self.source = source
        self.table = Locations()

    def add(self, obj, loc: int | None, doc: doc_info, *, first: bool = False) -> None:
        if loc is None:
            return
        lineno = bisect_right(self.starts, loc)
        line = self.lines[lineno - 1] if lineno <= len(self.lines) else ''
        self.table.add(obj, Location(doc.iri, lineno, line, self.source), first=first)


def _lineno_of(doc: doc_info, loc: int | None) -> int | None:
    '''The line number of character offset `loc` in the text being parsed, or None when unknown.'''
    if loc is None or doc.text is None:
        return None
    return doc.text.count('\n', 0, loc) + 1


def _line_note(doc: doc_info, loc: int | None) -> str:
    '''` (line N)` for offset `loc`, or '' when unknown.'''
    n = _lineno_of(doc, loc)
    return f' (line {n})' if n is not None else ''


class _InlineId(str):
    '''The name from an inline `[=name]` assertion-id suffix (parse-time marker only).'''


# Trailing `[=name]` on an unquoted value: the value must be non-empty and separated by whitespace,
# so a value that is itself `[=x]` stays literal text (quote a value to keep a literal `[=x]` suffix).
_INLINE_ID_SUFFIX = re.compile(r'^(.*\S)\s+\[=([^\]\s]+)\]$')


def _strip_trailing_comments(value: str) -> str:
    '''
    `value` without its trailing HTML comments. Comments never appear in the graph (SPEC: Comments); quoted and
    `<IRI>` values already drop theirs in the grammar, but a rest-of-line value kept them.

    Linear in the length of `value`. The regex this replaces, `(?:\\s*<!--.*?-->)+\\s*$`, rescanned to the end of the
    string from every `<!--`, so a line of unclosed `<!--`s took quadratic time (a parser hang on untrusted input).
    Same result: when the value ends in `-->` (ignoring trailing whitespace), everything from the first `<!--`
    that leaves room for a closing `-->` after it, and the whitespace before it, goes.
    '''
    end = len(value.rstrip())
    if not value.startswith('-->', end - 3):
        return value
    start = value.find('<!--')
    if start == -1 or start + 7 > end:  # `<!--` and `-->` need 7 characters, and a later `<!--` has less room
        return value
    return value[:start].rstrip()

@dataclass
class ParseResult:
    '''
    Result of parsing an Onya Literate document.

    The namespace fields (`schema`, `nodebase`, `typebase`, `prefixes`) surface the docheader
    convention the document declared, so a consumer can re-serialize with the *same* compact
    form via `write(..., schema=r.schema, nodebase=r.nodebase, prefixes=r.prefixes)` — the
    honest alternative to guessing a convention from a graph, which holds only full IRIs.
    `prefixes` is the `@iri` map excluding the auto-registered `schema` entry (matching
    `write`'s `prefixes` parameter). Each is `None`/empty when the document did not declare it.
    '''
    doc_iri: str | None
    graph: object
    nodes_added: set
    schema: str | None = None
    nodebase: str | None = None
    typebase: str | None = None
    prefixes: dict | None = None
    # References this read made to nodes that nothing has declared (see `Dangling`)
    dangling: list = field(default_factory=list)
    # Labels the docheader's `@ordered` stanza named (resolved IRIs), to hand back to `write(ordered=...)`
    ordered: frozenset = frozenset()
    # Where each node and assertion this read created was written; None unless the read was made with
    # `track_locations=True`. Index it with the object: `r.locations[assertion]`.
    locations: object = None


@dataclass
class Dangling:
    '''
    An edge whose target no one declared: the id appears only as a target, never as a node block
    (nor via `graph.node()`). `target` is the id, `edge` the offending edge (so `edge.label` and its
    origin are at hand), and `source` the id of the node it hangs off, however deeply nested.
    '''
    target: object
    edge: object
    location: Location | None = None  # where the edge was written, when the read tracked locations

    @property
    def lineno(self) -> int | None:
        return self.location.lineno if self.location is not None else None

    @property
    def label(self):
        return self.edge.label

    @property
    def source(self):
        o = self.edge.origin
        while hasattr(o, 'origin'):  # nested under assertions: climb to the owning node
            o = o.origin
        return o.id

    def __str__(self):
        return f'{self.source} --{self.label}--> {self.target} {describe(self.location)}'


def undeclared_refs(refs, allow=None, locations=None) -> list[Dangling]:
    '''
    The `Dangling` entries among edges `refs` whose targets are still undeclared and not in `allow`.
    `locations` (a `Locations`, or anything with `.get`) supplies where each edge was written.
    '''
    ok = allowed(allow)
    return [Dangling(e.target.id, e, locations.get(e) if locations is not None else None) for e in refs
            if isinstance(e.target, node_cls) and not e.target.declared and not ok(e.target.id)]


class LiterateParser:
    '''
    Onya Literate parser with configurable behavior.

    The classic `parse()` function remains available for backwards compatibility,
    but new behavior flags are supported via this class.
    '''
    def __init__(self, *, document_source_assertions: bool = False, encoding: str = 'utf-8',
                 strict_namespace_bases: bool = True,
                 warn_implicit_doc_ids: bool = False,
                 warn_empty_blocks: bool = True,
                 lenient_arrows: bool = False,
                 track_locations: bool = False):
        '''
        document_source_assertions -- if set, add @source sub-properties on created assertions,
            including nested assertions but excluding document header declarations
        encoding -- character encoding used in processing the input text (defaults to UTF-8)
        strict_namespace_bases -- raise NamespaceBaseError (the default) when an explicit
            @nodebase/@schema/@typebase lacks a trailing separator (`/`, `#`, or `?`).
            Pass False to accept it with a DeprecationWarning instead (the pre-0.7.0 behavior).
        warn_implicit_doc_ids -- if set, emit a warning each time a
            relative node id is resolved off @document (the @nodebase fallback) using an
            implicit `#` separator. Off by default: that resolution is a silent
            serialization rule. See `_resolve_node_id`.
        warn_empty_blocks -- if set (default), warn when a node block has neither a type
            nor any assertions: such a block contributes nothing to the model beyond
            ensuring its node id exists. On by default since an empty block is usually an
            authoring or round-trip artifact; pass False to silence.
        lenient_arrows -- controls handling of a stray rightward arrow used where an edge
            connector was meant (e.g. `* knows ➡ B`, or ASCII `=>` / `-->`). Default False:
            such a line raises `EdgeArrowError`, naming the character and showing the
            corrected line. If set, the stray arrow is accepted as an edge, a warning is
            emitted, and parsing continues. Valid edge arrows remain only `->` and `→`.
        track_locations -- if set, record where each node and assertion was written: the parse
            result's `locations`, and `graph.locate()`. Off by default, when it costs nothing.
        '''
        self.track_locations = track_locations
        self.document_source_assertions = document_source_assertions
        self.encoding = encoding
        self.strict_namespace_bases = strict_namespace_bases
        self.warn_implicit_doc_ids = warn_implicit_doc_ids
        self.warn_empty_blocks = warn_empty_blocks
        self.lenient_arrows = lenient_arrows

    def parse(self, lit_text, graph_obj=None, *, encoding: str | None = None,
              merge: bool = False, source: str | None = None) -> ParseResult:
        '''
        Parse Onya Literate source text

        - If `graph_obj` is provided, assertions are added to it. Parsing does not merge:
          overlapping assertions accumulate as distinct occurrences until the caller
          explicitly invokes `graph_obj.merge()`.
        - If `graph_obj` is None, a new `onya.graph.graph` is created
        - `merge` -- convenience: when True, call `graph_obj.merge()` once after parsing
          (collapsing duplicate assertions per the SPEC identity rules). Defaults to False,
          preserving the on-demand, never-ambient default; it is purely a one-call
          shorthand for the common parse-then-merge workflow.
        - `source` -- a name for the text (e.g. its file path), recorded in tracked locations

        Returns: `ParseResult(doc_iri, graph, nodes_added)`
        '''
        if graph_obj is None:
            # Lazy import to avoid circular dependency concerns
            from onya.graph import graph as graph_cls
            graph_obj = graph_cls()

        nodes_before = set(getattr(graph_obj, 'nodes', {}).keys()) if hasattr(graph_obj, 'nodes') else set(graph_obj)

        doc = doc_info()
        doc.iris = {}  # Initialize the iris dictionary
        doc.text_refs = {}  # Initialize the text references dictionary
        doc.pending_edges = []  # Edge targets are resolved after all @id declarations are seen
        doc.ordering_counts, doc.ordering_seen = {}, set()  # for the docheader's @ordered stamping

        source_text = lit_text
        lit_text, folded = _fold_continuations(_expand_structural_tabs(lit_text))
        doc.text = lit_text  # same line numbering as the source (folding blanks lines, never removes them)
        if self.track_locations:
            doc.track = _Tracker(source_text, lit_text, source)
        token = _FOLDED.set(folded)
        try:
            parsed = self._parse_string(lit_text)
        finally:
            _FOLDED.reset(token)

        # First pass: collect all text reference definitions
        for item in parsed:
            if isinstance(item, tuple) and item[0] == 'text_ref_def':
                ref_name, ref_content = item[1], item[2]
                doc.text_refs[ref_name] = str(ref_content)

        # Second pass: process node blocks (edge targets are deferred, not resolved yet)
        for item in parsed:
            if not (isinstance(item, tuple) and item[0] == 'text_ref_def'):
                process_nodeblock(item, graph_obj, doc, self)

        # Third pass: resolve deferred edge targets now that every @id is known. A target
        # id matching a registered assertion @id links to that assertion; otherwise it is a
        # node id (an existing node, else a freshly-minted one).
        _resolve_pending_edges(graph_obj, doc)
        # A @partial node's block here doesn't declare it: it stays as undeclared as it was before this read
        for nid, was_stub in (doc.partial or {}).items():
            if nid not in graph_obj.assertion_ids:
                (graph_obj[nid] if nid in graph_obj else graph_obj.node(nid))._stub = was_stub
        # Taken before any merge: each reference in the text counts, even ones merge later collapses
        locations = doc.track.table if doc.track else None
        dangling = undeclared_refs((e for e, _ in (doc.pending_edges or ())), locations=locations)

        # Parse-time collision: an @id shares the node id space, so it must not equal any node id.
        assertion_ids = getattr(graph_obj, 'assertion_ids', {})
        node_ids = getattr(graph_obj, 'nodes', {})
        collisions = set(assertion_ids) & set(node_ids)
        if collisions:
            raise AssertionIdConflict(
                f'Assertion id(s) collide with node id(s): {sorted(map(str, collisions))}'
            )

        # Parsing does NOT merge by default: duplicate/overlapping assertions accumulate as
        # distinct occurrences until a consumer calls `graph.merge()` — merge is on-demand,
        # never ambient (consistent with the interpretation layer). The `merge` flag is an
        # opt-in shorthand for the common parse-then-merge workflow, nothing more.
        if merge:
            graph_obj.merge()

        nodes_after = set(getattr(graph_obj, 'nodes', {}).keys()) if hasattr(graph_obj, 'nodes') else set(graph_obj)
        nodes_added = nodes_after - nodes_before

        # Surface the docheader namespace convention so consumers can re-serialize compactly.
        # `doc.iris` includes the auto-registered `schema` entry; exclude it (schema travels
        # separately, matching write()'s `prefixes` parameter).
        prefixes = {k: v for k, v in (doc.iris or {}).items() if k != 'schema'}
        # The graph keeps the full map (schema included) as its non-canonical `prefixes`, so
        # accessors and queries can take CURIEs / bare names. Parsing into an existing graph
        # folds them in with the same clash rule as `graph.union` (existing binding wins).
        if hasattr(graph_obj, 'add_prefixes'):
            graph_obj.add_prefixes(doc.iris)
        if locations is not None and hasattr(graph_obj, '_track_locations'):
            graph_obj._track_locations(locations)
        return ParseResult(doc.iri, graph_obj, nodes_added,
                           schema=doc.schemabase, nodebase=doc.nodebase,
                           typebase=doc.typebase, prefixes=prefixes,
                           ordered=doc.ordered, dangling=dangling, locations=locations)

    def _parse_string(self, lit_text):
        '''
        Run the grammar, converting a stray-edge-arrow failure into either a friendly
        `EdgeArrowError` (default) or a warn-and-continue reparse (`lenient_arrows`).

        A wrong rightward arrow (`➡`, `=>`, ...) always makes pyparsing fail, and it reports
        the offending list item as the failing line (`exc.line`) — so we only look for a bad
        arrow *there*, gated on an actual failure. That means arrows sitting harmlessly inside
        a property value never trigger this (those lines parse fine), and any failure whose
        line holds no known bad arrow is handed to `_diagnose_syntax` for a friendly message.
        '''
        text = lit_text
        # Bound the lenient reparse loop: each pass fixes one line, so line-count+1 is ample.
        for _ in range(text.count('\n') + 2):
            try:
                return node_seq.parse_string(text, parse_all=True)
            except ParseBaseException as exc:
                match = _BAD_ARROW_RE.search(_outside_comments(exc.line or ''))
                if match is None:
                    # Not an arrow slip — translate the raw failure into an actionable message.
                    raise _diagnose_syntax(exc) from exc
                arrow = match.group(0)
                corrected = _fix_arrows(exc.line)
                if not self.lenient_arrows:
                    raise EdgeArrowError(
                        f'line {exc.lineno}: {_describe_bad_arrow(arrow)} is not a valid Onya '
                        f"edge arrow. Use '->' or '→' (U+2192) instead. Corrected line:\n"
                        f'    {corrected.strip()}'
                    ) from exc
                # Lenient: warn, rewrite every bad arrow on the failing line, and reparse.
                warnings.warn(
                    f'line {exc.lineno}: {_describe_bad_arrow(arrow)} used as an edge arrow; '
                    "treating it as '->'. Prefer '->' or '→' (U+2192).",
                    stacklevel=3,
                )
                lines = text.split('\n')
                lines[exc.lineno - 1] = _fix_arrows(lines[exc.lineno - 1])
                text = '\n'.join(lines)
        # Reached only if lenient rewrites never converge; surface a friendly diagnostic.
        try:
            return node_seq.parse_string(text, parse_all=True)
        except ParseBaseException as exc:
            raise _diagnose_syntax(exc) from exc

    def _node_base(self, doc: doc_info) -> str | None:
        '''
        Base used for resolving relative node IDs. Defaults to @document if
        @nodebase is not specified.
        '''
        return doc.nodebase or doc.iri

    def _type_base(self, doc: doc_info) -> str | None:
        '''
        Base used for resolving relative type IRIs. Defaults to @schema if
        @typebase is not specified.

        @typebase is for less common cases where types need a different base IRI
        than properties. In most cases, @schema alone suffices for both properties
        and types.
        '''
        return doc.typebase or doc.schemabase

    def _maybe_add_source(self, assertion_obj, doc: doc_info):
        '''
        Optionally add @source sub-property to assertions for provenance.
        '''
        if not self.document_source_assertions:
            return
        if not doc.iri:
            return
        # Properties are string-valued in core Onya; store source IRI as string.
        assertion_obj.add_property(SOURCE_REL, doc.iri)


def _make_tree(string, location, tokens):
    '''
    Parse action to return a parsed tree node from tokens
    '''
    return prop_info(indent=len(tokens[0]), key=tokens[1],
                        value=tokens[2], children=None, loc=location)


def _make_edge_tree(string, location, tokens):
    '''
    Parse action to return a parsed tree node for edges (->)
    '''
    return prop_info(indent=len(tokens[0]), key=tokens[1],
                        value=tokens[2], children=None, is_edge=True, loc=location)


def _make_value(string, location, tokens):
    '''
    Parse action to make sure the right type of value is created during parse
    '''
    val = tokens[0]
    inline_id = next((str(t) for t in tokens[1:] if isinstance(t, _InlineId)), None)
    # Must check IRI first, since it is a subclass of str
    if isinstance(val, I):
        typeindic = value_type.RES_VAL
    elif isinstance(val, LITERAL):
        typeindic = value_type.TEXT_VAL
        folded = _FOLDED.get()
        if folded and str(val) in folded:  # an indented-continuation value (see `_fold_continuations`)
            val = LITERAL(folded[str(val)])
    elif isinstance(val, str):
        val = _strip_trailing_comments(val).strip()
        typeindic = value_type.UNKNOWN_VAL
        if (m := _INLINE_ID_SUFFIX.match(val)) is not None:  # unquoted value with a `[=name]` suffix
            val, inline_id = m.group(1), m.group(2)

    return value_info(verbatim=val, typeindic=typeindic, inline_id=inline_id)


def literal_parse_action(toks):
    '''
    Parse action to coerce to literal value
    '''
    return LITERAL(toks[0])


def iriref_parse_action(toks):
    '''
    Parse action to coerce to IRI reference value
    '''
    return I(toks[0])

RIGHT_ARROW     = Literal('->') | Literal('→')  # U+2192
HEADER_MARK     = Word('#').set_parse_action(_make_header)
DOUBLE_COLON    = Literal('::')  # For text references

# Rightward arrows commonly typed by mistake in place of the edge connector. The only valid
# edge arrows are ASCII `->` and `→` (U+2192); anything here is a near-miss we can name back
# to the author. Keyed by the literal token → (human name, codepoint label or None for ASCII).
BAD_EDGE_ARROWS = {
    '➡': ('Black Rightwards Arrow', 'U+27A1'),
    '⟶': ('Long Rightwards Arrow', 'U+27F6'),
    '↦': ('Rightwards Arrow from Bar', 'U+21A6'),
    '⇨': ('Rightwards White Arrow', 'U+21E8'),
    '➔': ('Heavy Wide-Headed Rightwards Arrow', 'U+2794'),
    '➜': ('Heavy Round-Tipped Rightwards Arrow', 'U+279C'),
    '➝': ('Heavy Rightwards Arrow', 'U+279D'),
    '⇒': ('Rightwards Double Arrow', 'U+21D2'),
    '⟹': ('Long Rightwards Double Arrow', 'U+27F9'),
    '⇢': ('Rightwards Dashed Arrow', 'U+21E2'),
    '⭢': ('Rightwards Arrow', 'U+2B62'),
    '=>': ('ASCII fat arrow', None),
    '-->': ('ASCII long arrow', None),
}
# Longest tokens first so `-->` wins over any `->`-like prefix scan (matters for the sub()).
_BAD_ARROW_RE = re.compile('|'.join(re.escape(a) for a in sorted(BAD_EDGE_ARROWS, key=len, reverse=True)))


def _comment_spans(line: str):
    '''`(start, end)` of each HTML comment in `line`, in order (an unclosed `<!--` is not one). Linear: after a
    `<!--` with no `-->` after it, no later `<!--` can have one either, so the scan stops.'''
    i = 0
    while (a := line.find('<!--', i)) != -1:
        if (b := line.find('-->', a + 4)) == -1:
            return
        yield a, b + 3
        i = b + 3


def _outside_comments(line: str) -> str:
    '''`line` with its HTML comments blanked, so a comment's closing `-->` is never read as an arrow.'''
    out, last = [], 0
    for a, b in _comment_spans(line):
        out += [line[last:a], ' ' * (b - a)]
        last = b
    return ''.join(out) + line[last:]


def _fix_arrows(line: str) -> str:
    '''Rewrite stray arrows to `->`, leaving HTML comments (and their `-->`) intact.'''
    out, last = [], 0
    for a, b in _comment_spans(line):
        out += [_BAD_ARROW_RE.sub('->', line[last:a]), line[a:b]]
        last = b
    return ''.join(out) + _BAD_ARROW_RE.sub('->', line[last:])


def _describe_bad_arrow(arrow: str) -> str:
    '''Render an offending arrow as ``'➡' (U+27A1 Black Rightwards Arrow)`` for a message.'''
    name, codepoint = BAD_EDGE_ARROWS[arrow]
    inner = f'{codepoint} {name}' if codepoint else name
    return f'{arrow!r} ({inner})'


def _diagnose_syntax(exc) -> LiterateSyntaxError:
    '''
    Translate a pyparsing failure into a `LiterateSyntaxError` with an actionable message.

    Keyed on the failing line (`exc.line`, which pyparsing reports as the first *unconsumed*
    line — reliably the actual offending line for the malformations LLMs produce). Recognizes
    the common slips (a spaced node id, an unclosed `[Type]`, a stray/malformed assertion, a
    Markdown code fence, preamble prose) and always returns a clean message — falling back to
    a generic one that still names what the parser expected, never the raw grammar dump. The
    original exception is chained via ``raise ... from exc`` at the call site.
    '''
    lineno = getattr(exc, 'lineno', None)
    raw = getattr(exc, 'line', '') or ''
    stripped = raw.strip()
    where = f'line {lineno}' if lineno else 'input'

    def err(msg, category):
        return LiterateSyntaxError(msg, lineno=lineno, line=raw, category=category)

    if not stripped:
        return err(f'{where}: unexpected end of input, or a blank where an Onya Literate block '
                   'was expected. A file must begin with a `# @docheader` block.', 'empty')

    # Markdown code fence wrapping the graph (a frequent LLM output artifact)
    if stripped.startswith('```') or stripped.startswith('~~~'):
        return err(f'{where}: found a Markdown code fence ({stripped[:8]!r}). Onya Literate *is* '
                   'Markdown — do not wrap it in a code fence; remove the opening and closing '
                   'fence lines.', 'code-fence')

    # Node header line: `# NodeID [Type ...]`
    if stripped.startswith('#'):
        rest = stripped.lstrip('#').strip()
        if '[' in rest and ']' not in rest:
            id_guess = rest.split('[', 1)[0].strip() or 'NodeID'
            return err(f'{where}: node header is missing the closing `]` on its type list: '
                       f'`{stripped}`. Types go in brackets, e.g. `# {id_guess} [Person]`.',
                       'type-bracket')
        id_part = rest.split('[', 1)[0].strip()
        if id_part and any(c.isspace() for c in id_part):
            # Build a clean single-token suggestion: drop spaces and punctuation (incl. the
            # stylistically-odd `.`), keeping the slug chars `_`/`-`. `Capt. Doran` -> `CaptDoran`.
            suggestion = re.sub(r'[^A-Za-z0-9_-]', '', id_part) or 'NodeID'
            return err(f'{where}: a node identifier must be a single token with no spaces; got '
                       f'`{id_part}`. Use e.g. `{suggestion}` as the id (it resolves against '
                       '@nodebase) and put the human-readable name in a `* name:` property.',
                       'node-id-space')
        # Header shape not obviously wrong — fall through to the generic message below.

    # Assertion line: property / edge / text reference
    elif stripped.startswith('*'):
        return err(f'{where}: could not parse the assertion `{stripped}`. An assertion must be '
                   '`* label: value`, `* label -> Target`, or `* label:: textref`, and must sit '
                   'under a `# NodeID [Type]` header. Check for a missing `:` or `->`, or a stray '
                   'character in the label.', 'assertion')

    # Anything else at block position: preamble prose, junk, etc.
    return err(f'{where}: unexpected content: `{stripped[:60]}`. Expected a node header '
               '(`# NodeID [Type]`), an assertion (`* label: value`), a text reference '
               '(`:name = \"\"\"…\"\"\"`), or the `# @docheader` block. A file must begin with '
               '`# @docheader` — remove any preamble or explanatory prose.', 'unexpected')

COMMENT         = html_comment  # Using HTML-style comments for cleaner markdown compatibility
OPCOMMENT       = Optional(COMMENT)
IDENT           = Word(alphas, alphanums + '_' + '-')
IDENT_KEY       = Combine(Optional('@') + IDENT).leave_whitespace()
# Compact CURIE as assertion label (must precede IRIREF, which would stop at the first colon)
CURIE_LABEL     = Regex(r'[A-Za-z][\w.\-]*:[A-Za-z][\w.\-]*')
# EXPLICIT_IRI    = QuotedString('<', end_quote_char='>')
QUOTED_STRING   = MatchFirst((QuotedString('"', esc_char='\\'), QuotedString("'", esc_char='\\'))) \
                    .set_parse_action(literal_parse_action)
# Triple-quoted strings for text references - handle multiline properly. Store the *inner*
# content (delimiters stripped): the value is the text, not `"""text"""`. Keeping the
# delimiters was a latent bug that also made the value un-round-trippable (a serializer
# cannot re-emit a value that embeds its own delimiters).
TRIPLE_QUOTED_STRING = Regex(r'"""([^"]*(?:"[^"]*)*?)"""', re.DOTALL) \
                        .set_parse_action(lambda tokens: LITERAL(tokens[0][3:-3]))
# See: https://rdflib.readthedocs.io/en/stable/_modules/rdflib/plugins/sparql/parser.html
IRIREF          = Regex(r'[^<>"{}|^`\\\[\]%s]*' % ''.join(
                        '\\x%02X' % i for i in range(33)
                    )) \
                    .set_parse_action(iriref_parse_action)
#REST_OF_LINE = rest_of_line.leave_whitespace()

blank_to_eol    = ZeroOrMore(COMMENT) + White('\n')
explicit_iriref = Combine(Suppress('<') + IRIREF + Suppress('>')) \
                    .set_parse_action(iriref_parse_action)
ASSERTION_LABEL = MatchFirst((explicit_iriref, CURIE_LABEL, IDENT_KEY, IRIREF))

# Text reference definition: :name = '''content'''
text_ref_def    = Suppress(':') + IDENT + Suppress('=') + TRIPLE_QUOTED_STRING

# Inline assertion id, `[=name]`, after a quoted or explicit-IRI value (same line only; an unquoted
# value's suffix is split off in `_make_value`). Sugar for a nested `@id: name`.
INLINE_ID       = Regex(r'\[=[^\]\s]+\]').set_whitespace_chars(' \t') \
                    .set_parse_action(lambda tokens: _InlineId(tokens[0][2:-1]))
value_expr      = ( explicit_iriref + Optional(INLINE_ID) + Suppress(ZeroOrMore(COMMENT)) ) \
                  | ( QUOTED_STRING + Optional(INLINE_ID) + Suppress(ZeroOrMore(COMMENT)) ) \
                  | rest_of_line
prop            = Optional(White(' \t').leave_whitespace(), '') + Suppress('*' + White()) + \
                    ASSERTION_LABEL + Suppress(':') + Optional(value_expr, None)
# Text reference property: label:: reference_name
prop_text_ref   = Optional(White(' \t').leave_whitespace(), '') + Suppress('*' + White()) + \
                    ASSERTION_LABEL + Suppress(DOUBLE_COLON) + Optional(IRIREF, None)
edge            = Optional(White(' \t').leave_whitespace(), '') + Suppress('*' + White()) + \
                    ASSERTION_LABEL + Suppress(RIGHT_ARROW) + Optional(value_expr, None)
# Optional so an assertion-less ("empty") node block parses; Group keeps propset present
# (as an empty result) for the fixed-arity unpack in process_nodeblock.
# Assertions are separated by a newline plus any number of blank (whitespace-only) lines: a blank
# line between bullets is an ordinary Markdown "loose list" and doesn't end the node block (the next
# block always starts with `#`, a text-ref definition with `:`, so there's no ambiguity). The
# delimiter stops right after a newline, leaving the next bullet's indentation for its own parse.
ASSERTION_SEP   = Regex(r'\n(?:[ \t]*\n)*').leave_whitespace()
propset         = Group(Optional(DelimitedList(prop_text_ref | prop | edge | COMMENT, delim=ASSERTION_SEP)))
# Trailing comments on a header line are ignored like any comment (same line only: they must not
# reach past the newline into the block's first assertion).
SAME_LINE_COMMENT = COMMENT.copy().set_whitespace_chars(' \t')
node_header = HEADER_MARK + Optional(IRIREF, None) + Optional(QuotedString('[', end_quote_char=']'), None) \
                + Suppress(ZeroOrMore(SAME_LINE_COMMENT))
node_block  = Forward()
node_block  << Group(node_header + White('\n').suppress() + Suppress(ZeroOrMore(blank_to_eol)) + propset)

# Start symbol - allow text reference definitions anywhere
node_seq    = OneOrMore(
                    Suppress(ZeroOrMore(blank_to_eol)) + \
                        (node_block | text_ref_def) + Optional(White('\n')).suppress() + \
                            Suppress(ZeroOrMore(blank_to_eol))
                    )
# Keep tabs: pyparsing otherwise expands every tab in the input (to 8-column stops), silently turning
# tabs *inside values* into spaces. Structural indentation is expanded beforehand, the Markdown way
# (`_expand_structural_tabs`).
node_seq.parse_with_tabs()

def _make_text_ref_tree(string, location, tokens):
    '''
    Parse action to return a parsed tree node for text references
    '''
    return prop_info(indent=len(tokens[0]), key=tokens[1],
                        value=tokens[2] if len(tokens) > 2 else None, children=None,
                        is_text_ref=True, loc=location)


def _make_text_ref_def(string, location, tokens):
    '''
    Parse action for text reference definitions
    '''
    return ('text_ref_def', tokens[0], tokens[1])


prop.set_parse_action(_make_tree)
prop_text_ref.set_parse_action(_make_text_ref_tree)
edge.set_parse_action(_make_edge_tree)
text_ref_def.set_parse_action(_make_text_ref_def)
value_expr.set_parse_action(_make_value)


# --- Markdown indented-text continuation (SPEC § Long Text) --------------------------------
#
# A property's value may continue on following lines indented at least 2 spaces past its bullet
# (the bullet's content column, as in Markdown), blank lines optional between them. The line-based
# grammar can't see that, so a pre-pass folds each continuation into its property line: the value
# becomes a quoted private-use sentinel, the continuation lines become blank lines (legal between
# bullets, and keeping line numbers exact for diagnostics), and `_make_value` swaps the sentinel for
# the real text. Everything downstream (`@as`, `@id`, `[=id]`, defaults, provenance) is unchanged.

_FOLDED: contextvars.ContextVar[dict | None] = contextvars.ContextVar('onya_folded_values', default=None)
_SENTINEL = '\ue000'  # private-use: never produced by a valid document's own quoted values
_BULLET_LINE = re.compile(r'^([ \t]*)\*[ \t]')
_PROP_HEAD = (Optional(White(' \t').leave_whitespace(), '') + Suppress('*' + White()) + ASSERTION_LABEL + ':') \
    .parse_with_tabs()  # offsets must index the raw line
_ASSERTION_LINE = (prop_text_ref | prop | edge).parse_with_tabs()


def _expand_structural_tabs(text: str) -> str:
    '''
    Expand tabs in each line's *leading* whitespace to 4-column stops, as Markdown does for block
    structure, so indentation (and hence nesting) is measured in columns. Tabs anywhere else are
    left alone, so a tab inside a value stays a tab, and so are the body lines of a `"""` text
    reference, which are value, not structure.
    '''
    lines = text.split('\n')
    in_textref = False
    for i, line in enumerate(lines):
        if in_textref:
            in_textref = '"""' not in line
            continue
        s = line.lstrip(' \t')
        if line[:1] not in (' ', '\t') and s.startswith(':') and s.count('"""') % 2 == 1:
            in_textref = True
            continue
        k = len(line) - len(s)
        if '\t' in line[:k]:
            lines[i] = line[:k].expandtabs(4) + s
    return '\n'.join(lines)


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(' \t'))


def _continuation_error(msg: str, lineno: int, line: str) -> LiterateSyntaxError:
    return LiterateSyntaxError(f'line {lineno}: {msg}', lineno=lineno, line=line, category='continuation')


def _classify_owner(line: str):
    '''
    `(first_value, inline_id, prefix)` for an unquoted property line whose value may continue;
    raises for an assertion that can't take a continuation; None if the line doesn't parse alone
    (the grammar reports it later).
    '''
    try:
        pi = _ASSERTION_LINE.parse_string(line, parse_all=True)[0]
    except ParseBaseException:
        return None
    if pi.is_edge:
        return 'an edge target is a node id, not text, so it can\'t continue on the next line'
    if pi.is_text_ref:
        return 'a `::` text reference already names its whole value'
    if pi.value is not None and pi.value.typeindic != value_type.UNKNOWN_VAL:
        return ('a quoted (or `<IRI>`) value can\'t continue on the next line; leave the first line '
                'unquoted, or put the whole value in a `::` text reference')
    try:
        _, _, end = next(_PROP_HEAD.scan_string(line, max_matches=1))
    except StopIteration:
        return None
    first = pi.value.verbatim if pi.value is not None else ''
    return (first, pi.value.inline_id if pi.value is not None else None, line[:end])


def _fold_continuations(text: str) -> tuple[str, dict]:
    '''Fold indented continuation text into its property line (see the section comment above).'''
    lines = text.split('\n')
    folded: dict = {}
    bullets: list = []           # (indent, line index) of bullets since the last header
    in_textref = in_comment = False
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if in_textref:           # inside a `:name = """..."""` definition: not ours to touch
            in_textref = '"""' not in line
            i += 1
            continue
        if in_comment:           # inside a multi-line HTML comment
            in_comment = '-->' not in line
            i += 1
            continue
        ind = _indent_of(line)
        if not s:
            i += 1
            continue
        if ind == 0 and s.startswith(':') and s.count('"""') % 2 == 1:
            in_textref = True
            i += 1
            continue
        if s.startswith('<!--') and '-->' not in s and not (bullets and ind >= bullets[-1][0] + 2):
            in_comment = True
            i += 1
            continue
        if s.startswith('#') and ind == 0:
            bullets = []
            i += 1
            continue
        if _BULLET_LINE.match(line):
            bullets.append((ind, i))
            i += 1
            continue
        if ind == 0 or (s.startswith('<!--') and s.endswith('-->')):
            i += 1               # unindented text is the grammar's to diagnose; a comment line is a comment
            continue

        # Indented non-bullet text: continuation of the bullet immediately above, if deep enough.
        owner = bullets[-1] if bullets else None
        if owner is None or ind < owner[0] + 2:
            if any(ind >= b_ind + 2 for b_ind, _ in bullets):
                raise _continuation_error(
                    'indented text after a nested assertion. A property\'s continuation text must come '
                    'right after its own line, before any nested `*` assertions (move it up, or put it '
                    'in a `::` text reference)', i + 1, line)
            i += 1
            continue
        owner_ind, owner_idx = owner
        cls = _classify_owner(lines[owner_idx])
        if cls is None:
            i += 1
            continue
        if isinstance(cls, str):
            raise _continuation_error(f'indented text continues `{lines[owner_idx].strip()}`, but {cls}.',
                                      i + 1, line)
        first, inline_id, prefix = cls

        # Collect the continuation: indented lines (deeper than the bullet, not bullets), blanks kept.
        j, block = i, []
        while j < len(lines):
            ln = lines[j]
            if not ln.strip():
                block.append('')
                j += 1
                continue
            if _indent_of(ln) < owner_ind + 2 or _BULLET_LINE.match(ln):
                break
            block.append(ln)
            j += 1
        while block and block[-1] == '':   # trailing blank lines separate; they aren't the value's
            block.pop()
            j -= 1
        body = textwrap.dedent('\n'.join(block))
        if first:
            leading = sum(1 for k in range(owner_idx + 1, i) if not lines[k].strip())
            value = first + '\n' + '\n' * leading + body
        else:
            value = body
        key = f'{_SENTINEL}{len(folded)}'
        folded[key] = value
        lines[owner_idx] = f'{prefix} "{key}"' + (f' [={inline_id}]' if inline_id else '')
        for k in range(owner_idx + 1, j):
            lines[k] = ''
        i = j
    return '\n'.join(lines), folded


_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+\-.]*:')


def _lexical_join(base: str, ref: str) -> str:
    '''
    Onya's IRI resolution convention is intentionally lexical: for relative refs,
    resolve by concatenation of base + ref.
    '''
    if base is None:
        return ref
    if ref is None:
        return ref
    # If ref already looks like an absolute IRI (has a scheme), don't join.
    if _SCHEME_RE.match(ref):
        return ref
    return f'{base}{ref}'


def _expand_curie(iri_in: str, doc: doc_info | None) -> str | None:
    '''
    Expand ``prefix:local`` using prefixes from the document ``@iri`` block.
    Returns the full IRI string, or None if not a CURIE or prefix is unknown.
    '''
    if not (m := CURIE_PAT.match(iri_in)):
        return None
    prefix, local = m.group(1), m.group(2)
    if doc is None or not doc.iris or prefix not in doc.iris:
        return None
    return join_namespace(doc.iris[prefix], local)


def expand_iri(iri_in, base, nodecontext=None, doc=None):
    if iri_in is None:
        return ONYA_NULL

    # Explicit <…> — inner may be a CURIE or a relative/absolute IRI ref
    if iri_match := URI_EXPLICIT_PAT.match(iri_in):
        inner = iri_match.group(1)
        if expanded := _expand_curie(inner, doc):
            return I(expanded)
        return I(inner if base is None else _lexical_join(base, inner))

    # Compact CURIE (e.g. acme:Client) before Onya @-vocab and relative expansion
    if expanded := _expand_curie(iri_in, doc):
        return I(expanded)

    # Onya built-in @property names (e.g. @document, @source)
    if iri_in.startswith('@'):
        return ONYA_BASEIRI(iri_in[1:])

    # Relative to base
    if nodecontext and not(iri.matches_uri_ref_syntax(iri_in)):
        raise ValueError(f'Invalid IRI reference provided for node context {nodecontext}: `{iri_in}`')
    fulliri = iri_in if base is None else _lexical_join(base, iri_in)
    return I(fulliri)


def _resolve_node_id(ref, doc: doc_info, parser: LiterateParser | None):
    '''
    Resolve a node id or edge-target id (``ref``) against the node base.

    With an explicit ``@nodebase``, this is plain concatenation via ``expand_iri`` (the
    base is required to end in a separator — see ``_check_namespace_bases``). When
    ``@nodebase`` is omitted, ids resolve off ``@document``; if that document IRI lacks a
    trailing separator, Onya inserts a ``#`` as an implicit separator — a serialization
    rule that keeps the natural ``@document http://e.o/doc`` usable as a node base:
    ``http://e.o/doc`` + ``N`` -> ``http://e.o/doc#N``. Only *relative* refs are affected
    (absolute IRIs and CURIEs ignore the base). Silent unless the parser was built with
    ``warn_implicit_doc_ids``.
    '''
    node_base = parser._node_base(doc) if parser else doc.nodebase
    using_doc_fallback = not doc.nodebase and node_base is not None and node_base == doc.iri
    if using_doc_fallback and not node_base.endswith(_NAMESPACE_BASE_TERMINATORS):
        result = expand_iri(ref, node_base + '#', doc=doc)
        implicit_applied = str(result) == node_base + '#' + str(ref)  # ref was relative
        if implicit_applied and parser and parser.warn_implicit_doc_ids:
            warnings.warn(
                f'Relative node id {ref!r} resolved off @document with an implicit `#` '
                f'separator -> {str(result)!r}. Set @nodebase explicitly to control this.',
                stacklevel=2,
            )
        return result
    return expand_iri(ref, node_base, doc=doc)


def _resolve_pending_edges(graph_obj, doc: doc_info):
    '''
    Bind deferred edge targets. Edge targets are collected during the node-block pass with
    their target left as ``None`` (see ``process_nodeblock``) so that an edge referencing an
    assertion by its ``@id`` can be linked whether that ``@id`` is declared before or after the
    reference. An id matching a registered assertion ``@id`` links to that assertion; otherwise
    it is treated as a node id — an existing node when present, else a newly-created one (the
    forward-reference placeholder behavior edges have always had).
    '''
    for edge_obj, target_id in (doc.pending_edges or ()):
        if target_id in graph_obj.assertion_ids:
            edge_obj.target = graph_obj.assertion_ids[target_id]
        elif target_id in graph_obj:
            edge_obj.target = graph_obj[target_id]
        else:
            # Named by an edge but declared nowhere (yet): a placeholder, tracked as undeclared
            edge_obj.target = graph_obj.node(target_id)
            edge_obj.target._stub = True


def _create_assertion(parent, pi, assertion_label, doc, parser: LiterateParser | None):
    '''
    Create the property or edge described by ``pi`` on ``parent`` (a node or another
    assertion) and return it, or None when there is nothing to create. Edge targets are
    deferred (see ``_resolve_pending_edges``); ``@source`` provenance is applied if enabled.
    '''
    created = None
    if pi.is_text_ref:
        ref_name = str(pi.value) if pi.value else None
        # Unknown reference falls back to an empty string value (kept lenient rather than raising).
        str_val = doc.text_refs.get(ref_name, '') if ref_name else ''
        created = parent.add_property(assertion_label, str_val)
    elif pi.value is not None:
        val = pi.value.verbatim
        if pi.is_edge:
            # RHS may name a node or an identified assertion, possibly a forward reference.
            target_id = _resolve_node_id(str(val), doc, parser)
            created = parent.add_edge(assertion_label, None)
            doc.pending_edges.append((created, target_id))
        else:
            created = parent.add_property(assertion_label, str(val))
    if created is not None and parser:
        parser._maybe_add_source(created, doc)
    if created is not None and doc.track:
        doc.track.add(created, pi.loc, doc)
    return created


def _note_ordered(parent, label, pi, created, doc, pending: list) -> None:
    '''
    Count one occurrence of a label the docheader declared `@ordered`: its stamp is its 1-based
    position among that label's occurrences under `parent`, in document order. The stamp itself is
    added once its bullet's children are known (an author's own `@ordering` wins; see the caller).
    Repeating a claim under such a label warns: the repeats merge into one assertion, which can
    keep only one position, so a list with genuine repeats needs ids (SPEC: `[=r3]`).
    '''
    key = (id(parent), label)
    doc.ordering_counts[key] = n = doc.ordering_counts.get(key, 0) + 1
    claim = (*key, pi.is_edge, str(pi.value.verbatim) if pi.value is not None else '')
    if claim in doc.ordering_seen:
        warnings.warn(
            f'{pi.key!r} is declared @ordered, and `{pi.key}{" ->" if pi.is_edge else ":"} '
            f'{claim[-1]}` appears twice under one {"assertion" if hasattr(parent, "origin") else "node"}'
            f'{_line_note(doc, pi.loc)}: repeats merge into one assertion, so only one position survives. '
            f'Give each occurrence an id (`[=name]`) to keep both.',
            stacklevel=2,
        )
    doc.ordering_seen.add(claim)
    pending.append((created, n))


def _inline_name(a) -> str:
    return str(a.id).rsplit('/', 1)[-1] if a.id is not None else '?'


def _build_assertions(node, props, graph_obj, doc, parser: LiterateParser | None = None) -> bool:
    '''
    Build assertions (properties, edges, their `@id` / `@as` directives, arbitrary nesting, and
    `@interpretations` desugaring) onto `node` from a flat, indent-encoded list of parsed bullets.

    Shared by ordinary node blocks and the document node (`@docheader`), so the document node is
    a first-class node at the Literate boundary: its non-directive bullets carry the same
    expressiveness as any other node's (see SPEC § Document Header). Returns True if any assertion
    was created (used for the empty-block warning on ordinary nodes).
    '''
    # Nesting is tracked with a stack of (indent, assertion) frames. Each assertion's origin is
    # the nearest enclosing frame with strictly smaller indent (the node itself when none). This
    # supports arbitrary nesting depth for properties, edges, and `@id` alike.
    stack = []
    saw_assertion = False
    seen_as = set()  # id(parent) of assertions that already took an inline @as (dup -> parse error)
    inline_named = set()  # id(assertion) of assertions named by an inline `[=name]`
    ordered_pending = []  # (assertion, position) for occurrences of @ordered labels, stamped after the loop

    def register_id(raw, target, loc=None) -> None:
        assertion_id = _resolve_node_id(str(raw), doc, parser)
        try:
            graph_obj.register_assertion_id(assertion_id, target)
        except AssertionIdConflict as e:
            # Within a single document, a repeated @id is rejected as an authoring
            # error. This is a parser-surface constraint only: the graph *merge*
            # model (SPEC § Identity and graph merge, Rule 1) instead treats two
            # assertions bearing the same id as the same assertion.
            raise AssertionIdConflict(
                f'{e} (a repeated @id within one Onya Literate document is a '
                f'parser-surface limitation, not the graph merge rule: under merge, '
                f'same-id assertions are the same assertion){_line_note(doc, loc)}'
            ) from e

    for pi in props:
        if isinstance(pi, str):
            # Just a comment. Skip.
            continue

        # Handle text reference definitions
        if isinstance(pi, tuple) and pi[0] == 'text_ref_def':
            ref_name, ref_content = pi[1], pi[2]
            doc.text_refs[ref_name] = str(ref_content)
            continue

        # Unwind frames at this indent or deeper: they are siblings/children, not the parent.
        while stack and stack[-1][0] >= pi.indent:
            stack.pop()
        parent = stack[-1][1] if stack else node

        # `@id` is a directive, not an assertion: it names its enclosing assertion (the current
        # parent) rather than creating a property on it. At the node's own level (no enclosing
        # assertion) there is nothing to name, so it is ignored.
        if pi.key == '@id':
            if stack:
                raw = pi.value.verbatim if pi.value else None
                if raw is not None:
                    if id(parent) in inline_named:
                        raise LiterateSyntaxError(
                            f'An assertion has both an inline `[={_inline_name(parent)}]` and a nested '
                            f'`@id: {raw}`; an assertion has at most one id. Keep one of the two '
                            f'(they mean the same thing).{_line_note(doc, pi.loc)}',
                            lineno=_lineno_of(doc, pi.loc), category='inline-id')
                    register_id(raw, parent, pi.loc)
            continue

        # `@as` is a directive, not an assertion: like `@id`, it annotates its enclosing
        # assertion (the current parent) rather than creating a property. It sets `interp`.
        if pi.key == '@as':
            if not stack:
                # No enclosing assertion to annotate. At a node's own level the shape layer reads `@as` as
                # a property declaration's default interpretation, so it is kept as an ordinary `@as`
                # property holding the resolved interpretation IRI (`none` declares nothing).
                raw = pi.value.verbatim if pi.value else None
                if raw is not None and isinstance(parent, node_cls):
                    resolved = _resolve_interp(raw, doc)
                    if resolved is not _CANCEL:
                        made = parent.add_property(ONYA_AS, str(resolved))
                        if doc.track:
                            doc.track.add(made, pi.loc, doc)
                continue
            if isinstance(parent, edge_cls):
                # An edge's value is a node, not a string, so there is nothing to interpret.
                # Ignored with a warning; the syntax position is reserved (see SPEC: @as).
                warnings.warn(
                    '@as nested directly under an edge is ignored: an edge target is a node, '
                    'not a string to interpret. The position is reserved for a future meaning.',
                    stacklevel=2,
                )
                continue
            if id(parent) in seen_as:
                raise InterpretationParseError(
                    f'Duplicate @as on one property: a property has at most one interpretation'
                    f'{_line_note(doc, pi.loc)}'
                )
            seen_as.add(id(parent))
            raw = pi.value.verbatim if pi.value else None
            if raw is not None:
                resolved = _resolve_interp(raw, doc)
                # `none` cancels a docheader default; anything else sets the interp. Inline @as
                # has already run *after* any docheader default was applied at creation, so it
                # wins (precedence: inline @as > docheader > nothing).
                parent.interp = None if resolved is _CANCEL else resolved
            continue

        assertion_label = expand_iri(pi.key, doc.schemabase, doc=doc)
        created = _create_assertion(parent, pi, assertion_label, doc, parser)
        inline_id = getattr(pi.value, 'inline_id', None)
        if created is not None and inline_id is not None:
            register_id(inline_id, created, pi.loc)  # `[=name]` desugars to a nested `@id: name`
            inline_named.add(id(created))
        if created is not None:
            saw_assertion = True
            # Desugar a docheader @interpretations default onto this property (any depth). Edges
            # carry no interpretation; a `none` default (`_CANCEL`) leaves `interp` unset. A later
            # inline @as on this same property overrides (handled above).
            if not pi.is_edge and doc.interp_defaults:
                default = doc.interp_defaults.get(assertion_label)
                if default is not None and default is not _CANCEL:
                    created.interp = default
            if assertion_label in doc.ordered:
                _note_ordered(parent, assertion_label, pi, created, doc, ordered_pending)
            stack.append((pi.indent, created))

    # Stamp `@ordering` with document position, except where the author wrote one by hand
    for a, position in ordered_pending:
        if not any(p.label == ONYA_ORDERING for p in a.properties):
            a.add_property(ONYA_ORDERING, str(position))

    return saw_assertion


def process_nodeblock(nodeblock, graph_obj, doc, parser: LiterateParser | None = None):
    headermarks, nid, ntype, props = nodeblock

    if nid == '@docheader':
        process_docheader(props, graph_obj, doc, parser)
        return

    nid = _resolve_node_id(nid, doc, parser)

    # Get or create the node
    if nid not in graph_obj:
        n = graph_obj.node(nid)
    else:
        n = graph_obj[nid]
    if doc.track:
        doc.track.add(n, headermarks.loc, doc, first=True)  # a node with several blocks is located at the first
    n._stub = False  # a node block, even an empty one, declares the node (an earlier edge may have named it)

    # Add types if specified. A node may carry a *set* of types, written
    # whitespace-separated inside the header brackets (e.g. `[Organization lv:Client]`).
    if ntype:
        type_base = parser._type_base(doc) if parser else doc.typebase
        for type_ref in TYPE_REF_PAT.findall(ntype):
            type_iri = expand_iri(type_ref, type_base, doc=doc)
            n.types.add(type_iri)

    saw_assertion = _build_assertions(n, props, graph_obj, doc, parser)

    # No assertion and no type: the block ensures the node id exists but otherwise makes no change
    # to the model — usually an authoring slip or a round-trip artifact (write() emits a bare block
    # for a target-only node).
    if parser and parser.warn_empty_blocks and not saw_assertion and not ntype and nid not in (doc.partial or {}):
        warnings.warn(
            f'Onya Literate: node block {str(nid)!r} is empty (no type or assertions); it makes '
            f'no change to the constructed model beyond ensuring the node id exists.',
            stacklevel=2,
        )


def process_docheader(props, graph_obj, doc, parser: LiterateParser | None = None):
    # The `@docheader` block IS the document node's block. Two kinds of bullet live here:
    # built-in *directives* (`@document`, `@nodebase`, `@schema`, `@typebase`, `@language`, and
    # the `@iri:` / `@interpretations:` config stanzas), which set document fields and create no
    # assertion; and ordinary *assertions* on the document node, which get the same full treatment
    # as any node block (properties, edges, `@id`/`@as`, arbitrary nesting) via _build_assertions.
    # Only the document id/type stay directive-driven (`@document` + implicit onya:Document); see
    # SPEC § Document Header.
    outer_indent = -1
    directive_owner = None  # None | '@iri' | '@interpretations' | 'ASSERTION'
    assertion_props = []    # non-directive bullets (with their nested descendants) for the doc node
    for prop in props:
        if isinstance(prop, str):  # a comment: no graph meaning
            continue
        if isinstance(prop, tuple) and prop[0] == 'text_ref_def':
            assertion_props.append(prop)  # registered by the shared builder
            continue

        # First bullet fixes the outer indent; bullets at it are directives/assertions, deeper
        # ones are the nested content of the current outer bullet.
        if outer_indent == -1:
            outer_indent = prop.indent
        if prop.indent == outer_indent:
            key = prop.key
            if key == '@document':
                doc.iri = prop.value.verbatim if prop.value else None
                directive_owner = None
            elif key == '@language':
                doc.lang = prop.value.verbatim if prop.value else None
                directive_owner = None
            elif key == '@nodebase' or key == '@base':
                if key == '@base':
                    _warn_base_alias()
                doc.nodebase = prop.value.verbatim if prop.value else None
                directive_owner = None
            elif key == '@schema':
                doc.schemabase = prop.value.verbatim if prop.value else None
                directive_owner = None
            elif key == '@typebase':
                # @typebase for less common cases where types need a different base than @schema
                doc.typebase = prop.value.verbatim if prop.value else None
                directive_owner = None
            elif key == '@ordered':
                # The ordering layer's stanza: whitespace-separated labels whose occurrences are stamped
                # with `@ordering` from document order. Resolved after the header, like @interpretations.
                if doc.ordered_raw is None:
                    doc.ordered_raw = []
                doc.ordered_raw.extend((prop.value.verbatim if prop.value else '').split())
                directive_owner = None
            elif key == '@partial':
                # A node this document doesn't describe in full. Resolved after the header, once @nodebase is known.
                if prop.value is not None:
                    doc.partial_raw = [*(doc.partial_raw or ()), str(prop.value.verbatim)]
                directive_owner = None
            elif key == '@iri':
                # Prefix block only; nested lines supply mappings (not a document assertion).
                directive_owner = '@iri'
            elif key == '@interpretations':
                # Interpretation defaults block; nested lines supply label -> interp mappings.
                # Collected raw and resolved after the whole header is parsed (so @schema and
                # @iri prefixes are known regardless of stanza order), then desugared onto each
                # matching assertion's `interp` — the stanza itself is not part of the graph.
                if doc.interp_defaults_raw is None:
                    doc.interp_defaults_raw = []
                directive_owner = '@interpretations'
            else:
                # A genuine assertion on the document node; hand it (and its descendants) to the
                # shared builder below.
                assertion_props.append(prop)
                directive_owner = 'ASSERTION'
        else:
            # Nested line: belongs to the current outer bullet.
            if directive_owner == '@iri':
                k, uri = prop.key, prop.value.verbatim if prop.value else None
                if k == '@nodebase' or k == '@base':
                    if k == '@base':
                        _warn_base_alias()
                    doc.nodebase = uri
                elif k == '@schema':
                    doc.schemabase = uri
                    _sync_schema_prefix(doc)
                elif k == '@typebase':
                    doc.typebase = uri
                else:
                    _register_iri_prefix(doc, k, uri)
            elif directive_owner == '@interpretations':
                # Defer resolution: labels resolve against @schema, which may be declared
                # after this stanza. Keep raw (label, interp-name) pairs for now.
                if prop.value is not None:
                    if doc.interp_defaults_raw is None:
                        doc.interp_defaults_raw = []
                    doc.interp_defaults_raw.append((prop.key, prop.value.verbatim))
            elif directive_owner == 'ASSERTION':
                assertion_props.append(prop)  # a descendant of a document-node assertion
            # else: nested under a scalar directive (e.g. under @document) -> ignored

    _sync_schema_prefix(doc)
    _check_namespace_bases(doc, strict=parser.strict_namespace_bases if parser else True)
    _resolve_interp_defaults(doc)
    if doc.ordered_raw:
        doc.ordered = frozenset(expand_iri(name, doc.schemabase, doc=doc) for name in doc.ordered_raw)
    if doc.partial_raw:
        # The header comes first, so no block of this document has touched these nodes yet
        ids = (_resolve_node_id(raw, doc, parser) for raw in doc.partial_raw)
        doc.partial = {nid: graph_obj[nid]._stub if nid in graph_obj else True for nid in ids}

    # Build the document node's assertions with the same machinery as any node block, so `@as`,
    # `@id`, nested/reified assertions, and edges all round-trip.
    if doc.iri:
        if doc.iri not in graph_obj:
            doc_node = graph_obj.node(doc.iri)
        else:
            doc_node = graph_obj[doc.iri]
        doc_node.types.add(ONYA_DOCUMENT)  # implicit type for document nodes
        _build_assertions(doc_node, assertion_props, graph_obj, doc, parser)
    return
