import importlib.util
import unittest
from unittest import mock

import networkx as nx
from django.test import SimpleTestCase

from core import locator


def build_graph():
    r"""A small road network whose shortest paths can be checked by hand.

            4
          /   \            edge lengths in metres
       50/     \30
        /       \
       1 ======= 2 ------- 3 <------ 5         6 (isolated)
          100,70     100        10

    1-2, 2-3, 1-4 and 4-3 are two-way streets. 1 -> 2 also has a second,
    shorter parallel edge (70 m). 1 -> 3 has a direct 500 m edge that is
    longer than the detour through 4. 5 -> 3 is one-way, so nothing reaches
    5, and 6 has no roads at all.
    """
    graph = nx.MultiDiGraph()
    nodes = {
        1: (77.000, 13.000),
        2: (77.010, 13.000),
        3: (77.020, 13.000),
        4: (77.010, 13.010),
        5: (77.030, 13.000),
        6: (77.050, 13.050),
    }
    for node, (lon, lat) in nodes.items():
        graph.add_node(node, x=lon, y=lat)
    for a, b, length in [(1, 2, 100), (2, 3, 100), (1, 4, 50), (4, 3, 30)]:
        graph.add_edge(a, b, length=length)
        graph.add_edge(b, a, length=length)
    graph.add_edge(1, 2, length=70)
    graph.add_edge(1, 3, length=500)
    graph.add_edge(5, 3, length=10)
    return graph


class DijkstraTests(SimpleTestCase):
    def setUp(self):
        self.network = locator.RoadNetwork(build_graph())

    def test_shortest_distances_from_node_1(self):
        # 1->4 = 50; 1->4->3 = 80 beats 1->2->3 = 170 and the direct 500;
        # 1->2 uses the 70 m parallel edge. 5 and 6 are unreachable.
        self.assertEqual(self.network.distances_from(1), {1: 0, 4: 50, 2: 70, 3: 80})

    def test_source_is_at_distance_zero_from_itself(self):
        self.assertEqual(self.network.distances_from(3)[3], 0)

    def test_one_way_street_is_followed_in_its_direction_only(self):
        # 5->3 = 10, 5->3->4 = 40, 5->3->4->1 = 90, 5->3->2 = 110.
        self.assertEqual(self.network.distances_from(5), {5: 0, 3: 10, 4: 40, 1: 90, 2: 110})
        self.assertNotIn(5, self.network.distances_from(3))

    def test_isolated_node_reaches_only_itself(self):
        self.assertEqual(self.network.distances_from(6), {6: 0})

    def test_return_trip_does_not_use_the_one_way_parallel_edge(self):
        # The 70 m edge only runs 1 -> 2, so 2 -> 1 is the 100 m street.
        self.assertEqual(self.network.distances_from(2)[1], 100)


class NearestPharmaciesTests(SimpleTestCase):
    def setUp(self):
        self.network = locator.RoadNetwork(build_graph())

    def test_pharmacies_are_ranked_by_driving_distance(self):
        pharmacies = [('Far', 3), ('Near', 4), ('Middle', 2)]

        self.assertEqual(
            locator.nearest_pharmacies(self.network, 1, pharmacies),
            [('Near', 50), ('Middle', 70), ('Far', 80)],
        )

    def test_unreachable_pharmacies_are_left_out(self):
        pharmacies = [('Behind one-way', 5), ('Island', 6), ('Reachable', 3)]

        self.assertEqual(
            locator.nearest_pharmacies(self.network, 1, pharmacies), [('Reachable', 80)]
        )

    def test_pharmacy_at_the_source_node_is_zero_metres_away(self):
        self.assertEqual(locator.nearest_pharmacies(self.network, 4, [('Here', 4)]), [('Here', 0)])

    def test_result_is_limited_to_the_closest_few(self):
        pharmacies = [('C', 3), ('A', 4), ('B', 2), ('Start', 1)]

        self.assertEqual(
            locator.nearest_pharmacies(self.network, 1, pharmacies, limit=2),
            [('Start', 0), ('A', 50)],
        )

    def test_equal_distances_keep_their_input_order(self):
        pharmacies = [('Second listed', 3), ('First listed', 4), ('Same node', 3)]

        self.assertEqual(
            locator.nearest_pharmacies(self.network, 1, pharmacies),
            [('First listed', 50), ('Second listed', 80), ('Same node', 80)],
        )

    def test_no_pharmacies(self):
        self.assertEqual(locator.nearest_pharmacies(self.network, 1, []), [])
        self.assertEqual(locator.nearest_pharmacies(self.network, 6, [('Far', 3)]), [])


