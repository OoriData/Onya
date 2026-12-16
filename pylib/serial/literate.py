# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.serial.literate

"""
Serialize and deserialize between an Onya model and Onya Literate (Markdown)

see: SPEC.md (Onya Literate serialization)
"""

import glob
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from onya import I
from onya.util import compact_iri, namespace_for_curie, shorten_node_id
from onya.graph import AssertionIdConflict, graph
from onya.locations import Location, Locations
from onya.ordering import stamp_of, stamps
from onya.terms import ONYA_AS, ONYA_INTERP, RESERVED_INTERP_NAMES
from onya.serial._literate_parse import (
    Dangling,
    EdgeArrowError,
    InterpretationParseError,
    LiterateParseError,
    LiterateParser,
    LiterateSyntaxError,
    NamespaceBaseError,
    ParseResult,
    SchemaPrefixConflict,
    ensure_namespace_separator,
    undeclared_refs,
)

__all__ = [
    'read',
    'read_many',
    'expand_paths',
    'ManyResult',
    'Location',
    'Dangling',
    'DanglingTargetError',
    'report_dangling',
    'undeclared_refs',
    'LITERATE_SUFFIXES',
    'write',
    'longtext',
    'LiterateParser',
    'ParseResult',
    'SchemaPrefixConflict',
    'NamespaceBaseError',
    'InterpretationParseError',
    'LiterateParseError',
    'EdgeArrowError',
    'LiterateSyntaxError',
    'AssertionIdConflict',
]


def longtext(t):
    '''
    Prepare long text to be e.g. included as an Onya literate property value,
    according to markdown rules

    Only use this function if you're Ok with possible whitespace-specific changes
    '''
    endswith_cr = t[-1] == '\n'
    new_t = t.replace('\n', '\n    ')
    if endswith_cr:
        new_t = new_t[:-5]
    return new_t


