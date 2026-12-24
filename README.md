# HealthNav

HealthNav is a small telehealth waiting-room demo built for a data structures
and algorithms course. Patients pick their symptoms, are routed to a medical
specialty and wait in that specialty's queue; doctors see the queue and accept
the next patient; every open page updates live over WebSockets. A second
feature finds the pharmacies closest to the user by driving distance, using
Dijkstra's algorithm on the OpenStreetMap road network of Bengaluru.

The stack is Django 5.2, Django Channels (WebSockets, served by Daphne),
NetworkX and OSMnx. The application lives in [`QueueShuffle/`](QueueShuffle).

| Home | Patient waiting page | Doctor dashboard |
| --- | --- | --- |
| ![Home page with patient, doctor and pharmacy links](docs/screenshots/home.png) | ![Patient status page showing ticket P-3306 at position 2 of 3](docs/screenshots/patient-status.png) | ![Doctor dashboard listing three waiting tickets](docs/screenshots/doctor-dashboard.png) |

## Features

- Symptom form that routes a patient to Cardiology, Neurology or General
  Physician.
- One first-in, first-out queue per specialty, held in memory.
- A random ticket such as `P-4821` for each waiting patient. The ticket
  identifies the patient on screen without revealing how many people are ahead.
- Patient status page and doctor dashboard that update over a WebSocket when
  anyone joins or is accepted.
- Pharmacy locator: the five nearest pharmacies by road distance from the
  browser's location.
- No accounts. A patient is an anonymous Django session.

## Data structures and algorithms

Everything below describes the code as it is implemented, with the function
that does the work.

### Waiting queues (`core/queue_manager.py`)

| Structure | Python type | Purpose |
| --- | --- | --- |
| `PATIENT_QUEUES` | `dict` of `collections.deque` | One FIFO queue of session keys per specialty |
| `QUEUE_NUMBERS` | `dict` | Session key to ticket, present only while the patient waits |
| `_SPECIALTY_OF` | `dict` | Session key to specialty (reverse index) |
| `_NUMBERS_IN_USE` | `set` | Tickets currently handed out |

| Operation | Function | Cost |
| --- | --- | --- |
| Join a queue (enqueue at the right end) | `add_to_queue` | O(1) expected |
| Accept the next patient (dequeue from the left end) | `remove_from_queue` | O(1) |
| Position of one patient | `get_queue_position` | O(n), linear scan of the deque |
| Queue length | `get_queue_count` | O(1) |
| Is this session waiting, and where? | `find_specialty`, `is_in_any_queue` | O(1) average |
| List the queue for the dashboard | `get_queue_snapshot` | O(n) |
| Route symptoms to a specialty | `assign_specialty` | O(k) for k symptoms |

n is the number of patients waiting for one specialty.

A `deque` is used rather than a list because removing from the front of a list
is O(n), while `deque.popleft()` is O(1).

Service order is strictly arrival order. There is no priority queue: all
patients of a specialty are equal, and the random ticket plays no part in the
ordering. A session can wait in one queue at a time, and joining twice keeps
the original place.

Tickets are drawn uniformly from `P-1000` to `P-9999` and redrawn while the
draw is already in use (rejection sampling). With k of the 9,000 tickets in
use, the expected number of draws is 9000 / (9000 - k). A ticket is released
when its patient is accepted. If all 9,000 are held by waiting patients,
`add_to_queue` raises `QueueNumbersExhausted` and the form reports that the
queues are full.

Triage is a dictionary lookup. The first submitted symptom that has a mapping
decides the specialty; with no recognised symptom the patient goes to General
Physician.

All queue functions take one lock, because HTTP views and WebSocket consumers
can run on different threads.

### Pharmacy locator (`core/locator.py`)

The road network is a weighted directed graph, stored as a NetworkX
`MultiDiGraph` (nested dictionaries, i.e. adjacency lists). Nodes are road
junctions with a longitude and latitude. Edges are road segments whose
`length` attribute is the segment length in metres. A one-way street is a
single directed edge, and two junctions may be joined by several parallel
edges. OSMnx builds the graph from OpenStreetMap; for Bengaluru it had 153,227
nodes and 389,519 edges with data downloaded in October 2025.

A search has three steps.

