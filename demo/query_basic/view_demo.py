#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# demo/query_basic/view_demo.py

'''
Demo: the same people graph as query_demo.py, retrieved through onya.view.

Instead of writing traversal code per question, declare *what to show* for each kind of node—
fields, edges to follow (outbound or inbound); what to show of each link and of the link itself—
and `view.project` returns plain, ordered data. Rendering it (here: text and JSON) is up to you.
`view.project_from_store` does the same against SQLite, fetching only the neighborhood the view
needs.

Usage (from the repo root, after `uv pip install .`):
    python demo/query_basic/view_demo.py
'''

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from onya import view
from onya.serial.literate import read
from onya.store import connect as connect_async
from onya.store.sync import connect

HERE = Path(__file__).parent
PEOPLE = 'http://example.org/people/'

# Plain data, so it could just as well live in a TOML/YAML/JSON file next to the app.
# Labels are bare @schema names (or CURIEs/IRIs), resolved against the graph's prefixes.
SPECS = view.load([
    {'type': 'Person',
     'title': ['name'],
     'fields': ['age', 'jobTitle'],
     'follow': [
         {'edge': 'worksFor', 'as': 'employer', 'title': ['name'], 'show': []},
         {'edge': 'homeLocation', 'as': 'city', 'title': ['name'], 'show': []},
         # Outbound friendships, with the startDate asserted on each `knows` edge (sorted by title)
         {'edge': 'knows', 'as': 'friends', 'title': ['name'], 'show': ['jobTitle'], 'edge_props': ['startDate']},
         # …and who lists *this* person as a friend
         {'inbound': 'knows', 'as': 'known_by', 'title': ['name'], 'show': []},
     ]},
    {'type': 'Organization',
     'title': ['name'],
     'follow': [
         {'edge': 'location', 'as': 'based_in', 'title': ['name'], 'show': ['addressCountry']},
         {'inbound': 'worksFor', 'as': 'staff', 'title': ['name'], 'show': ['jobTitle', 'age'], 'order_by': '-age'},
     ]},
    {'type': 'City',
     'title': ['name'],
     'fields': ['addressCountry'],
     'follow': [{'inbound': 'homeLocation', 'as': 'residents', 'title': ['name'], 'show': ['jobTitle'], 'limit': 5}]},
])

# A second, narrow view for list/table rows; forced with spec= rather than chosen by type
ROW = {'type': 'Person', 'fields': ['name', 'age', 'jobTitle'],
       'follow': [{'edge': 'worksFor', 'as': 'employer', 'title': ['name'], 'show': []}]}


def heading(text):
    print(f'\n== {text}')


def main(db_path=None):
    parsed = read((HERE / 'people.onya.md').read_text())
    name = parsed.doc_iri
    db_path = db_path or Path(tempfile.mkdtemp()) / 'people.db'
    with connect(f'sqlite:{db_path}') as store:
        store.put(name, parsed.graph, merge=False)
        g = store.get(name)

        # 1. One node, one call: the spec for its type decides what comes back
        heading('A person')
        chuks = view.project(g, PEOPLE + 'Chuks', SPECS)
        print(view.to_text(chuks))

        heading('...which is just data (JSON for an API, a template, or an LLM tool call)')
        print(json.dumps(view.jsonable(chuks['friends'][0]), indent=2))

        # 2. Same call, different node type, different shape of answer
        heading('An organization: staff via inbound worksFor, oldest first')
        print(view.to_text(view.project(g, PEOPLE + 'Ridgeline', SPECS)))

        # 3. Search → project: find the node the user means, then show it
        heading('search("nairobi") → project (residents limited to 5)')
        hit = g.search('nairobi', types=['City'])[0]
        print(view.to_text(view.project(g, hit.node_id, SPECS)))

        # 4. Rows for a table: select with plain Python, project each with a narrow spec
        heading('Data people (rows)')
        data_people = sorted((p for p in g.typematch('Person') if 'Data' in p.one('jobTitle')),
                             key=lambda p: p.one('name'))
        for p in data_people:
            row = view.project(g, p, SPECS, spec=ROW)
            fields = dict(row['fields'])
            employer = row['employer'][0]['title'] if row['employer'] else '—'
            print(f'  {fields["name"]:22} {fields["age"]:3}  {fields["jobTitle"]:16} {employer}')

    # 5. Straight from the store: only the neighborhood the view needs is fetched (async API)
    heading('project_from_store (no get())')
    print(view.to_text(asyncio.run(project_from_db(db_path, name, PEOPLE + 'Asoke'))))


async def project_from_db(db_path, name, node_id):
    async with await connect_async(f'sqlite:{db_path}') as store:
        return await view.project_from_store(store, name, node_id, SPECS)


if __name__ == '__main__':
    main(*sys.argv[1:2])
