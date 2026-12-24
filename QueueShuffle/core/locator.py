"""Nearest-pharmacy search over a road network with Dijkstra's algorithm.

The road network is a weighted directed graph: nodes are road junctions with
longitude/latitude (``x``/``y``), edges are road segments whose ``length``
attribute is the segment length in metres. One-way streets are single
directed edges, so the distance from A to B can differ from B to A.

A search does three things:

1. snap the user's coordinates to the nearest graph node (linear scan);
2. run Dijkstra once from that node, which yields the shortest driving
   distance to every reachable node;
3. look each pharmacy's node up in that result and keep the closest few.

The graph and the pharmacy list come from OpenStreetMap through OSMnx and are
downloaded once per process, on the first search. OSMnx is imported lazily so
that the rest of the application, and the tests, work without it.
"""

import heapq
import logging
import math
import threading
import time

import networkx as nx

logger = logging.getLogger(__name__)

PLACE = 'Bengaluru, India'
PHARMACY_TAGS = {'amenity': 'pharmacy'}
MAX_RESULTS = 5
UNNAMED = 'Unnamed Pharmacy'

# A user further than this from every road in the graph is outside the area
# the graph covers, and snapping them to its edge would give wrong distances.
MAX_SNAP_METRES = 5000

EARTH_RADIUS_METRES = 6371000
_SNAP_BATCH = 64


class OutsideServiceArea(ValueError):
    """The requested location is not near any road in the loaded network."""


class RoadNetwork:
    """A road graph plus coordinate arrays for nearest-node lookups."""

    def __init__(self, graph):
        import numpy as np

        if graph.number_of_nodes() == 0:
            raise ValueError('the road network has no nodes')
        self.graph = graph
        self.node_ids = list(graph.nodes)
        self._lats = np.radians([graph.nodes[node]['y'] for node in self.node_ids])
        self._lons = np.radians([graph.nodes[node]['x'] for node in self.node_ids])

    @property
    def bounds(self):
        """Bounding box of the nodes in degrees as (west, south, east, north)."""
        return (
            math.degrees(self._lons.min()),
            math.degrees(self._lats.min()),
            math.degrees(self._lons.max()),
            math.degrees(self._lats.max()),
        )

    def nearest_nodes(self, lats, lons):
        """Snap points to their closest nodes.

        Returns a list of (node id, distance in metres), one per point.
        Distances use the equirectangular approximation, which is accurate to
        well under a metre over a city. O(V) per point, vectorised with NumPy.
        """
        import numpy as np

        lats = np.radians(np.asarray(lats, dtype=float))
        lons = np.radians(np.asarray(lons, dtype=float))
        snapped = []
        for start in range(0, len(lats), _SNAP_BATCH):
            lat = lats[start:start + _SNAP_BATCH, None]
            lon = lons[start:start + _SNAP_BATCH, None]
            east = (self._lons[None, :] - lon) * np.cos(lat)
            north = self._lats[None, :] - lat
            squared = east * east + north * north
            closest = squared.argmin(axis=1)
            metres = np.sqrt(squared[np.arange(len(closest)), closest]) * EARTH_RADIUS_METRES
            snapped.extend(
                (self.node_ids[index], float(distance))
                for index, distance in zip(closest, metres)
            )
        return snapped

    def nearest_node(self, lat, lon):
        """Snap one point; returns (node id, distance in metres)."""
        return self.nearest_nodes([lat], [lon])[0]

    def distances_from(self, source):
        """Shortest driving distance in metres from source to every node it can reach.

        One run of Dijkstra's algorithm with a binary heap (NetworkX):
        O((V + E) log V). Unreachable nodes are absent from the result.
        """
        return nx.single_source_dijkstra_path_length(self.graph, source, weight='length')


def nearest_pharmacies(network, source, pharmacies, limit=MAX_RESULTS):
    """Return the ``limit`` pharmacies closest to ``source`` by driving distance.

    ``pharmacies`` is an iterable of (name, node id). The result is a list of
    (name, metres) sorted by distance; pharmacies that cannot be reached from
    ``source`` are left out and equal distances keep their input order.
    Dijkstra runs once, then selecting k of P pharmacies costs O(P log k).
    """
    distances = network.distances_from(source)
    reachable = (
        (name, distances[node]) for name, node in pharmacies if node in distances
    )
    return heapq.nsmallest(limit, reachable, key=lambda item: item[1])


_NETWORK = None
_PHARMACIES = None
_LOAD_LOCK = threading.Lock()


def _osmnx():
    import osmnx as ox
    from django.conf import settings

    # Keep the HTTP cache next to manage.py whatever the working directory is.
    ox.settings.cache_folder = str(settings.BASE_DIR / 'cache')
    return ox


def load_network():
    """Download (once) and return the drivable road network for PLACE."""
    global _NETWORK
    with _LOAD_LOCK:
        if _NETWORK is None:
            logger.info('Loading the road network for %s; this happens once.', PLACE)
            started = time.monotonic()
            graph = _osmnx().graph_from_place(PLACE, network_type='drive')
            _NETWORK = RoadNetwork(graph)
            logger.info(
                'Road network ready: %d nodes, %d edges in %.1f s.',
                graph.number_of_nodes(), graph.number_of_edges(),
                time.monotonic() - started,
            )
        return _NETWORK


def fetch_pharmacies(network, ox):
    """Query OpenStreetMap for pharmacies and snap each to a graph node."""
    try:
        # OSMnx 2 takes the box as (left, bottom, right, top), which is the
        # (west, south, east, north) order that RoadNetwork.bounds returns.
        features = ox.features_from_bbox(network.bounds, PHARMACY_TAGS)
    except ValueError as exc:
        # OSMnx signals "nothing matched" with this ValueError subclass, which
        # it does not export publicly.
        if type(exc).__name__ != 'InsufficientResponseError':
            raise
        return []
    points = features[features.geom_type == 'Point']
    if points.empty:
        return []
    if 'name' in points.columns:
        names = [name if isinstance(name, str) else UNNAMED for name in points['name']]
    else:
        names = [UNNAMED] * len(points)
    snapped = network.nearest_nodes(points.geometry.y, points.geometry.x)
    return [(name, node) for name, (node, _metres) in zip(names, snapped)]


def load_pharmacies(network):
    """Download (once) and return the pharmacies as a list of (name, node id)."""
    global _PHARMACIES
    with _LOAD_LOCK:
        if _PHARMACIES is None:
            started = time.monotonic()
            _PHARMACIES = fetch_pharmacies(network, _osmnx())
            logger.info(
                'Loaded %d pharmacies in %.1f s.',
                len(_PHARMACIES), time.monotonic() - started,
            )
        return _PHARMACIES


def find_nearest_pharmacies(lat, lon, limit=MAX_RESULTS):
    """Return up to ``limit`` (name, metres) pairs for a user location.

    Raises OutsideServiceArea if the location is not within MAX_SNAP_METRES
    of the road network.
    """
    network = load_network()
    source, snap_metres = network.nearest_node(lat, lon)
    if snap_metres > MAX_SNAP_METRES:
        raise OutsideServiceArea(
            f'This location is outside the area covered by the road network ({PLACE}).'
        )
    return nearest_pharmacies(network, source, load_pharmacies(network), limit)
