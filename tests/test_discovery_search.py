"""FIND must not let crowded kinds hide the kinds searched after them."""

import sys
import types
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cis_discovery


def crowded_app():
    """A synthetic corpus far more crowded than production, all 'modem'."""
    app = types.SimpleNamespace()
    app.forum_threads = {
        "hamnet": [
            {"id": n, "author": "SIM", "subject": f"modem thread {n}", "body": "modem"}
            for n in range(120)
        ]
    }
    app.library_files = {
        "hamnet": [
            {"number": n, "name": f"MODEM{n}.ARC", "description": "modem utility"}
            for n in range(60)
        ]
    }
    app.service_data = {"reference": [
        {"term": f"MODEM{n}", "text": "modem reference"} for n in range(40)
    ]}
    app.cis_dynamic = types.SimpleNamespace(
        load_state=lambda _app: {"classifieds": [
            {"status": "ACTIVE", "text": f"modem for sale {n}"} for n in range(40)
        ]},
        simulation_day=lambda: date(1988, 12, 22),
    )
    return app


class FindCrowdedCorpusTests(unittest.TestCase):
    def search_modem(self):
        with patch.object(cis_discovery.cis_reference, "DATABASES", {}), \
                patch.object(cis_discovery.cis_store, "search", return_value=[
                    {"sku": n, "name": f"Modem {n}", "price": 99.0} for n in range(40)
                ]), \
                patch.object(cis_discovery.cis_business, "directory", return_value=[]), \
                patch.object(cis_discovery.cis_timeline, "search", return_value=[
                    {"id": "T1", "date": "1988-01-01", "title": "Modem history"}
                ]), \
                patch.object(cis_discovery.cis_magazine, "search", return_value=[
                    ({"id": "I1"}, {"id": "A1", "title": "Modems reviewed"})
                ]):
            return cis_discovery.search(crowded_app(), "modem")

    def test_every_kind_survives_a_common_word(self):
        results = self.search_modem()
        kinds = {result.split(" ", 1)[0] for result in results}
        self.assertTrue(
            {"FORUM", "LIB", "CLASSIFIED", "REFERENCE", "STORE",
             "TIMELINE", "FEATURE", "MAGAZINE"} <= kinds,
            kinds,
        )
        # The production casualty, by name: a feature behind 260 earlier hits.
        self.assertTrue(any("F004" in result for result in results), results[-10:])

    def test_caps_are_per_kind_and_order_is_kept(self):
        results = self.search_modem()
        for kind in ("FORUM", "LIB", "CLASSIFIED", "REFERENCE", "STORE"):
            self.assertEqual(
                sum(result.startswith(kind + " ") for result in results),
                cis_discovery.SEARCH_RESULTS_PER_KIND,
                kind,
            )
        self.assertTrue(results[0].startswith("FORUM "))
        self.assertGreater(len(results), 50)

    def test_no_matches_still_says_so(self):
        with patch.object(cis_discovery.cis_reference, "DATABASES", {}), \
                patch.object(cis_discovery.cis_store, "search", return_value=[]), \
                patch.object(cis_discovery.cis_business, "directory", return_value=[]), \
                patch.object(cis_discovery.cis_timeline, "search", return_value=[]), \
                patch.object(cis_discovery.cis_magazine, "search", return_value=[]):
            self.assertEqual(
                cis_discovery.search(crowded_app(), "zzqqxxyy"),
                ["No matching service records found."],
            )


if __name__ == "__main__":
    unittest.main()
