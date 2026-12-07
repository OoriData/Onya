Basic, API-based Onya query

Retrieval from an Onya graph without a query language: the graph API plus ordinary Python, and
declarative views. The demos load the same few dozen people from disk, persist them to SQLite,
and read them back.

# Running the demo

From the repository root:

```bash
uv pip install .
python demo/query_basic/query_demo.py      # plain Python over the graph API
python demo/query_basic/view_demo.py       # the same data through onya.view
```

Each takes an optional SQLite path to keep the database (default: a temporary directory).

# The data

`people.onya.md` has 36 `Person` nodes (`name`, `age`, `jobTitle`, `worksFor ->`, `homeLocation ->`,
`knows ->` with a nested `startDate` on each friendship), five `Organization`s and five `City`s.
The docheader declares `age` and `startDate` as `integer`, so `onya.interp.value_of` returns ints
while the graph keeps the strings.

# `query_demo.py`: plain Python

It starts where the README does:

```python
age = next(chuks.getprop('https://schema.org/age'))
age.value               # '28'
interp.value_of(age)    # 28
```

and goes on to filter and sort (`typematch` + a comprehension), group by an edge's target
(`one_target`), reverse edges (`g.inbound`: who works at Asoke Labs?), a two-hop traversal (friends
of friends), assertions on edges (friendships begun before 2008), single-pattern matching
(`g.select` by value and by target), typo-tolerant lookup (`g.search`), and the same kinds of
question asked of SQLite directly, without loading the graph (`store.search`, `nodes_by_type`,
`match` with `target=` and `where=`, `subgraph`).

# `view_demo.py`: `onya.view`

One spec per node type says which fields to show and which edges to follow, outbound or inbound,
with what to show of each link and of the link itself. `view.project(g, node, SPECS)` returns
plain, ordered data, so the same call gives a person (friends with each friendship's start year,
and who lists them as a friend), an organization (staff, oldest first) or a city. Then:
search → project, table rows from a narrow forced spec, and `view.project_from_store`, which
fetches only the neighborhood the view needs from SQLite.
