"""Test scripts/intrusion_watch/campaigns.py: the scanners remembered between runs."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from intrusion_watch.campaigns import (
    State,
    due_for_review,
    load_state,
    mark_reviewed,
    record,
    save_state,
    similarity,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
LONG_LIST = [f"/.env.{number}" for number in range(40)]


class SimilarityTest(unittest.TestCase):
    """Long lists compare by the shorter one; short lists by all their paths."""

    def test_part_of_a_long_list_is_alike(self):
        self.assertEqual(similarity(LONG_LIST[:10], LONG_LIST), 1.0)

    def test_short_lists(self):
        self.assertEqual(similarity(["/.env"], ["/.env", "/.git/head"]), 0.5)
        self.assertEqual(similarity([], []), 0.0)


class RecordTest(unittest.TestCase):
    """A burst joins its campaign, or starts one."""

    def test_new_then_returning(self):
        state = State()
        first = record(state, "2026-12-08T10:00:00+00:00", LONG_LIST, [], [], ["secrets"], 40)
        self.assertTrue(first.is_new)
        second = record(state, "2026-12-10T07:00:00+00:00", LONG_LIST[:20], ["203.0.0.0/16"], [], ["secrets"], 20)
        self.assertFalse(second.is_new)
        self.assertEqual(second.previous_sightings, 1)
        self.assertEqual(second.previous_last_seen, "2026-12-08T10:00:00+00:00")
        self.assertEqual(len(state.campaigns), 1)
        campaign = state.campaigns[0]
        self.assertEqual(campaign.sightings, 2)
        self.assertEqual(campaign.requests, 60)
        self.assertEqual(campaign.networks, ["203.0.0.0/16"])

    def test_a_different_list_is_a_new_campaign(self):
        state = State()
        record(state, "2026-12-08T10:00:00+00:00", LONG_LIST, [], [], ["secrets"], 40)
        other = [f"/wp-{number}.php" for number in range(10)]
        sighting = record(state, "2026-12-10T07:00:00+00:00", other, [], [], ["php"], 10)
        self.assertTrue(sighting.is_new)
        self.assertEqual(len(state.campaigns), 2)

    def test_a_short_list_matches_only_by_network(self):
        state = State()
        record(state, "2026-12-08T10:00:00+00:00", ["/.env", "/.git/head"], ["203.0.0.0/16"], [], ["secrets"], 2)
        unknown = record(state, "2026-12-10T07:00:00+00:00", ["/.env"], [], [], ["secrets"], 1)
        self.assertTrue(unknown.is_new)
        same_network = record(state, "2026-12-10T08:00:00+00:00", ["/.env"], ["203.0.0.0/16"], [], ["secrets"], 1)
        self.assertFalse(same_network.is_new)


class StateTest(unittest.TestCase):
    """The state is saved and read back; a broken file starts afresh."""

    def test_round_trip_and_reviews(self):
        state = State()
        record(state, "2026-12-08T10:00:00+00:00", LONG_LIST, [], [], ["secrets"], 40)
        mark_reviewed(state, ["unrecognized:php"], NOW - timedelta(days=2))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state" / "state.json"
            save_state(state, path)
            loaded = load_state(path)
        self.assertEqual(len(loaded.campaigns), 1)
        due = due_for_review(loaded, ["unrecognized:php", "served:secrets"], NOW)
        self.assertEqual(due, ["served:secrets"])
        later = due_for_review(loaded, ["unrecognized:php"], NOW + timedelta(days=6))
        self.assertEqual(later, ["unrecognized:php"])

    def test_a_broken_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_state(path).campaigns, [])

    def test_no_file(self):
        self.assertEqual(load_state(Path("/nonexistent/state.json")).reviewed, {})


if __name__ == "__main__":
    unittest.main()
