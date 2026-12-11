Onya Model Specification

# Overview

Onya is a knowledge graph framework with a simple, recursive model for representing structured information. The core model is intentionally minimal—just nodes, edges, and properties, identifiable by IRIs. Everything beyond that minimum—value typing, ordering, schema constraints—is deliberately left to layers above the core, the most developed of which is the value-level data contract layer; you might think of that as data typing. See [Interpretations](#interpretations-data-contract-layers).

# Core Concepts

## Graph

Collection of nodes managed together. Provides the top-level container for the Onya model.

## Node

Fundamental unit of information in Onya. Each node has:

- **id**: An identifier expressed as an IRI
- **types**: A set of IRIs that classify the node
- **assertions**: A set of edges and properties

Nodes use **sets** (not sequences) for assertions because pervasive ordering is not a core requirement of the model. Other layers can add ordering as needed; the [ordering layer](doc/design-ordering.md) does.

## Assertions

Collective term for edges and properties. Like a node, an assertion is an instance that can carry its own nested assertions; unlike a node, it is **anonymous by default**, carrying no externally addressable name. Each assertion is distinguished by the combination of:
- its origin (a node or another assertion)
- its label (an IRI)
- its target node (edge) or string value (property)
- an internal marker that differentiates it from otherwise-identical assertions

An assertion MAY be given an explicit identifier, making it addressable. See [Assertion Identifiers](#assertion-identifiers). A property MAY additionally carry an interpretation, a recorded contract about how its string value is meant to be read. See [Interpretations](#interpretations-data-contract-layers).

Every assertion carries the implicit type `onya:Assertion` (`@Assertion`). It is not stored or serialized: it is what distinguishes an assertion from a node when both are selected or targeted by type.

### Edge

An **edge** connects an origin to a target node via an IRI label.

```
origin --[IRI label]--> target node
```

### Property

A **property** connects an origin to a string value via an IRI label.

```
origin --[IRI label]--> "string value"
```

### Literate syntax

The above text illustrations are pseudocode, but not terribly far from the human **and** machine readable **and** editable Onya Literate syntax.

Here is a snippet from a simple friendship graph, describing an entity identified as `Chuks`:

```
# Chuks [Person]

* name: Chukwuemeka Okafor
* knows -> Ify
  * startDate: 2018-03-15
```

`Chuks`, `Person`, `name`, `Ify`, and `startDate` would all be resolved as full IRIs.

The Unicode arrow `→` (U+2192) is accepted as a synonym for `->`.

```
# Chuks [Person]

* name: Chukwuemeka Okafor
* knows → Ify
  * startDate: 2018-03-15
```

`Person` is the type asserted for `Chuks`. `name` is a property, so `Chukwuemeka Okafor` is a string, not another entity. `knows` is an edge, so `Ify` is another entity, not defined in this snippet. `startDate` is a property of the `knows` edge.

## Assertion Identifiers

Assertions are **anonymous by default**. Each assertion is an instance,
distinguished internally from otherwise-identical assertions, but carrying
no externally addressable name.

An assertion MAY be given an explicit identifier, making it addressable:

- The identifier is an IRI, occupying the same identifier space as node IDs.
- An identifier is unique within the graph: it MUST NOT collide with a node
  ID or with another assertion's identifier.
- An identified assertion may appear as the **target of an edge**, exactly
  as a node would. (Assertions, identified or not, are never edge *labels*.)
- An assertion has at most one identifier.

### Literate syntax

In Onya Literate, the identifier is declared with the built-in `@id`
directive as a nested line, resolved against `@nodebase` like any node ID:

```
# Chuks [Person]

* knows -> Ify
  * @id: chuks-ify-friendship
  * startDate: 2018-03-15
```

`@id` is a directive, not an assertion: it names the edge or property, and
does not create a property on it. Once named, the assertion is a valid edge
target:

```
# ReviewNote

* disputes -> chuks-ify-friendship
  * source -> InterviewTranscript03
```

`@id` resolves into the same space as node IDs. It is a
parse-time error for an `@id` to collide with a node ID, or with another assertion's `@id`.

**Inline form.** An assertion line may instead end with `[=name]`, which is
exactly equivalent to a nested `@id: name` as that assertion's first child:

```
# Chuks [Person]

* knows -> Ify [=chuks-ify-friendship]
  * startDate: 2018-03-15
```

The `=` distinguishes it from a type bracket. The suffix is recognized after
an unquoted value (separated by whitespace), after a quoted value, and after an
explicit `<IRI>`. An unquoted value that should literally end in ` [=name]`
must be quoted. An assertion may not carry both an inline id and a nested
`@id` (a parse-time error, since an assertion has at most one identifier).
The inline form is purely syntactic: both forms produce the same graph, and
serialization emits the nested form, which is normative.

### Identity and graph merge

An assertion's **skeleton** is the triple of (origin, label, target) for an
edge, or (origin, label, value) for a property. The skeleton excludes nested
assertions, excludes the identifier itself, and excludes the interpretation
(see § `@as`): annotating an assertion — with an `id` or an interpretation —
never changes its identity.

Under graph union:

1. Two assertions bearing the same identifier are the same assertion. Their
   skeletons MUST match; a mismatch is a merge error. Their nested
   assertions are unioned, recursively under these same rules. If both carry
   an interpretation and the two differ, that too is a merge error — a single
   declared occurrence cannot hold two contracts.
2. Two anonymous assertions with equal skeletons merge into one; their
   nested assertions are unioned, recursively. (Origins compare under the
   merge: nested assertions whose parents have merged share an origin.)
   **Interpretation compatibility condition:** if neither carries an
   interpretation, or both carry the same one, they merge (the result keeps
   that state); if exactly one carries an interpretation, they merge and the
   result adopts it; if both carry an interpretation and they differ, they do
   **not** merge — the two remain distinct assertions. This is not an error:
   two sources attaching different contracts to the same string are making
   genuinely different claims, and a merge must not quietly pick a winner. The
   disagreement stays in the graph, visible to queries and validation.
   Because a union collapses a whole group of same-skeleton assertions at once,
   the pairwise conditions resolve per skeleton to: one merged assertion per
   distinct interpretation. An interpretation-free assertion adopts a
   contract (one-sided merge) only when that contract is unambiguous — the group
   holds exactly one. If the group already holds two or more differing
   contracts, an interpretation-free assertion merges into none of them and adds
   no row: its skeleton is already represented and it cannot non-arbitrarily
   pick a side. This keeps union order-independent.
3. An identified assertion never merges with an anonymous one, even when
   skeletons match. An explicit identifier is a declaration that this
   occurrence is distinct.

Rule 2 gives Onya idempotent merge ergonomics by default, desirable behavior when combining graphs extracted from overlapping sources.
Rules 1 and 3 preserve occurrence semantics exactly where a modeler has declared they matter. Implementations MAY offer alternative merge policies (e.g., absorbing a structurally equal anonymous assertion into an identified one), but the rules above are the normative default.

Graph union is an explicit, on-demand operation. Parsing or loading a document
into an existing graph accumulates its assertions as distinct occurrences; the
identity rules above are applied only when a consumer invokes the union (in the
Python library, `graph.merge()`). This mirrors the interpretation layer: nothing
about a graph's contents changes ambiently as a side effect of reading a file.
The distinct-occurrence rule holds within a single document too — two identical
assertion lines in one document are two occurrences until a union collapses them.

Two graphs are **equivalent** when they have the same union-normalized content: after the identity rules above are applied, the same nodes, with the same types and the same assertions (skeleton, interpretation, identifier and nested assertions), irrespective of the order of anything, of the vocabulary prefixes or serialization used to write them, and of whether duplicates had yet been merged. Equivalence is a property of content, not of provenance, so how a graph was split across documents is no part of it. (The Python library's `onya.digest` is a hash of exactly this; see [doc/design-digest.md](doc/design-digest.md).)

## Shapes

A **shape** says what a graph is expected to look like: which labels a class of node may carry, how many values or targets each may have, and what they must be. Shapes are an optional layer written as ordinary nodes in the Onya namespace (`@Class`, `@Property`, `@appliesTo`, `@cardinality` and so on); the layer, which only reports and never infers or changes a graph, is specified in [doc/design-shapes.md](doc/design-shapes.md).

**Circumstances.** Data that surrounds a thing rather than defining it (this quarter's income, readings, billing terms) is better kept in relational tables than in the graph. An optional layer projects a graph into such tables, driven by its shapes, and records the digest of the graph it projected; it reserves `@table` and `@column` to rename what it derives. The same layer lets a property declare that its values are held outside the graph (`@circumQuery`, with `@Sidecar`, `@System`, `@system`, `@queryDetail`, `@sensitivity` and `@retention` describing where; `@qualifier` and `@attribute` on a `@Property` name the nested labels that tell its values apart and ride along with them), so an application can show them in a read-time view marked with `@method` and `@asOf`. It is specified in [doc/design-circum.md](doc/design-circum.md).

## Interpretations (data contract layers)

Every Onya value is a string, and the string layer is unconditionally valid:
every string is a welcome value, always. Above that foundation, an author MAY
attach an **interpretation** to a property — a recorded promise about how its
string value is meant to be read (as a number, a datetime, an IRI, and so on).
This is the architecture Onya calls **data contract layers**, and an
interpretation is a single contract at the *value level*.

A note for readers arriving from data engineering, where "data contract" often
also covers shape (required fields), ownership, and service guarantees: this
layer is the value-level slice of that idea, and only that slice — shape,
ownership, and SLAs would be further layers, deliberately not this one.

An interpretation is named by an IRI, like everything else in Onya. Each
assertion carries at most one, in an `interp` slot alongside `id`. The core
model only *records* it; interpretations are **never applied during parsing**,
even for validation. Checking or converting a value happens at a boundary a
consumer chooses (see the Python library's `onya.interp`), never ambiently, so
a graph parses, merges, and round-trips identically regardless of what software
can honor its contracts. An interpretation whose IRI the local software has
never heard of is not an error: the hint simply travels with the data.

### `@as`

`@as` is a **directive**, exactly like `@id`: nested one level under a
property, it records that property's interpretation without creating a property
on it.

```
# Chuks [Person]

* age: 28
  * @as: number
* birthDate: 1998-03-15
  * @as: datetime
```

Rules:

- `@as` is valid nested under a **property** at any nesting depth (including a
  property nested on an edge or another assertion). Nested directly under an
  **edge** it is ignored with a parse warning — an edge's value is a node, not
  a string, so there is nothing to interpret; the syntax position is reserved.
- A property has at most one interpretation. A second `@as` on the same
  property is a parse error.
- The interpretation does not create a property: after parsing, the property's
  value is still exactly the string `28`, with `interp` set.

Interpretation names resolve in this order: the reserved bare names `number`,
`integer`, `datetime`, `boolean`, `iri`, `text` name the **Onya Lightweight Types** in the
Onya interpretation vocabulary; `none` names *no* interpretation (its only role
is to cancel a document-level default — see below — and it is never stored);
anything else is an IRI reference resolved through the document's existing IRI
machinery (absolute IRIs pass through, `@iri` abbreviations apply). It is never
a parse error for the name to be unknown to local software.

### `@interpretations`

A docheader stanza names a default interpretation for every property with a
given label in the document (Onya inherits the Versa shape, without Versa's
eager parse-time coercion). The block header is written with a trailing colon,
like the sibling `@iri:` block:

```
# @docheader

* @schema: https://schema.org/
* @interpretations:
    * age: number
    * birthDate: datetime
```

Each nested line maps a property label (resolved against `@schema` as assertion
labels are) to an interpretation name (resolved as `@as` values are). The
default applies to every matching property at any depth. A repeated label
within one stanza is a parse error.

**Precedence**, strongest to weakest, for any one property: an inline `@as` on
the property (with `@as: none` cancelling); the document's `@interpretations`
default for its label; nothing (`interp` unset).

**Desugaring — the load-bearing rule.** Document-level declarations are
serialization-layer sugar. At parse time each property's effective
interpretation (after precedence) is written to that property's `interp`, and
the stanza is then discarded — it is not part of the graph. So the model
carries only per-assertion interpretations: queries, merge, and the
interpretation layer never consult document context, and two documents with
different `@interpretations` defaults merge with no rule for reconciling headers
(there are no headers to reconcile).

## Reserved vocabulary

Onya reserves one namespace, `http://purl.org/onya/vocab/` (`onya:`), for its own terms. In Onya Literate, **every `@x` is the IRI `onya:x`**: `@source` is `onya:source`, `@Document` is `onya:Document`. The same IRI written out in full (`<http://purl.org/onya/vocab/source>`) is the same term.

Core defines the terms in the table below, and nothing else is core. A **layer** (a separately specified extension, such as an ordering, shape or provenance layer) may define further terms in the same namespace, each in that layer's own specification. Two rules keep this orderly:

- A layer must not reuse a term that core or another layer defines, nor give one a different meaning.
- An implementation that does not include a layer treats that layer's terms like any other `@x`: they parse and merge as ordinary assertions and types. What such an implementation *does* with them is undefined by Onya; in particular it must not reject the document for containing them.

So an `@x` that no loaded specification defines is not an error, since some layer you haven't loaded may define it. It is, however, usually a typo (`@Calss`), and an implementation may offer an audit that lists such terms. Vocabulary for interpretations lives in a separate sub-namespace (`onya:interp/`; see [`@as`](#as)).

| Term | Kind | Defined in |
|---|---|---|
| `@document`, `@nodebase`, `@base`, `@schema`, `@typebase`, `@language` | docheader directive (`@base` is a deprecated alias of `@nodebase`, to be removed in 0.8.0) | [Document Header](#document-header) |
| `@partial` | docheader directive: a node this document doesn't describe in full | [Partial nodes](#partial-nodes-partial) |
| `@iri` | docheader stanza: vocabulary prefixes | [Vocabulary prefixes](#vocabulary-prefixes-iri) |
| `@interpretations` | docheader stanza: default interpretations | [`@interpretations`](#interpretations) |
| `@id` | assertion directive: names its enclosing assertion | [Assertion Identifiers](#assertion-identifiers) |
| `@as` | assertion directive: sets its enclosing assertion's interpretation | [`@as`](#as) |
| `@source`, `@method`, `@confidence`, `@asOf` | provenance sub-assertions | [Optional assertion provenance](#optional-assertion-provenance-source-method-confidence-asof) |
| `@transient`, `@reason` | do-not-persist marker on a node, and why | [Do-not-persist marker](#do-not-persist-marker-transient-reason) |
| `@Document` | implicit type of the document node | [Document Header](#document-header) |
| `@Assertion` | implicit type carried by every assertion | [Assertions](#assertions) |
| `@type` | the type relation; reserved, with no behavior defined yet | (this section) |

## Selecting assertions

Beyond navigating from a node to its assertions, Onya defines one uniform
**single-pattern selection** primitive: given constraints on an assertion's
components, yield the assertions that match, with any unconstrained component
acting as a wildcard. This is the naive-query floor — the lineage runs back
through Versa to 4RDF's `complete()` — and everything richer (paths, joins,
transitive reachability) is a layer deliberately built **above** it, not part of
the core. (The Python library's PostgreSQL backend, for example, exposes SQL/PGQ
and a `reachable()` helper for transitive traversal.)

An assertion has more component positions than an RDF triple, and selection may
constrain any of them:

- **origin** — the containing node or assertion.
- **label** — the property/edge label IRI.
- the **object**, which Onya splits *structurally* rather than by runtime type:
  a property's string **value**, or an edge's **target** (a node id, or an
  identified assertion's `@id`). Because a single assertion is either a property
  or an edge, constraining the value selects only properties and constraining the
  target selects only edges; constraining both at once is contradictory.
- **id** — an assertion's explicit identifier (see
  [Assertion Identifiers](#assertion-identifiers)). Selecting by id is the
  "address this exact assertion" mode; since identifiers are unique within the
  graph it resolves to at most one assertion.

Selection reflects the graph **as it is** — like the interpretation layer and
graph union, it does nothing ambiently. On an un-merged graph, distinct
occurrences of one skeleton are returned as the distinct assertions they are;
apply graph union (`merge()`) first for a normalized view.

By default selection ranges over a node's first-level assertions; it MAY be
asked to descend into nested/reified assertions as well, in which case a matched
assertion's origin is its parent assertion (addressable when that parent carries
an `@id`).

In the Python library this primitive is `graph.select(origin=None, label=None,
*, value=None, target=None, id=None, deep=False)`, yielding the live assertion
objects — so a consumer can read a result's `id`, `interp`, or nested
assertions, or remove it in place. `graph.match()` is a convenience projection of
the same selection to flat `(origin, label, target, annotations)` tuples.

Two library conveniences sit alongside it, above the core rather than part of it:
`graph.inbound(node, label=None)` selects edges by target (including nested edges)
from a reverse index, and `onya.query.search()` ranks nodes by how well a
property value matches a human-typed name. `onya.view` projects a node through
declarative, per-type specs into ordered plain data for display. None of these is a
query language, and views are read-side selection, not shape validation: a view never
rejects a graph.

# Example: assertions in practice

The pieces above — anonymous assertions that can themselves carry assertions, made addressable only when a modeler chooses — cover a surprising range of modeling needs with no extra machinery. A small scenario shows how they fit together.

A mother can have multiple children. In Onya, each parental relationship can be modeled with an edge from the node representing the mother (the assertion's origin) to the node representing the child (the assertion's target). Each of these edges is a separate assertion (anonymous by default) which can have its own assertions, e.g. date of labor (though of course another modeler could choose to model this instead just using a date of birth edge on each child node).

Because those edges are anonymous, the identity rules above apply cleanly: the same parental edge extracted independently from two overlapping sources merges into one when their skeletons match (Rule 2), so combining graphs is idempotent **under merge**, without any bookkeeping beyond invoking it. Where a modeler instead needs to hold two structurally identical assertions apart as genuinely distinct occurrences, giving each an `@id` declares that intent and preserves the distinction through merge (Rule 3).

# Notes

## String Properties

Properties in Onya always have string values. There are no numbers, dates, or other types at the core layer; typing semantics live in the layers above, beginning with the value-level data contract layer specified in [Interpretations](#interpretations-data-contract-layers), which records how a string is meant to be read without ever making the string less valid.

## Recursive Structure

A key feature of Onya is that **assertions themselves can be origins for further assertions**. This natural recursiveness means:

- An edge can have properties and edges
- A property can have properties and edges
- There's no separate concept of "attributes" - just recursive assertions

This enables representation of:
- Metadata about relationships (e.g., a marriage with a date and location)
- Qualified values (e.g., a temperature with units and measurement method)
- N-ary relationships (e.g., a sale with buyer, seller, item, and price)

## IRIs Throughout

All identifiers in Onya are IRIs:
- Node IDs
- Node types
- Edge labels
- Property labels

This provides a uniform, standard way to identify and dereference all elements of the graph.

# Onya Literate Serialization

The human-friendly Onya Literate format is based on Markdown, making it easy to read and write knowledge graphs.

## File Structure

An Onya Literate file contains:

1. **Document Header** - metadata about the document itself
2. **Node Blocks** - definitions of nodes and their assertions

## Comments

Comments use HTML comment syntax:

```
<!-- This is a comment -->
```

These are ignored by the parser and do not appear in the graph in any way. They will also be ignored by most markdown processors.

A comment may follow an assertion's value or a node header on the same line (`* author -> CAchebe  <!-- the novelist -->`, `# TFA [Book]  <!-- … -->`). To keep text that looks like a comment *as part of* a value, quote the value (`* note: "see <!-- here -->"`).

## Document Header

```
# @docheader

* @document: http://example.org/doc
* title: Example Document
* @nodebase: http://example.org/
* @schema: https://schema.org/
* @language: en
* @iri:
    * acme: https://acme.example.com/kg/schema
    * schema: https://schema.org
```

The document header specifies:
- `@document`: IRI of the document itself (required)
- `@nodebase`: Base IRI for resolving relative node IDs, whether as origins or edge targets; if omitted, `@document` is used as the node base (with a `#` inserted as the separator when `@document` lacks a trailing `/`, `#`, or `?`)
- `@schema`: Base IRI for schema vocabulary—used to expand both property/edge labels AND types (required in nearly all cases)
- `@typebase`: Base IRI for resolving relative type IRIs; only needed in less common cases where types use a different base than properties. If omitted, types use `@schema` as the base.
- `@language`: Default language for string values
- `@iri`: Optional block declaring extra vocabulary namespace bases (see below)
- `@interpretations`: Optional block declaring default interpretations per property label (see [Interpretations](#interpretations-data-contract-layers))
- `@partial`: A node this document doesn't describe in full (see [Partial nodes](#partial-nodes-partial))
- Any other bullet is an ordinary assertion on the document node (see below)

**The `@docheader` block is the document node's block.** Aside from the built-in directives
above (`@document`, `@nodebase`, `@schema`, `@typebase`, `@language`, `@partial`, and the `@iri` /
`@interpretations` configuration stanzas), every bullet in `@docheader` is an ordinary
assertion on the document node, with exactly the expressiveness of a bullet in any node block:
a property or an edge, carrying `@id`, `@as`, and nested/reified assertions to any depth, and
subject to `@interpretations` defaults. The only thing that stays directive-driven is the
document node's **identity and type**: its id comes from `@document` and it carries the implicit
`onya:Document` type, so it has no `# NodeID [Type]` header of its own. On serialization these
assertions are written back as `@docheader` bullets (the document node is never emitted as a
separate `#` block), so a rich document node round-trips in place.

**Important**: The `@nodebase` directive is used exclusively for expanding node IDs (e.g., `Chuks` → `http://example.org/people/Chuks`). The `@schema` directive is used for expanding both property labels (e.g., `name` → `https://schema.org/name`) and types (e.g., `[Person]` → `https://schema.org/Person`). It should be extremely unusual for an Onya file not to have a `@schema` directive.

**Bare-name bases must end in a separator.** Node ids join to `@nodebase`, and bare property/edge labels and types join to `@schema`/`@typebase`, by **pure concatenation** — no separator is inserted. So these bases must end in `/`, `#`, or `?`, or they mint mashed IRIs (`@nodebase https://ex.org/g` + `Node` → `https://ex.org/gNode`). Since 0.7.0 the parser rejects a separator-less explicit `@nodebase`/`@schema`/`@typebase` with `NamespaceBaseError`; `LiterateParser(strict_namespace_bases=False)` accepts it with a `DeprecationWarning` instead (it was only a warning from 0.3.1 to 0.6.x). This is *not* the same as `@iri` CURIE joining, which does insert a separator — see below.

**The `@nodebase`→`@document` fallback is the exception.** When `@nodebase` is omitted, node ids resolve off `@document`, which is an identity IRI and conventionally has no trailing separator (e.g. `…/things-fall-apart`). Rather than mash, Onya inserts a `#` here as an implicit separator, so `@document …/things-fall-apart` + `TFA` → `…/things-fall-apart#TFA`. This is a silent serialization rule; build the parser with `LiterateParser(warn_implicit_doc_ids=True)` to be warned each time it is applied. (A `@document` that already ends in `/`, `#`, or `?` concatenates directly, with no inserted `#`.)

### Partial nodes (`@partial`)

A document may hold only part of what is known about a node: a neighborhood taken out of a larger graph ends in nodes whose facts live elsewhere, and a reader who sees `# jane-doe` with nothing under it can't tell that from a node with no facts at all. `@partial` says which:

```
# @docheader

* @document: http://example.org/extract
* @nodebase: http://example.org/
* @partial -> jane-doe

# acme-2025 [Engagement]

* assigned -> jane-doe

# jane-doe [Person]  <!-- @partial: not described in full in this document -->

* name: Jane Doe
```

- `* @partial -> id` is a docheader directive, repeated once per node. The id resolves like any edge target. It is a statement about the document, not an assertion on the node, so it is not part of the graph and never reaches the node when graphs merge: a full description of `jane-doe` merged with this document stays a full description.
- A node block for a listed node, with or without facts, does not **declare** it (see `node.declared` and dangling edge targets). The node is as undeclared after reading the document as it was before: a node another document already declared stays declared, whatever the order the documents are read in.
- The comment after the header is for readers that look only at the node's block; like any comment it has no meaning.
- `write` lists every node the graph holds no declaration of (see [Serialization](#serialization-onyaserialliteratewrite)), so `read(write(g))` keeps which nodes were declared.

### Vocabulary prefixes (`@iri`)

When a document uses more than one vocabulary base (for example schema.org plus a project-specific ontology), declare additional prefixes under `@iri`:

```
* @iri:
    * acme: https://acme.example.com/kg/schema
    * schema: https://schema.org
```

Each nested line is `prefix: namespace-base`, where `prefix` is a QName-style NCName (letters, digits, `_`, `.`, `-`) and `namespace-base` is the IRI prefix string that local names append to. The same block may also repeat `@nodebase`, `@schema`, or `@typebase` as nested lines (they update the corresponding document fields).

Use **compact CURIEs** anywhere an IRI label or type is expected:

- `acme:Client` in a type position → `https://acme.example.com/kg/schema/Client` (with the example bases above)
- `<acme:contactPoint>` as a property or edge label → `https://acme.example.com/kg/schema/contactPoint`
- Bare names such as `name` still resolve against `@schema` when no matching `@iri` prefix applies

**`@schema` and the `schema` prefix:** Top-level `@schema` automatically registers `schema` in the internal prefix map used for CURIE expansion, so `schema:name` and bare `name` resolve to the same IRI. You do not need to repeat `* schema: …` under `@iri` unless you want it visible for readers. If you do declare `schema:` under `@iri`, it must match `@schema` after normalization (trailing `/` ignored); otherwise parsing fails with `SchemaPrefixConflict`.

**CURIE** namespace joining (under `@iri`) follows RDF/XML rules: if the prefix base already ends with `/`, `#`, or `?`, the local name is appended directly (no extra `/`); otherwise a single `/` is inserted between base and local name. So `@iri` prefix bases should usually be written **without** a trailing slash unless the vocabulary IRIs are defined that way. This differs from the bare-name `@nodebase`/`@schema`/`@typebase` bases above, which join by pure concatenation and therefore *must* carry their own trailing separator. The two converge for any base that ends in a separator — which is why the auto-registered `schema:` prefix and bare names agree for the usual trailing-slash `@schema`.

Onya built-in names use a leading `@` and the Onya vocabulary (e.g. `@document`, `@source`, `@id`, `@as`), not the `@iri` map.

Prefixes are an authoring and serialization convenience, **not** part of the model: a graph's assertions hold full IRIs, and two graphs that differ only in the prefixes their documents declared are the same graph. An implementation MAY retain a parsed document's prefix map alongside the graph (so that application code can address labels as `schema:name` rather than full IRIs), but it is non-canonical and plays no part in identity or merge. When combining graphs, an implementation that retains prefixes SHOULD warn when one prefix is bound to two different namespaces (two prefixes for one namespace is harmless) and keep one binding; which one never affects the data.

Example (Acme client with schema.org contact details):

```
# @docheader

* @document: https://acme.example.com/pulse/kg/sample
* title: Coyote Corp (Acme client)
* @nodebase: https://acme.example.com/pulse/kg/sample/
* @schema: https://schema.org/
* @iri:
    * acme: https://acme.example.com/kg/schema
    * schema: https://schema.org

# Coyote [<acme:Client>]

* name: Coyote Corporation
* url: https://www.coyote.example/
* <acme:contactPoint> -> acme-cp-main

# acme-cp-main [ContactPoint]

* contactType: main
* name: Jane Doe
* email: jane.doe@acme.example
```

## Node Blocks

Each node block defines a node:

```
# NodeID [Type]

* label: value
<!-- Additional assertions -->
```

Structure:
- Header: `# NodeID [OptionalType ...]`
  - `NodeID` is resolved relative to `@nodebase` (or `@document` if `@nodebase` is not set)
  - The bracketed portion holds the node's **types**, which form a *set*. Zero or
    more types may be given, **space-separated** (e.g. `# acme [Organization lv:Client]`).
    Each type is resolved independently relative to `@typebase` (or `@schema` if
    `@typebase` is not set), and each may be a bare name, a CURIE (`lv:Client`), or an
    explicit `<…>`-wrapped IRI/CURIE. Duplicate types collapse into the single set entry.
- Assertions: list items starting with `*`
  - `label: value` - property (label is IRI, value is string)
  - `label -> TargetID` - edge (label is IRI, TargetID is node ID).
    The Unicode arrow `→` (U+2192) is accepted as a synonym for `->`.
- Indentation indicates nested assertions
- Blank lines between a node's assertions are allowed (a Markdown "loose list"); the block
  continues until the next `#` header
- **Tabs follow Markdown.** In a line's leading indentation, a tab counts to the next multiple of 4
  columns (so a tab and 4 spaces are the same depth). Anywhere else, including inside a quoted or
  unquoted value and anywhere in a `"""` text-reference body, a tab is kept as a tab. Writers
  should prefer spaces for indentation and `\t` in a quoted value for a tab

## Example: Things Fall Apart

```
# @docheader

* @document: http://example.org/classics/things-fall-apart
* title: Things Fall Apart knowledgebase
* @nodebase: http://example.org/classics/
* @schema: https://schema.org/
* @language: en

# TFA [Book]

* name: Things Fall Apart
* alternateName: TFA
* isbn: 9781841593272
* datePublished: 1958-06
* bookFormat -> Paperback
* author -> CAchebe
* publisher -> Heinemann

# CAchebe [Person]

* name: Chinua Achebe
* birthDate: 1930-11-16
* birthPlace -> Ogidi
* jobTitle: Novelist

# Heinemann [Organization]

* name: William Heinemann Ltd.
* foundingDate: 1930
* foundingLocation -> London
  * country -> UK
```

## Recursive Assertions Example

Assertions can have nested assertions:

```
# Boston [City]

* name: Boston
  * stateCode: MA
  * country -> USA
```

And a key demonstration, qualified values:

```
# Boston [City]

* temperature: 25
  * unit: Celsius
  * measurementMethod -> InfraredThermometer
```

In the second example, the `temperature` property has two nested assertions:
- A property `unit` with value "Celsius"
- An edge `measurementMethod` pointing to an `InfraredThermometer` node

## Explicit IRIs

You can use explicit IRIs with angle brackets:

```
* <https://schema.org/name>: Chinua Achebe
```

## Quoted Values

String values can be explicitly quoted:

```
* name: "Things Fall Apart"
* description: "A novel about pre-colonial Igbo society"
```

Use quotes when values contain special characters or when you want to explicitly mark something as a string.

## Long Text Blocks

Onya Literate supports two mechanisms for handling long text blocks as property values:

### 1. Markdown Indented Text

Use Markdown's standard mechanism for multi-line list items. After the initial property line, add blank lines followed by indented paragraphs (4+ spaces) to continue the text within the same bullet point:

```
# CAchebe [Person]

* name: Chinua Achebe
* bio: Chinua Achebe (1930–2013) was a Nigerian writer considered a founder of modern African literature.

    Known for his novel Things Fall Apart and for writing about African life from an African perspective, his work focused on the effects of colonialism, political corruption, and the clash between traditional and Western values.

    After the Nigerian Civil War, he became an English professor in the United States before returning to Nigeria to continue his academic and writing career.
* birthDate: 1930-11-16
```

The indented paragraphs are treated as part of the same property value, with newlines preserved. The rules:

- **Continuation lines** are the lines after a property line that are indented at least 2 spaces
  more than its bullet (its content column, as in Markdown; 4 is fine too) and don't start with
  `* ` (an indented `* ` line is a nested assertion). A blank line before a continuation is
  optional. Unindented text never continues a value.
- **The value is preserved exactly:** the first line, then the continuation lines joined by
  newlines, blank lines included as written. The continuation block's common indentation is
  removed; relative indentation within it is kept. Blank lines after the last continuation line
  separate it from what follows and aren't part of the value.
- **The first line may be empty** (`* bio:` followed by indented lines): the value is then the
  continuation lines alone.
- **Only properties with an unquoted first line** take a continuation. Indented text under an
  edge, a quoted or `<IRI>` value, or a `::` text reference is a parse error.
- **Directives and nested assertions come after the text**, as ordinary indented bullets. An
  inline `[=name]` id or a comment stays on the first line. Indented text after a nested
  assertion is a parse error rather than a second continuation.
- **Continuation text is literal**: an HTML comment inside it is part of the text. (A comment
  line *before* the text starts is an ordinary comment.)

The form is syntax only: a value written this way and the same value in a text reference (below)
parse to the same graph.

### 2. Text References

For longer text blocks or when you want to define text content separately from its usage, use text references with Python-style triple quotes:

```
# CAchebe [Person]

* name: Chinua Achebe
* bio:: achebe-bio  <!-- The double colon marks it as a text reference -->
* birthDate: 1930-11-16

:achebe-bio = """Chinua Achebe (1930–2013) was a Nigerian writer considered a founder of modern African literature, known for his novel Things Fall Apart and for writing about African life from an African perspective.

His work focused on the effects of colonialism, political corruption, and the clash between traditional and Western values, with works like Things Fall Apart and the "African Trilogy" exploring the Igbo experience. After the Nigerian Civil War, he became an English professor in the United States before returning to Nigeria to continue his academic and writing career.
"""
```

Text references:
- Use `::` after the property label to indicate a text reference
- Define the text content with `:reference-name = """content"""`
- Text references can be defined anywhere in the document, not necessarily before their usage
- Triple-quoted content preserves all whitespace and newlines exactly as written

## Serialization (`onya.serial.literate.write`)

Graphs can be written back to Onya Literate with `write()`. Supply the same bases used when authoring:

- `document`, `nodebase`, `schema` — written in `# @docheader`
- `prefixes` — extra vocabularies under `@iri` (the `schema` prefix is implied by `schema=` and is not repeated under `@iri`)
- `bracket_curie` — if true, non-schema labels use `<prefix:local>`; default is `prefix:local` (e.g. `acme:contactPoint`)
- `bracket_types` — if true, types use bracketed CURIE form in headers
- `strict_namespace_bases` — true by default: raise `NamespaceBaseError` on a separator-less `schema`/`nodebase`. `False` normalizes it (append `/`) with a warning instead (see Round-trip guarantee below)
- `multiline` — how multi-line property values are written: `'textref'` (default, a `::` text reference) or `'indent'` (indented continuation text, see [Long Text Blocks](#long-text-blocks))
- `partial_comments` — true by default: follow the header of each `@partial` node with a comment saying it isn't described in full here

**Partial nodes.** A node the graph holds no declaration of (an edge target nothing declared, or a node just outside a `subgraph` copy, even one given facts since) is listed under `@partial` in the docheader and still written as a block of its own (see [Partial nodes](#partial-nodes-partial)).

**How a value is written.** `write()` picks the first form that reads back exactly: the requested multi-line form, when it can hold the value; otherwise a double-quoted value with escapes (`\\`, `\"`, `\n`, `\t`, `\r`), which can hold any string. A text reference can't hold a value containing `"""`, one ending in `"` (it would merge with the closing delimiter), or one containing a tab or carriage return. A single-line value is written bare when that is unambiguous, and quoted otherwise: whitespace, `:`, `"`, `\`, a leading `'` or `<`, or a `<!--`. `write()` never emits a literal tab.

An assertion's `@id` and `@as` are emitted as nested directive lines at every depth. `@as` is currently always emitted inline on each property (no generated `@interpretations` factoring), with interpretation IRIs rendered back to reserved bare names or declared abbreviations where they apply. The writer never consults an interpretation registry: serialization is a model operation, and its output must not vary with installed plugins.

Document-node assertions are emitted as top-level `@docheader` bullets through the same path as body-node assertions — `@id`, `@as`, nested assertions, and edges all round-trip — so a rich document node survives `write → read` in place. The document node itself is never written as a separate `#` block; its id and implicit `onya:Document` type remain directive-driven (`@document`).

### Round-trip guarantee

`read` and `write` are inverses: `read(write(g))` yields a graph equal to `g` (nodes, types, properties, edges, nested assertions, `@id`s, interpretations, and which nodes are declared). **Every string value is preserved exactly**, in either `multiline` mode, whatever it contains: newlines and blank runs, tabs, quotes and `"""`, backslashes, comment markers, and lines that look like bullets or headers. This holds for **any** namespace arguments to `write`, because bare-name compaction is applied only to IRIs that genuinely live under a declared base, and every other IRI falls back to explicit `<full-iri>` form. Two consequences:

- **The precondition is separator-terminated bases.** Bare node ids, labels, and types join `@nodebase`/`@schema`/`@typebase` by pure concatenation (see [Vocabulary prefixes](#vocabulary-prefixes-iri)), so a base must end in `/`, `#`, or `?`; otherwise reparse mints mashed IRIs (`…/vocab` + `title` → `…/vocabtitle`). `write` guarantees this on output: a separator-less `schema`/`nodebase` raises `NamespaceBaseError` — parity with the parser's read-side check — or, under `write(..., strict_namespace_bases=False)`, is normalized (append `/`) with a warning.
- **Faithfulness does not require the *original* convention; readability does.** With no namespace hints, `write` emits everything in explicit `<full-iri>` form — correct, but verbose. Recovering the compact authoring convention (bare schema names, CURIE prefixes) requires the docheader namespaces the graph no longer remembers; `read` returns them on `ParseResult` (`schema`, `nodebase`, `typebase`, `prefixes`) precisely so a consumer can re-serialize with `write(..., schema=r.schema, nodebase=r.nodebase, prefixes=r.prefixes)`. A store that re-serializes on write (e.g. `put(merge=True)`) preserves an authored file's convention this way, keeping the on-disk form stable and diff-friendly across round trips.

## Optional assertion provenance (`@source`, `@method`, `@confidence`, `@asOf`)

Some workflows want document-level provenance without making it part of the core model. The parser can optionally tag **every created assertion** (including nested assertions but excluding document header declarations) with a sub-property:

- `@source`: the `@document` IRI of the source document

Parsers will generally turn this **off by default** to avoid graph bloat.

A related but distinct need arises when *multiple methods* (a deterministic parser, a local Named Entity Recognition (NER) and Relation Extraction (RE) (NER/RE) pass, an LLM cross-reference step, human curation, …) write into one shared graph and corroborate the same facts. Two further reserved sub-properties record, per assertion, which method produced it and how confident that method was:

- `@method`: an **edge**, nested directly under the assertion it describes. Its target is a node identifying the method (an IRI—a real, describable node, so method metadata can be attached to it elsewhere in the graph without repeating strings).
- `@confidence`: a **property** nested *under* a specific `@method` edge—not a sibling of it. Its value is an ordinary string; a nested `@as: number` is optional and recommended for consumers that want it typed, but is not required to read it.

```
* value: "5323000000"
    * @method → https://example.org/xbrl-tag
        * @confidence: 1.0
            * @as: number
```

- `@asOf`: a **property** nested directly under the assertion it describes, with an ISO 8601 date or time as its value: *when this was true*, as distinct from when it was written down. A value read from a database can carry its own as-of time. Nothing in the core model reads it.

Unlike `@source`, `@method`, `@confidence` and `@asOf` are **filled in by the caller**; there is no parser flag and no directive handling. They are ordinary reserved-vocabulary assertions, authorable directly in Onya Literate (exactly as shown above) or via `add_edge`/`add_property`, exactly like hand-authoring `@source` would work today. See `onya.provenance` for a small read-accessor surface (`list_provenance`, `highest_confidence`) mirroring `onya.interp.value_of()`'s stance: honored on demand, never ambiently, and asserting no canonical confidence scale.

## Do-not-persist marker (`@transient`, `@reason`)

Some graphs are copies that must never be written back to where the original lives: a view that carries values read from a sidecar would make the graph swallow them, and a graph with sensitive assertions withheld is missing data that a write would destroy. A graph says so itself, so the warning survives being written out as text and read back:

```
# chuks [Student]
* @transient: true
    * @reason: redacted for a partner viewer
```

- `@transient` is a **property on a node**, with the value `true`. It marks each node that makes the copy unsafe, so a subgraph taken from the copy still carries it.
- `@reason` is a property nested under it: text saying why. It may be repeated. Anything else nested under `@transient` belongs to the layer that made the mark (a circum view nests its `@method` and `@asOf` there).
- The core model reads nothing from it. It is a **contract with persistence**: a store's `put` raises `TransientError` for a graph with any `@transient` node, naming the nodes and the reasons, and `onya.transient.check_persistable(g)` does the same check for other writers. Nothing removes the mark but the layer that put it there (`onya.circum.strip` removes a view's); a lossy copy has no way back, so put the original.
- Author it by hand when a graph you build is a working copy: `* @transient: true` on any node, with a `@reason`.

## Model Summary

```
Graph
  └── Node (identified by IRI)
      ├── types: set[IRI]
      ├── properties: set[Property]
      └── edges: set[Edge]

Property (assertion: origin + label, anonymous by default)
  ├── origin: Node | Property | Edge
  ├── label: IRI
  ├── value: str
  ├── id: IRI | None        (absent by default; see Assertion Identifiers)
  ├── interp: IRI | None    (absent by default; see Interpretations)
  ├── properties: set[Property]
  └── edges: set[Edge]

Edge (assertion: origin + label, anonymous by default)
  ├── origin: Node | Property | Edge
  ├── label: IRI
  ├── target: Node
  ├── id: IRI | None        (absent by default; see Assertion Identifiers)
  ├── interp: IRI | None    (reserved; `@as` on an edge is ignored with a warning)
  ├── properties: set[Property]
  └── edges: set[Edge]
```

# Design Principles

1. **Simplicity**: Core model uses only nodes, edges, and properties
2. **IRI-based**: All identifiers are IRIs for global uniqueness
3. **String values only, contracts above**: The core stores only strings, unconditionally valid; how a value is meant to be read is a layered data contract (an interpretation), recorded in the model and honored only at boundaries a consumer chooses
4. **No pervasive ordering**: Use sets for assertions; ordering can be added when needed
5. **Recursive assertions**: Edges and properties are first-class, can have their own assertions
6. **Graph, not model**: The container is a "graph", elements within use "assertions" terminology

# Relationship to Other Models

Onya is similar to RDF but simpler:
- Similar: IRIs, triples (s-p-o), reification via recursive structure
- Simpler: No literals beyond strings, no blank nodes, uniform treatment of properties/edges
- Different: Assertions are anonymous by default but may be given an identifier on demand; properties are always strings, with value typing available as layered, on-demand data contracts rather than as XSD-style typed literals baked into the model

The recursive assertion model is reminiscent of property graphs but more uniform:
- Similar: Nodes and edges both can have properties
- Different: Properties can also have edges, all via the same mechanism