| Step | Function | Cost |
| --- | --- | --- |
| Snap the user's coordinates to the nearest node | `RoadNetwork.nearest_node` | O(V), linear scan vectorised with NumPy |
| Shortest distance from that node to every reachable node | `RoadNetwork.distances_from` | O((V + E) log V) |
| Pick the 5 closest of P pharmacies | `nearest_pharmacies` | O(P log 5) with `heapq.nsmallest` |

The shortest-path step is Dijkstra's algorithm with a binary heap, as
implemented by NetworkX (`single_source_dijkstra_path_length`). It is run once
per search, from the user, instead of once per pharmacy. Properties that the
tests pin down on a small hand-checked graph:

- the distance from a node to itself is 0;
- between parallel edges the shortest one is used;
- one-way streets are followed only in their direction;
- a pharmacy that cannot be reached is left out of the results;
- pharmacies at equal distance keep their original order.

Dijkstra requires non-negative edge weights. Road lengths always are. NetworkX
treats an edge without a `length` as weight 1; OSMnx sets the attribute on
every edge, so this does not arise with the real data.

Pharmacies are OpenStreetMap features tagged `amenity=pharmacy` inside the
bounding box of the road network. Each is snapped to its nearest node once,
when the list is first loaded (O(P x V) in total).

## Architecture

```
Browser ──HTTP──> Django views (core/views.py) ──> queue_manager (in-memory queues)
   │                     │
   │                     └─ group_send("queue changed") ──> channel layer
   │                                                             │
   └──WebSocket──> QueueConsumer (core/consumers.py) <───────────┘
                        └─ reads this client's own position from queue_manager

Browser ──GET /api/find_pharmacies_dijkstra/──> async view ──> worker thread ──> locator
```

- `healthnav/asgi.py` routes HTTP to Django and `/ws/...` to Channels.
- `core/views.py` holds the pages and the pharmacy API. After a patient joins
  or is accepted, it sends one message to the specialty's channel-layer group.
- `core/consumers.py` holds `QueueConsumer`. Every open status page and
  dashboard has one WebSocket in its specialty's group. On a group message the
  consumer looks up the position of its own patient, identified by the session
  cookie on the WebSocket handshake, and sends only that. No client receives
  another patient's session key or position.
- `core/queue_manager.py` holds the queues. It has no Django dependencies.
- `core/locator.py` holds the road network and the search. The graph and the
  pharmacy list are downloaded on the first search and kept in memory. OSMnx is
  imported only then, so the queue pages start quickly without it.

### Routes

| Route | Purpose |
| --- | --- |
| `/` | Home: choose patient, doctor or pharmacy locator |
| `/patient/form/` | Symptom form |
| `/patient/submit/` | POST target of the form; joins a queue |
| `/patient/status/<specialty>/` | Ticket and live position |
| `/doctor/select/` | Choose a specialty |
| `/doctor/dashboard/<specialty>/` | Live queue with an "Accept Patient" button |
| `/doctor/accept/<specialty>/` | POST: accept the patient at the front |
| `/dijkstra-locator/` | Pharmacy locator page |
| `/api/find_pharmacies_dijkstra/?lat=..&lon=..` | JSON: five nearest pharmacies |
| `ws://<host>/ws/queue/<specialty>/` | WebSocket for queue updates |

The WebSocket client may send `{"action": "get_position"}`. The server sends
`{"type": "position_update" | "queue_update", "position": 2, "total": 3,
"queue_number": "P-4821"}`. A position of `-1` means the patient is no longer
waiting.

## Setup

Python 3.11 or newer is required. The commands below were run on Linux with
Python 3.11.

```bash
git clone https://github.com/gogul098/DSA-.git
cd DSA-/QueueShuffle

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python manage.py migrate           # creates db.sqlite3 (sessions and admin tables)
python manage.py runserver         # http://127.0.0.1:8000/
```

`runserver` is Daphne's development server, so WebSockets work without any
other process. To try the queue, open the patient form in two different
browsers (or one normal and one private window, since a patient is a session
cookie) and the doctor dashboard in a third tab.