class SnappingTests(SimpleTestCase):
    def setUp(self):
        self.network = locator.RoadNetwork(build_graph())

    def test_bounds_are_west_south_east_north(self):
        west, south, east, north = self.network.bounds

        self.assertAlmostEqual(west, 77.000)
        self.assertAlmostEqual(south, 13.000)
        self.assertAlmostEqual(east, 77.050)
        self.assertAlmostEqual(north, 13.050)

    def test_point_snaps_to_the_closest_node(self):
        node, metres = self.network.nearest_node(13.009, 77.011)
        self.assertEqual(node, 4)

        node, metres = self.network.nearest_node(13.000, 77.000)
        self.assertEqual(node, 1)
        self.assertAlmostEqual(metres, 0)

    def test_snap_distance_is_in_metres(self):
        # 0.001 degrees of latitude is about 111.2 m anywhere on Earth.
        node, metres = self.network.nearest_node(13.001, 77.000)

        self.assertEqual(node, 1)
        self.assertAlmostEqual(metres, 111.2, delta=0.5)

    def test_many_points_are_snapped_in_batches(self):
        count = 150  # more than one internal batch
        snapped = self.network.nearest_nodes([13.0] * count, [77.021] * count)

        self.assertEqual([node for node, _ in snapped], [3] * count)

    def test_empty_graph_is_rejected(self):
        with self.assertRaises(ValueError):
            locator.RoadNetwork(nx.MultiDiGraph())


class FindNearestPharmaciesTests(SimpleTestCase):
    def setUp(self):
        network = locator.RoadNetwork(build_graph())
        pharmacies = [('Far', 3), ('Near', 4), ('Island', 6)]
        patcher = mock.patch.multiple(locator, _NETWORK=network, _PHARMACIES=pharmacies)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_search_from_a_location_near_node_1(self):
        self.assertEqual(
            locator.find_nearest_pharmacies(13.0001, 77.0001),
            [('Near', 50), ('Far', 80)],
        )

    def test_location_far_from_every_road_is_rejected(self):
        with self.assertRaises(locator.OutsideServiceArea):
            locator.find_nearest_pharmacies(28.6139, 77.2090)  # New Delhi


class FakeOsmnx:
    """Stands in for the osmnx module so that no request leaves the machine."""

    def __init__(self, features=None, error=None):
        self.features = features
        self.error = error
        self.calls = []

    def features_from_bbox(self, bbox, tags):
        self.calls.append((bbox, tags))
        if self.error is not None:
            raise self.error
        return self.features


@unittest.skipUnless(importlib.util.find_spec('geopandas'), 'geopandas is not installed')
class FetchPharmaciesTests(SimpleTestCase):
    def setUp(self):
        self.network = locator.RoadNetwork(build_graph())

    def make_features(self):
        import geopandas as gpd
        from shapely.geometry import Point, Polygon

        return gpd.GeoDataFrame(
            {
                'name': ['Apollo', float('nan'), 'A building'],
                'geometry': [
                    Point(77.0101, 13.0099),  # next to node 4
                    Point(77.0199, 13.0001),  # next to node 3, no name
                    Polygon([(77.0, 13.0), (77.001, 13.0), (77.001, 13.001)]),
                ],
            },
            crs='EPSG:4326',
        )

    def test_query_box_is_west_south_east_north(self):
        # The original code passed (north, south, east, west), which OSMnx 2
        # reads as (left, bottom, right, top): a box nowhere near the city.
        ox = FakeOsmnx(self.make_features())

        locator.fetch_pharmacies(self.network, ox)

        (bbox, tags), = ox.calls
        west, south, east, north = bbox
        self.assertAlmostEqual(west, 77.000)
        self.assertAlmostEqual(south, 13.000)
        self.assertAlmostEqual(east, 77.050)
        self.assertAlmostEqual(north, 13.050)
        self.assertEqual(tags, {'amenity': 'pharmacy'})

    def test_points_are_named_and_snapped_and_other_shapes_dropped(self):
        ox = FakeOsmnx(self.make_features())

        self.assertEqual(
            locator.fetch_pharmacies(self.network, ox),
            [('Apollo', 4), ('Unnamed Pharmacy', 3)],
        )

    def test_no_matching_features_gives_an_empty_list(self):
        class InsufficientResponseError(ValueError):
            pass

        ox = FakeOsmnx(error=InsufficientResponseError('No matching features'))

        self.assertEqual(locator.fetch_pharmacies(self.network, ox), [])

    def test_other_errors_are_not_swallowed(self):
        ox = FakeOsmnx(error=ValueError('something else'))

        with self.assertRaises(ValueError):
            locator.fetch_pharmacies(self.network, ox)
