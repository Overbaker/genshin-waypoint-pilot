import unittest

try:
    from tests._fixtures import TempDirMixin, wp, write_tp
except ImportError:  # discovered with -s tests (tests dir is top level)
    from _fixtures import TempDirMixin, wp, write_tp

from waypoint_pilot.models import PilotState
from waypoint_pilot.planner import (
    compute_hop_cost,
    generate_plan,
    load_waypoints,
    rank_candidate_starts,
    select_next_target,
)


class LoadWaypointsTest(TempDirMixin, unittest.TestCase):
    def test_coordinate_transpose_and_filters(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        self.assertEqual(sorted(wps), [1, 2, 10, 11, 12, 13])  # no Domain, no 蒙德, no Enkanomiya
        w = wps[11]  # position [y=100, h=120, x=100]
        self.assertEqual((w.x, w.y, w.h), (100.0, 100.0, 120.0))
        w10 = wps[10]  # position [0, 100, 100], tranPosition [5, 101, 98]
        self.assertEqual((w10.x, w10.y, w10.h), (100.0, 0.0, 100.0))
        self.assertEqual((w10.tp_x, w10.tp_y, w10.tp_h), (98.0, 5.0, 101.0))
        self.assertEqual((w.tp_x, w.tp_y, w.tp_h), (w.x, w.y, w.h))  # falls back to position
        self.assertEqual(wps[1].type, "Goddess")

    def test_no_country_filter_and_map_name(self):
        path = write_tp(self.tmp)
        self.assertIn(99, load_waypoints(path, country=None))
        self.assertEqual(sorted(load_waypoints(path, map_name="Enkanomiya")), [500])


class CostAndRankingTest(unittest.TestCase):
    def test_cost_formula(self):
        a, b = wp(1, 0, 0, 0), wp(2, 30, 40, 10)
        hop = compute_hop_cost(a, b)
        self.assertAlmostEqual(hop.dist_2d, 50.0)
        self.assertAlmostEqual(hop.dh, 10.0)
        self.assertAlmostEqual(hop.cost, 50.0 + 8.0 * 10)
        down = compute_hop_cost(b, wp(3, 30, 40, -90))  # dH = -100 -> 50 m over drop allowance
        self.assertAlmostEqual(down.cost, 0.0 + 1.5 * 50)

    def test_elevation_penalty_prefers_farther_flat_start_over_cliff_bottom(self):
        target = wp(100, 0, 0, 100)
        cliff_bottom = wp(1, 50, 0, 20)  # 50 m away, dH = +80 m -> cost 690
        flat_far = wp(2, 120, 0, 100)  # 120 m away, dH = 0 -> cost 120
        ranked = rank_candidate_starts(target, [cliff_bottom, flat_far], top_k=3)
        self.assertEqual([c.start.id for c in ranked], [2, 1])
        self.assertAlmostEqual(ranked[1].dh, 80.0)
        # Without the uphill penalty the closer cliff-bottom start would win.
        flat = rank_candidate_starts(target, [cliff_bottom, flat_far], uphill_penalty=0.0)
        self.assertEqual(flat[0].start.id, 1)

    def test_top_k_and_failed_starts_excluded(self):
        target = wp(100, 0, 0, 0)
        starts = [wp(i, i * 10, 0, 0) for i in range(1, 6)]
        self.assertEqual([c.start.id for c in rank_candidate_starts(target, starts, top_k=3)], [1, 2, 3])
        self.assertEqual(
            [c.start.id for c in rank_candidate_starts(target, starts, failed_start_ids={1, 3}, top_k=3)], [2, 4, 5]
        )

    def test_failed_hops_in_state_excluded_by_select(self):
        wps = {w.id: w for w in [wp(1, 0, 0, 0), wp(2, 500, 0, 0), wp(10, 10, 0, 0)]}
        state = PilotState(unlocked_ids=[1, 2])
        _, cands = select_next_target(wps, state)
        self.assertEqual(cands[0].start.id, 1)
        state.record_failed_hop(10, 1)
        _, cands = select_next_target(wps, state)
        self.assertEqual([c.start.id for c in cands], [2])
        state.record_failed_hop(10, 2)
        self.assertIsNone(select_next_target(wps, state))  # no non-failed start -> unroutable


class SelectionTest(TempDirMixin, unittest.TestCase):
    def test_statues_ranked_before_teleport_waypoints(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        state = PilotState(unlocked_ids=[10])  # statue 1 is 100 m away, waypoint 11/12 are cheaper or similar
        target, cands = select_next_target(wps, state)
        self.assertEqual(target.type, "Goddess")
        self.assertEqual(target.id, 1)
        state.mark_unlocked(1)
        target, _ = select_next_target(wps, state)
        self.assertEqual(target.id, 2)  # remaining statue first even though it is ~2.8 km away

    def test_empty_state_uses_statues_as_roots(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        target, cands = select_next_target(wps, PilotState())
        self.assertEqual(target.type, "TeleportWaypoint")
        self.assertIn(cands[0].start.id, {1, 2})

    def test_explicit_initial_unlocked_ids(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        target, cands = select_next_target(wps, PilotState(), initial_unlocked_ids=[13])
        self.assertEqual(target.id, 2)  # statue 2 is next to the seed
        self.assertEqual(cands[0].start.id, 13)

    def test_quest_locked_and_unlocked_skipped(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        state = PilotState(unlocked_ids=[1, 2], quest_locked_ids=[10, 13])
        plan = generate_plan(wps, state)
        self.assertEqual(sorted(t.id for t, _ in plan), [11, 12])

    def test_generate_plan_is_greedy_and_does_not_mutate_state(self):
        wps = load_waypoints(write_tp(self.tmp), country="纳塔")
        state = PilotState()
        plan = generate_plan(wps, state, top_k=2)
        self.assertEqual(sorted(t.id for t, _ in plan), [10, 11, 12, 13])
        self.assertTrue(all(1 <= len(c) <= 2 for _, c in plan))
        self.assertEqual(state.unlocked_ids, [])
        # Later hops can start from waypoints unlocked earlier in the itinerary.
        starts = {c.start.id for _, cs in plan for c in cs}
        self.assertTrue(starts & {10, 11, 12, 13})
        self.assertEqual(len(generate_plan(wps, state, limit=2)), 2)


if __name__ == "__main__":
    unittest.main()
