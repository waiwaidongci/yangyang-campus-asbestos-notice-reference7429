"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class PublicNoticeTests(EvidenceCase):
    def test_known_room_number_is_required_to_survive_alias_overlap(self):
        self.seed()
        self.assertEqual(self.find(zone_hint="连廊 208")["decision"]["state"], "evidence_unavailable")
        self.assertEqual(self.find(zone_hint="连廊 203")["decision"]["zone"], "north-hall-203")

    def test_roman_and_wide_digits_enter_same_room_lineage(self):
        self.seed()
        current = self.find(zone_hint="２０６ ＣＯＲＲＩＤＯＲ")
        self.assertEqual(current["decision"]["confidence"], 100)
        self.assertEqual(current["decision"]["zone"], "north-hall-206")

    def test_same_building_and_alias_can_still_hide_an_ambiguous_zone(self):
        self.seed()
        self.amend("ambiguous-wing", {"zone_id": "south-bridge-206", "building": "south-learning"})
        current = self.find()
        self.assertEqual(current["decision"]["state"], "site_alias_ambiguous")
        self.assertEqual(current["citations"], [])

    def test_equal_notice_number_different_window_must_be_reviewed(self):
        self.seed()
        self.amend("other-copy", {"window": [635, 685]})
        result = self.find()
        self.assertEqual(result["decision"]["state"], "notice_lineage_conflict")
        self.assertEqual({row["document"] for row in result["citations"]}, {"bulletin-1", "other-copy"})
