#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# demo/query_basic/query_demo.py

'''
Demo: everyday retrieval from an Onya graph with plain Python; no query language.

Loads a few dozen people (people.onya.md) from disk, persists them to SQLite, reads them back,
then answers typical questions with the graph API and ordinary comprehensions. The last
section asks the store directly, without materializing the graph at all.

Usage (from repo root, after `uv pip install .`):
    python demo/query_basic/query_demo.py              # SQLite DB in a temp dir
    python demo/query_basic/query_demo.py people.db    # or keep the DB around

See view_demo.py for the same data shown through onya.view.
'''

import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from onya import interp
from onya.serial.literate import read
from onya.store.sync import connect

HERE = Path(__file__).parent
SCHEMA = 'https://schema.org/'
PEOPLE = 'http://example.org/people/'


def age(person) -> int:
    '''The value is stored as a string; the docheader's `age: integer` contract makes it an int.'''
    return interp.value_of(next(person.getprop('age')))


def heading(text):
    print(f'\n== {text}')


def main(db_path=None):
    # 1. Load from disk, persist to SQLite, read back. Nothing below cares which store it came from.
    parsed = read((HERE / 'people.onya.md').read_text())
    name = parsed.doc_iri
    db_path = db_path or Path(tempfile.mkdtemp()) / 'people.db'
    with connect(f'sqlite:{db_path}') as store:
        store.put(name, parsed.graph, merge=False)
        g = store.get(name)
        print(f'Stored {len(g)} nodes in {db_path}')

        # 2. The one-liner: a node by id, a property by label
        chuks = g[PEOPLE + 'Chuks']
        age_prop = next(chuks.getprop('https://schema.org/age'))
        heading('Chuks')
        print(f'age.value = {age_prop.value!r}  (the stored string)')
        print(f'value_of(age) = {interp.value_of(age_prop)!r}  (the contract, honored on request)')
        # Labels also take CURIEs or bare @schema names, and there are convenience readers
        print(f'name: {chuks.one("name")}, works for: {chuks.one_target("worksFor").one("name")}')

        people = list(g.typematch('Person'))

        # 3. Filter + sort: a comprehension over typed nodes
        heading('People 50 and over, oldest first')
        for p in sorted((p for p in people if age(p) >= 50), key=age, reverse=True):
            print(f'  {age(p):3}  {p.one("name")} ({p.one("jobTitle")})')

        # 4. Aggregate: follow an edge, count by the target's name
        heading('Head count by city')
        by_city = Counter(p.one_target('homeLocation').one('name') for p in people)
        for city, n in by_city.most_common():
            print(f'  {city:8} {n}')

        heading('Average age by employer')
        ages = defaultdict(list)
        for p in people:
            if (org := p.one_target('worksFor')) is not None:
                ages[org.one('name')].append(age(p))
        for org, xs in sorted(ages.items(), key=lambda kv: sum(kv[1]) / len(kv[1])):
            print(f'  {org:24} {sum(xs) / len(xs):5.1f}  (n={len(xs)})')

        # 5. Reverse edges: "who points here?" comes from an index, not a scan
        heading('Who works at Asoke Labs?')
        asoke = g[PEOPLE + 'Asoke']
        for e in sorted(g.inbound(asoke, label='worksFor'), key=lambda e: e.origin.one('name')):
            print(f'  {e.origin.one("name")} — {e.origin.one("jobTitle")}')

        # 6. Two-hop traversal: friends of friends Chuks doesn't already know
        heading("Friends of Chuks's friends, not yet known to Chuks")
        friends = set(chuks.targets('knows'))
        fof = {f2 for f in friends for f2 in f.targets('knows')} - friends - {chuks}
        for p in sorted(fof, key=lambda p: p.one('name')):
            via = [f.one('name') for f in friends if p in f.targets('knows')]
            print(f'  {p.one("name"):24} via {", ".join(via)}')

        # 7. Edges carry their own assertions: read the nested startDate off each `knows`
        heading('Friendships that started before 2008')
        old = [(interp.value_of(next(e.getprop('startDate'))), e.origin.one('name'), e.target.one('name'))
               for e in g.select(label='knows') if interp.value_of(next(e.getprop('startDate'))) < 2008]
        for year, a, b in sorted(old):
            print(f'  {year}  {a} → {b}')

        # 8. Pattern match on any component: who are the software engineers in Lagos?
        heading('Software engineers in Lagos')
        lagos = g[PEOPLE + 'Lagos']
        engineers = {a.origin for a in g.select(label='jobTitle', value='Software Engineer')}
        in_lagos = {e.origin for e in g.select(label='homeLocation', target=lagos)}
        print('  ' + ', '.join(sorted(p.one('name') for p in engineers & in_lagos)))

        # 9. Typo-tolerant lookup: "which node does the user mean?"
        heading('search("ngozi okonkow")')
        for hit in g.search('ngozi okonkow', types=['Person'], limit=3):
            print(f'  {hit.value:24} tier={hit.tier} score={hit.score:.2f}')

        # 10. The same kinds of question asked of the store directly — no graph loaded
        heading('Straight from SQLite (no get())')
        hits = store.search(name, 'kwame mensa', labels=[SCHEMA + 'name'])
        print(f'  search "kwame mensa" → {hits[0].value} ({hits[0].tier}, {hits[0].score:.2f})')
        cities = store.nodes_by_type(name, SCHEMA + 'City')
        print(f'  cities: {", ".join(sorted(str(c).rsplit("/", 1)[-1] for c in cities))}')
        knows_chuks = store.match(name, label=SCHEMA + 'knows', target=PEOPLE + 'Chuks')
        print(f'  who knows Chuks: {", ".join(sorted(str(o).rsplit("/", 1)[-1] for o, *_ in knows_chuks))}')
        # `where` compares a nested property of each matched assertion
        recent = store.match(name, label=SCHEMA + 'knows', where=(SCHEMA + 'startDate', '>=', 2023))
        print(f'  friendships since 2023: {len(recent)}')
        # Only Chuks's neighborhood, materialized as a small graph
        nbhd = store.subgraph(name, {PEOPLE + 'Chuks'}, hops=1)
        print(f'  Chuks + 1 hop: {len(nbhd)} nodes, of {len(g)}')


if __name__ == '__main__':
    main(*sys.argv[1:2])