def _prefixes_for_write(schema: str | None, prefixes: dict[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for k, v in (prefixes or {}).items():
        result[k] = v if str(v).endswith('#') else namespace_for_curie(v)
    if schema:
        result['schema'] = namespace_for_curie(schema)
    return result


def _format_label(
    label,
    prefixes: dict[str, str],
    *,
    bracket_curie: bool = False,
) -> str:
    return compact_iri(str(label), prefixes, bracket=bracket_curie)


def _format_value(val, nodebase: str | None, prefixes: dict[str, str]) -> str:
    if isinstance(val, I):
        inner = shorten_node_id(val, nodebase)
        if inner != str(val):
            return inner
        return compact_iri(str(val), prefixes)
    s = str(val)
    if re.search(r'[\s:"\\]', s) or s == '' or s[0] in '\'<' or '<!--' in s:
        return _quote(s)
    return s


def _quote(s: str) -> str:
    '''
    A double-quoted value the parser's `QuotedString` (esc_char `\\`, whitespace escapes on)
    recovers byte-for-byte, for *any* string: `\\` and `"` escaped, and newline, tab and carriage
    return written as `\\n`, `\\t`, `\\r`, so the value fits on one line and no tab reaches the
    file. (A leading `'` or `<` would otherwise read as a single-quoted value or an explicit IRI, and
    an unquoted `<!--…-->` as a trailing comment.)
    '''
    esc = (s.replace('\\', '\\\\').replace('"', '\\"')
           .replace('\n', '\\n').replace('\t', '\\t').replace('\r', '\\r'))
    return f'"{esc}"'


def _textref_representable(value: str) -> bool:
    '''
    Can ``value`` be a `"""` text reference body and read back exactly? Not if it holds the
    delimiter, or ends in a quote (which would merge with the closing `"""`), or has a carriage
    return (a line ending, not reliably content), or a tab (`write()` never emits a literal tab;
    the quoted form spells it `\\t`).
    '''
    return '"""' not in value and not value.endswith('"') and '\r' not in value and '\t' not in value


def _format_interp(interp, prefixes: dict[str, str]) -> str:
    '''
    Render an interpretation IRI back to `@as` name form: a reserved bare name for a
    Lightweight Types IRI, a declared abbreviation where one applies, else the full IRI.
    Pure model operation — never consults an interpretation registry (see pylib design).
    '''
    s = str(interp)
    prefix = str(ONYA_INTERP)
    if s.startswith(prefix):
        local = s[len(prefix):]
        if local in RESERVED_INTERP_NAMES:
            return local
    return compact_iri(s, prefixes)


_INDENT_UNSAFE_FIRST = re.compile(r'^\s|\s$|^["\'<]|-->\s*$|\s\[=[^\]\s]+\]$')


def _indent_representable(value: str) -> bool:
    '''
    Can ``value`` be written as indented continuation text (SPEC § Long Text) and read back
    exactly? The first line must survive as an unquoted value, and the continuation must not
    change under the parser's de-indenting, trailing-blank-line trimming, or bullet detection.
    '''
    first, _, rest = value.partition('\n')
    if not first or _INDENT_UNSAFE_FIRST.search(first):
        return False                      # an empty first line reads back as "no leading newline"
    lines = rest.split('\n')
    lead = next((ln.strip() for ln in lines if ln.strip()), '')
    if lead.startswith('<!--'):
        return False                      # a comment line before the text starts is read as a comment
    if not lines[-1].strip():
        return False                      # trailing blank lines/newlines are separators on read
    if '\r' in value or '\t' in value:
        return False                      # CR is a line ending; a tab is never emitted literally
    for ln in lines:
        if ln and not ln.strip():
            return False                  # whitespace-only line: de-indenting would empty it
        if '\t' in ln[:len(ln) - len(ln.lstrip())]:
            return False                  # a leading tab is indentation: it expands on read
        if re.match(r'\*[ \t]', ln.lstrip()):
            return False                  # would read as a nested bullet
    nonblank = [ln for ln in lines if ln]
    return not nonblank or min(len(ln) - len(ln.lstrip()) for ln in nonblank) == 0


def _write_prop_line(out, indent: str, label: str, value, nodebase, prefixes, textrefs: list,
                     multiline: str = 'textref') -> None:
    '''
    Write a property's ``* label: value`` line. A multi-line string value is emitted as a
    text reference (``* label:: _ltN``) with its content collected into ``textrefs`` for a
    trailing ``:_ltN = """..."""`` definition — or, with ``multiline='indent'``, as indented
    continuation text under the bullet (SPEC § Long Text), when that reads back exactly. A value
    neither multi-line form can hold (e.g. one containing `"""`, or ending in `"`) is written as
    a quoted single-line value with `\\n`/`\\t` escapes, which represents any string.
    '''
    if isinstance(value, str) and '\n' in value and multiline == 'indent' and _indent_representable(value):
        first, _, rest = value.partition('\n')
        out.write(f'{indent}* {label}:' + (f' {first}' if first else '') + '\n')
        for ln in rest.split('\n'):
            out.write(f'{indent}    {ln}\n' if ln else '\n')
        return
    if isinstance(value, str) and '\n' in value and _textref_representable(value):
        name = f'lt{len(textrefs)}'  # text-ref names must start with a letter (parser IDENT)
        textrefs.append((name, value))
        out.write(f'{indent}* {label}:: {name}\n')
    else:
        # Single-line values, and multi-line ones no multi-line form can hold exactly: a quoted
        # value with escapes represents any string.
        out.write(f'{indent}* {label}: {_format_value(value, nodebase, prefixes)}\n')


def _write_assertion(assertion, is_edge: bool, out, indent: str, nodebase, prefixes, bracket_curie: bool,
                     textrefs: list, multiline: str = 'textref'):
    '''Emit one assertion line and its ``@id`` / ``@as`` (if any); `_write_assertions` writes what is nested.'''
    label = _format_label(assertion.label, prefixes, bracket_curie=bracket_curie)
    if not is_edge and assertion.label == ONYA_AS:
        # A node-level `@as` (a shape's default interpretation, kept as a property): write the
        # interpretation the way `@as` is written, so a reserved name stays a bare name.
        out.write(f'{indent}* {label}: {_format_interp(assertion.value, prefixes)}\n')
    elif is_edge:
        out.write(f'{indent}* {label} -> {shorten_node_id(assertion.target.id, nodebase)}\n')
    else:
        _write_prop_line(out, indent, label, assertion.value, nodebase, prefixes, textrefs, multiline)
    child_indent = indent + '    '
    if assertion.id is not None:
        out.write(f'{child_indent}* @id: {shorten_node_id(assertion.id, nodebase)}\n')
    # Emit `@as` for a set interpretation, at every depth (mirrors `@id`). Phase 1 is always inline — no header
    # factoring.
    if getattr(assertion, 'interp', None) is not None:
        out.write(f'{child_indent}* @as: {_format_interp(assertion.interp, prefixes)}\n')


def _position_key(a) -> tuple:
    '''Sort key within a label: by `@ordering` where there is exactly one, unstamped ones after.'''
    n = stamp_of(a)
    return (0, n) if n is not None else (1, 0)


def _elidable(items) -> set:
    '''
    Ids of the `@ordering` stamps that can be left out of `items` (one label's occurrences under one
    parent) because re-reading under the `@ordered` stanza would stamp them identically: every
    occurrence has a single stamp and the stamps are exactly 1..n.
    '''
    if sorted(stamp_of(a) or 0 for a in items) != list(range(1, len(items) + 1)):
        return set()
    found = [p for a in items for p in stamps(a)]
    if any(p.properties or p.edges or p.id is not None or p.interp is not None for p in found):
        return set()  # a stamp that says more than its number can't be dropped faithfully
    return {id(p) for p in found}


def _child_order(container, ordered, skip) -> tuple[list, set]:
    '''
    `container`'s assertions in writing order, as `(assertion, is_edge)`, and the stamp ids to leave out under it:
    `skip` (what its ancestors elide) plus the stamps of its own `@ordered` labels that need not be written.
    '''
    skip = set(skip)
    for kind in (container.properties, container.edges):
        by_label: dict = {}
        for a in kind:
            by_label.setdefault(a.label, []).append(a)
        for label in by_label:
            if label in ordered:
                skip |= _elidable(by_label[label])
    props = sorted((p for p in container.properties if id(p) not in skip),
                   key=lambda p: (str(p.label), _position_key(p)))
    edges = sorted(container.edges, key=lambda e: (str(e.label), _position_key(e)))
    return [(p, False) for p in props] + [(e, True) for e in edges], skip


def _write_assertions(container, out, indent: str, nodebase, prefixes, bracket_curie: bool, textrefs: list,
                      multiline: str = 'textref', ordered=frozenset()):
    '''Write `container`'s assertions at every depth, each followed by its own; `ordered` is the stanza's labels.'''
    # An explicit stack of (assertions still to write, their indent, stamps to elide), not recursion, so nesting
    # depth is unbounded. Not walk_assertions: each level is sorted, and decides what its children leave out.
    items, skip = _child_order(container, ordered, ())
    stack = [(iter(items), indent, skip)]
    while stack:
        todo, ind, skip = stack[-1]
        nxt = next(todo, None)
        if nxt is None:
            stack.pop()
            continue
        a, is_edge = nxt
        _write_assertion(a, is_edge, out, ind, nodebase, prefixes, bracket_curie, textrefs, multiline)
        items, child_skip = _child_order(a, ordered, skip)
        stack.append((iter(items), ind + '    ', child_skip))


def write(
    model,
    out=sys.stdout,
    *,
    document: str | None = None,
    nodebase: str | None = None,
    schema: str | None = None,
    prefixes: dict[str, str] | None = None,
    bracket_curie: bool = False,
    bracket_types: bool = False,
    strict_namespace_bases: bool = True,
    multiline: str = 'textref',
    placeholders: set | None = None,
    ordered=None,
    partial_comments: bool = True,
):
    '''
    Serialize an Onya graph to Onya Literate (Markdown).

    document -- @document IRI (document node is not written as a ``#`` block)
    nodebase -- @nodebase for relativizing node IDs in headers and edge targets
    schema -- @schema base IRI; also registers the ``schema`` CURIE prefix
    prefixes -- additional ``@iri`` prefix map (prefix name -> namespace base)
    bracket_curie -- if True, write labels as ``<prefix:local>`` instead of ``prefix:local``
    bracket_types -- if True, write types as ``[<prefix:Type>]`` with bracketed CURIEs
    strict_namespace_bases -- raise ``NamespaceBaseError`` (the default) when ``schema``/``nodebase``
        lacks a trailing separator (`/`, `#`, or `?`); False normalizes it (append ``/``) with a warning instead.
    multiline -- how to write multi-line property values: ``'textref'`` (default; a ``::`` text
        reference, robust for any content) or ``'indent'`` (indented continuation text under the
        bullet, SPEC § Long Text, falling back to a text reference for a value that form can't
        represent exactly: e.g. a trailing newline, or a line that would read as a bullet).
    placeholders -- if a ``set`` is passed, the id of every placeholder node written is added to it:
        a node that exists only because an edge named it (see ``node.declared``). They are still
        written, as bare blocks, so the output is unchanged; the set lets you decide what to do about
        them (warn, or filter the graph first) and reminds you that reading the output back declares them.

    ordered -- labels (IRIs, as in ``ParseResult.ordered``) to write under the ordering layer's ``@ordered``
        docheader stanza: their values come out in ``@ordering`` order, and stamps that are exactly
        ``1..n`` are left out, since reading the stanza stamps them again. Without it every stamp is
        written out (faithful, verbose). Occurrences with no stamp are written after the stamped ones.
    partial_comments -- if True (the default), follow the header of each node listed under ``@partial`` with
        an HTML comment saying the document doesn't describe it in full, for a reader looking only at that block.

    Each node this graph doesn't declare (a placeholder, or a node a ``subgraph`` copy cut off, even one
    given facts since) is listed in the docheader as ``* @partial -> id``, so reading the output back
    leaves it undeclared rather than declaring it.

    Faithfulness: ``read(write(g)) == g`` holds for any namespace arguments, because bare-name
    compaction is only applied to IRIs genuinely under a declared base and everything else falls
    back to explicit ``<full-iri>`` form. The one precondition is that ``@schema``/``@nodebase``
    carry a trailing separator — bare names join by concatenation, so a separator-less base would
    mint mashed IRIs on reparse. ``write`` enforces this: a separator-less ``schema``/``nodebase``
    raises ``NamespaceBaseError`` (parity with the parser's read-side check), or, under
    ``strict_namespace_bases=False``, is normalized (append ``/``) with a ``UserWarning``.
    '''
    # Emit self-consistent, separator-terminated bases: compaction already treats the base as
    # separator-terminated (via namespace_for_curie), so the docheader directive must too.
    if multiline not in ('textref', 'indent'):
        raise ValueError(f"multiline must be 'textref' or 'indent', got {multiline!r}")
    schema = ensure_namespace_separator('@schema', schema, strict=strict_namespace_bases)
    nodebase = ensure_namespace_separator('@nodebase', nodebase, strict=strict_namespace_bases)
    all_prefixes = _prefixes_for_write(schema, prefixes)
    ordered = frozenset(I(str(label)) for label in ordered or ())
    document_s = str(document) if document else None
    # Collected multi-line property values, emitted as `:name = """..."""` text-ref
    # definitions after the node blocks (the parser gathers these in a first pass, so their
    # position relative to the referencing lines does not matter).
    textrefs: list = []

    # Nodes this graph holds no declaration of, though it may hold some facts about them
    partial = [nid for nid in sorted(model.nodes, key=str) if model[nid]._stub and str(nid) != document_s]

    if document or nodebase or schema or prefixes or ordered or partial:
        out.write('# @docheader\n\n')
        if document:
            out.write(f'* @document: {document}\n')
        if nodebase:
            out.write(f'* @nodebase: {nodebase}\n')
        if schema:
            out.write(f'* @schema: {schema}\n')
        extra = {k: v for k, v in sorted(all_prefixes.items()) if k != 'schema'}
        if extra:
            out.write('* @iri:\n')
            for k, v in extra.items():
                out.write(f'    * {k}: {v}\n')
        if ordered:
            labels = sorted(_format_label(label, all_prefixes) for label in ordered)
            out.write(f'* @ordered: {" ".join(labels)}\n')
        for nid in partial:
            out.write(f'* @partial -> {shorten_node_id(nid, nodebase)}\n')
        if document_s and document_s in model.nodes:
            # The document node is a first-class node: emit its assertions with the same full
            # path as body nodes (@id / @as / nesting / edges), just inside @docheader rather
            # than a `#` block (see SPEC § Document Header). The directives above are document
            # fields, not stored assertions, so there is no double-emission.
            _write_assertions(model.nodes[document_s], out, '', nodebase, all_prefixes,
                              bracket_curie, textrefs, multiline, ordered)
        out.write('\n')

    for nid in sorted(model.nodes.keys(), key=str):
        if document_s and str(nid) == document_s:
            continue
        node = model[nid]
        if placeholders is not None and not node.declared:
            placeholders.add(nid)
        header_id = shorten_node_id(nid, nodebase)
        note = '  <!-- @partial: not described in full in this document -->' if partial_comments and node._stub else ''
        if node.types:
            types = sorted(node.types, key=str)
            type_parts = [
                _format_label(t, all_prefixes, bracket_curie=bracket_types)
                for t in types
            ]
            type_str = ' '.join(type_parts)
            out.write(f'# {header_id} [{type_str}]{note}\n\n')
        else:
            out.write(f'# {header_id}{note}\n\n')
        _write_assertions(node, out, '', nodebase, all_prefixes, bracket_curie, textrefs, multiline, ordered)
        out.write('\n')

    # Trailing text-reference definitions for any multi-line values emitted above.
    for name, value in textrefs:
        out.write(f':{name} = """{value}"""\n')
    return


class DanglingTargetError(LiterateParseError):
    '''
    Raised by `read` / `read_many` with `on_dangling='error'` when an edge targets a node that
    nothing declared. `dangling` lists the offending `Dangling` entries; the graph has already been
    populated by then, as with any error that surfaces after parsing.
    '''
    def __init__(self, message, dangling):
        super().__init__(message)
        self.dangling = dangling


_ON_DANGLING = ('ignore', 'warn', 'error')


def _check_on_dangling(on_dangling):
    if on_dangling not in _ON_DANGLING:
        raise ValueError(f'on_dangling must be one of {_ON_DANGLING}, not {on_dangling!r}')


def report_dangling(dangling, on_dangling) -> None:
    '''Act on `on_dangling` for a final list of `Dangling` entries.'''
    if not dangling or on_dangling == 'ignore':
        return
    shown = '; '.join(str(d) for d in dangling[:5])
    more = f' (and {len(dangling) - 5} more)' if len(dangling) > 5 else ''
    msg = (f'{len(dangling)} edge target(s) never declared: {shown}{more}. '
           f'A typo? If a target is meant to be external, pass allow=[<IRI prefix>, ...]')
    if on_dangling == 'error':
        raise DanglingTargetError(msg, dangling)
    warnings.warn(msg, stacklevel=3)


def read(fp, g=None, *, document_source_assertions: bool = False, encoding: str = 'utf-8',
         merge: bool = False, lenient_arrows: bool = False, on_dangling: str = 'ignore', allow=None,
         track_locations: bool = False):
    '''
    Read Onya Literate format from a file-like object (or text string) into a graph.

    fp -- file-like object with a ``.read()`` method, OR a ``str`` of Onya Literate source
    g -- graph to populate; if None, a new ``onya.graph.graph`` is created
    document_source_assertions -- if True, tag each created assertion with an @source sub-property
    encoding -- character encoding hint passed through to the parser
    merge -- convenience: when True, call ``graph.merge()`` once after reading. Defaults to
        False (parsing accumulates distinct occurrences; merge stays on-demand).
    lenient_arrows -- if True, accept a stray rightward arrow (e.g. ``➡``, ``=>``) used as an
        edge connector, warn, and continue. Default False raises ``EdgeArrowError``.
    on_dangling -- what to do about edge targets this read leaves undeclared (never given a node
        block, here or earlier in ``g``): 'ignore' (default; SPEC allows forward and external
        references), 'warn' or 'error' (``DanglingTargetError``)
    allow -- targets that are expected to be undeclared: an IRI prefix, a list of prefixes, or a
        predicate on the id. Left out of ``on_dangling`` and of ``ParseResult.dangling``.
    track_locations -- if True, record where each node and assertion was written: ``ParseResult.locations``
        (index it with the object) and ``g.locate(obj)`` give a ``Location(doc_iri, lineno, line)``, and
        diagnostics (dangling targets, validation findings, interpretation errors) name the line. Off by
        default, when it costs nothing.

    Returns: ``ParseResult(doc_iri, graph, nodes_added, ..., dangling)``
    '''
    _check_on_dangling(on_dangling)
    text = fp if isinstance(fp, str) else fp.read()
    parser = LiterateParser(
        document_source_assertions=document_source_assertions,
        encoding=encoding,
        lenient_arrows=lenient_arrows,
        track_locations=track_locations,
    )
    result = parser.parse(text, g, encoding=encoding, merge=merge)
    result.dangling = undeclared_refs((d.edge for d in result.dangling), allow, result.locations)
    report_dangling(result.dangling, on_dangling)
    return result


# File suffixes that hold Onya Literate. `.onya.md` is preferred for authoring (Markdown tools render
# it); `.onya` is what the stores and `write` emit. One list, shared by read_many, the CLI and the stores.
LITERATE_SUFFIXES = ('.onya', '.onya.md')


def expand_paths(spec) -> list[Path]:
    '''
    Expand one filespec into concrete file paths, sorted for determinism.

    - a directory expands, recursively, to every file ending in a `LITERATE_SUFFIXES` suffix
    - a glob (`*`, `?`, `[`) expands to the files it matches (`**` is recursive)
    - anything else is returned as given (a missing file is the reader's error, naming the path)
    '''
    spec = str(spec)
    p = Path(spec)
    if p.is_dir():
        return sorted(f for f in p.rglob('*') if f.is_file() and f.name.endswith(LITERATE_SUFFIXES))
    if any(ch in spec for ch in '*?[]'):
        return [Path(x) for x in sorted(glob.glob(spec, recursive=True)) if Path(x).is_file()]
    return [p]


@dataclass
class ManyResult:
    '''Result of `read_many`: the combined graph, and each file's own `ParseResult` (prefixes, nodebase, ...).'''
    graph: object
    results: dict[Path, ParseResult] = field(default_factory=dict)
    dangling: list = field(default_factory=list)  # references still undeclared once every file is read
    locations: object = None  # every file's locations, combined (None unless track_locations)


def read_many(specs, g=None, *, merge: bool = False, document_source_assertions: bool = False,
              encoding: str = 'utf-8', lenient_arrows: bool = False, on_dangling: str = 'ignore',
              allow=None, track_locations: bool = False) -> ManyResult:
    '''
    Read several Onya Literate files into one graph.

    specs -- a filespec or a list of them: files, directories (recursive, `.onya` and `.onya.md`)
        or globs. Files are read in the order given, sorted within each spec, each file once.
    g -- graph to populate; if None, a new one is created
    merge -- call ``graph.merge()`` once, after every file is read (not per file)

    A spec that matches no files raises ``FileNotFoundError`` rather than quietly reading nothing,
    and a parse error names the file it came from (as a note on the original exception).
    ``on_dangling`` and ``allow`` are as for ``read``, but checked once, after every file is read: a
    target declared in a later file is not dangling. Each file's ``ParseResult.dangling`` is trimmed
    the same way, so it lists only references still undeclared at the end. The remaining keywords
    are those of ``read``.

    Returns: ``ManyResult(graph, results, dangling)`` where ``results`` maps each ``Path`` to its
    ``ParseResult``. With ``track_locations``, each file's ``ParseResult.locations`` and the combined
    ``ManyResult.locations`` record where things were written, naming the file in each ``Location.source``.
    '''
    _check_on_dangling(on_dangling)
    if isinstance(specs, (str, Path)):
        specs = [specs]
    parser = LiterateParser(document_source_assertions=document_source_assertions, encoding=encoding,
                            lenient_arrows=lenient_arrows, track_locations=track_locations)
    g = graph() if g is None else g
    results: dict[Path, ParseResult] = {}
    for spec in specs:
        paths = expand_paths(spec)
        if not paths:
            raise FileNotFoundError(f'No files matched filespec: {str(spec)!r}')
        for path in paths:
            if path in results:
                continue
            text = path.read_text(encoding=encoding)  # a missing file raises FileNotFoundError naming it
            try:
                results[path] = parser.parse(text, g, encoding=encoding, source=str(path))
            except Exception as exc:
                exc.add_note(f'while reading {path}')
                raise
    for r in results.values():  # judge every reference by what the whole set declared
        r.dangling = undeclared_refs((d.edge for d in r.dangling), allow, r.locations)
    dangling = [d for r in results.values() for d in r.dangling]
    report_dangling(dangling, on_dangling)
    if merge:
        g.merge()
    combined = None
    if track_locations:
        combined = Locations()
        for r in results.values():
            combined.update(r.locations)
    return ManyResult(g, results, dangling, combined)