With [uv](https://docs.astral.sh/uv/), `uv sync` installs the same pinned
versions from `uv.lock`. `requirements.txt` is exported from that lock file:

```bash
uv export --frozen --no-hashes --no-emit-project -o requirements.txt
```

### Pharmacy locator

The locator needs internet access and a location inside Bengaluru. The first
search after the server starts downloads the road network and the pharmacies
from OpenStreetMap (the Overpass API) and builds the graph. Building it took
about a minute and about 1.7 GB of memory on a 2-core machine, and the download
comes on top of that. OSMnx stores the raw responses in `QueueShuffle/cache/`
(git-ignored), so later starts skip the download. After that, a search took
about 0.9 seconds on the same machine.

### Configuration

All settings have defaults that suit local development.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DJANGO_DEBUG` | `1` | Set to `0` for anything other people can reach |
| `DJANGO_SECRET_KEY` | dev-only key | Required when `DJANGO_DEBUG=0` |
| `DJANGO_ALLOWED_HOSTS` | empty (localhost only) | Comma-separated host names |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated origins, e.g. `https://*.replit.dev` |
| `DJANGO_DB_PATH` | `QueueShuffle/db.sqlite3` | SQLite file |
| `REDIS_URL` | unset | If set, Channels uses Redis instead of the in-memory layer |

### Replit

The project was first built on Replit. `.replit` runs `start.sh`, which starts
Redis, sets `REDIS_URL` and the Replit host names, applies migrations and
starts Daphne on port 5000.

## Tests

```bash
cd QueueShuffle
python manage.py test
```

This runs 79 tests in about a second. They need no network, no Redis and no
existing database.

| File | Covers |
| --- | --- |
| `core/tests/test_queue_manager.py` | FIFO order, positions, empty and unknown queues, ticket allocation and release, concurrent joins, triage |
| `core/tests/test_locator.py` | Dijkstra distances on a hand-checked graph, one-way and parallel edges, unreachable nodes, ranking, ties, snapping, the pharmacy query |
| `core/tests/test_views.py` | Every page, the patient and doctor flows, 404s, input validation of the pharmacy API |
| `core/tests/test_consumers.py` | The WebSocket consumer with the in-memory channel layer |

The OpenStreetMap download itself (`load_network`, `load_pharmacies`) is not
covered, because the tests do not use the network. OSMnx is replaced by a stub
where the code calls it.

## Repository layout

```
.
├── QueueShuffle/               the application
│   ├── manage.py
│   ├── healthnav/              Django project: settings, urls, asgi
│   ├── core/
│   │   ├── queue_manager.py    queues, tickets, triage
│   │   ├── locator.py          road graph, Dijkstra, nearest pharmacies
│   │   ├── consumers.py        WebSocket consumer
│   │   ├── routing.py          WebSocket URL
│   │   ├── views.py            pages and JSON API
│   │   ├── templates/core/     HTML pages with inline CSS and JavaScript
│   │   └── tests/
│   ├── pyproject.toml, uv.lock, requirements.txt
│   ├── .replit, start.sh       Replit launcher
│   └── replit.md               notes kept for the Replit agent
├── healthnav_project copy/     first prototype, see below
└── docs/screenshots/
```

### The first prototype

[`healthnav_project copy/`](healthnav_project%20copy) is the first version of
the project, from September 2025: a single page with a symptom checker that
walks a hand-built decision tree (`TreeNode` in `core/views.py`) and a
pharmacy search that uses A* with a straight-line heuristic. It is kept for
reference only. It has no tests, it imports SciPy, which is not among this
repository's dependencies, and its pharmacy search ignores the caller's
location in favour of a fixed test point.

## Limitations

- Queues and tickets live in the memory of one server process. They are lost
  on restart and are not shared between processes, even with Redis: Redis only
  carries the "queue changed" notifications.
- There is no authentication. Anyone who can reach the site can open a doctor
  dashboard and accept patients.
- A patient is a browser session. Clearing cookies loses the place in the
  queue, and the entry stays until a doctor accepts it.
- At most 9,000 patients can wait at once across all specialties, because that
  is the size of the ticket range.
- Finding a patient's position is a linear scan, and each queue change makes
  every connected client of that specialty do one.
- The locator covers Bengaluru only, and a location more than 5 km from the
  nearest road junction in its network is rejected. Distances are road lengths in metres, not
  travel times. Only pharmacies mapped as points are included, and each is
  treated as if it stood at its nearest road junction.
- Each search runs Dijkstra over the whole city graph. That is fine for a demo
  and would need a distance cut-off or precomputation under real load.
- `DJANGO_DEBUG` defaults to on, for local use. The deployment settings in the
  table above must be set before exposing the app.
