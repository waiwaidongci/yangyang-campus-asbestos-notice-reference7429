"""Verify once-per-question usage accounting and month-end retention decisions."""
from concurrent.futures import ThreadPoolExecutor
import time

from tests.test_cycle import EvidenceCase


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * (len(ordered) - 1)))]


class UsageLedgerTests(EvidenceCase):
    def search(self, **changes):
        return self.find(**changes)

    def record(self, answer, actor=None, channel=None):
        request = self.sample["request"]
        return self.call("record-notice-usage", {
            "shelf": request["shelf"],
            "actor": actor or request["actor"],
            "channel": channel or request["channel"],
            "query": answer["query"],
            "proof": answer["proof"],
        })

    def test_retry_of_same_question_counts_once(self):
        self.seed()
        answer = self.search()
        first = self.record(answer)
        self.assertEqual(first["status"], "counted")
        self.assertEqual([item["document"] for item in first["counted"]], ["bulletin-1"])
        again = self.record(answer)
        self.assertEqual(again["status"], "already_counted")
        self.assertEqual(again["counted"], [])
        self.assertEqual([item["document"] for item in again["duplicates"]], ["bulletin-1"])
        with self.app.storage.connection() as db:
            rows = db.execute("SELECT count(*) FROM notice_usage").fetchone()[0]
        self.assertEqual(rows, 1)

    def test_rejected_proof_and_revoked_reader_do_not_count(self):
        self.seed()
        answer = self.search()
        self.expect_error("record-notice-usage", {
            "shelf": self.sample["request"]["shelf"],
            "actor": self.sample["request"]["actor"],
            "channel": self.sample["request"]["channel"],
            "query": answer["query"],
            "proof": "0" * 64,
        }, 409, "proof_stale")
        self.call("revoke-audience", {"shelf": self.sample["request"]["shelf"],
                                      "actor": self.sample["request"]["actor"],
                                      "expected_epoch": 1})
        self.expect_error("record-notice-usage", {
            "shelf": self.sample["request"]["shelf"],
            "actor": self.sample["request"]["actor"],
            "channel": self.sample["request"]["channel"],
            "query": answer["query"],
            "proof": answer["proof"],
        }, 403, "profile_unavailable")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM notice_usage").fetchone()[0], 0)

    def test_non_issuable_answer_records_nothing(self):
        self.seed()
        answer = self.search(zone_hint="连廊 208")
        self.assertFalse(answer["decision"]["issuable"])
        result = self.record(answer)
        self.assertEqual(result["status"], "not_issuable")
        self.assertEqual(result["counted"], [])
        self.assertEqual(self.call("inspect-notice-usage", {"shelf": self.sample["request"]["shelf"]})["questions"], [])

    def test_correction_keeps_old_usage_and_new_verification_lands_on_new_revision(self):
        self.seed()
        old = self.search()
        self.record(old)
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        fresh = self.search()
        latest = self.record(fresh)
        self.assertEqual(latest["status"], "counted")
        self.assertEqual([item["document"] for item in latest["counted"]], ["correction-slip"])
        inspected = self.call("inspect-notice-usage", {"shelf": self.sample["request"]["shelf"]})
        self.assertEqual(len(inspected["questions"]), 1)
        notices = [item["notice"] for item in inspected["questions"][0]["notices"]]
        self.assertEqual(notices, [28, 31])

    def test_each_cited_document_gets_one_use(self):
        self.seed()
        twin = self.sample["initial"]["rows"][0]
        self.patch("mirror-copy", [twin | {"document": "mirror-copy"}])
        answer = self.search()
        self.assertTrue(answer["decision"]["issuable"])
        self.assertEqual({item["document"] for item in answer["citations"]},
                         {"bulletin-1", "mirror-copy"})
        result = self.record(answer)
        self.assertEqual(result["status"], "counted")
        self.assertEqual({item["document"] for item in result["counted"]},
                         {"bulletin-1", "mirror-copy"})
        self.assertEqual(result["policy"]["citations"], "each_cited_document_once")

    def test_new_epoch_reread_is_still_the_same_question(self):
        self.seed()
        answer = self.search()
        self.record(answer)
        self.call("register-audience", self.sample["grant"] | {"expected_epoch": 1,
                                                               "expires": 70})
        fresh = self.search()
        self.assertNotEqual(fresh["proof"], answer["proof"])
        again = self.record(fresh)
        self.assertEqual(again["status"], "already_counted")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM notice_usage").fetchone()[0], 1)

    def test_stale_old_proof_cannot_recount_old_notice(self):
        self.seed()
        old = self.search()
        self.record(old)
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        self.expect_error("record-notice-usage", {
            "shelf": self.sample["request"]["shelf"],
            "actor": self.sample["request"]["actor"],
            "channel": self.sample["request"]["channel"],
            "query": old["query"],
            "proof": old["proof"],
        }, 409, "proof_stale")


class RetentionTests(EvidenceCase):
    def search(self, **changes):
        return self.find(**changes)

    def publish_notices(self, count, usage_counts):
        """Upsert ``count`` notices in one edition and count each once per *usage_counts*."""
        for index in range(count):
            self.patch(f"batch-{index+1}", [{
                "document": f"batch-{index+1}",
                "operation": "upsert",
                "scope": "published",
                "starts": 10,
                "until": 100,
                "record": {
                    "heading": f"北园连廊第 {index+40} 号公开告示",
                    "quotation": f"松岚北园 {index+101} 连廊公众停用。",
                    "campus": "songlan",
                    "building": "north-learning",
                    "aliases": ["北园 学习楼"],
                    "zone_id": f"north-hall-{index+101}",
                    "zones": [f"连廊 {index+101}"],
                    "window": [650, 702],
                    "kind": "announcement",
                    "notice_number": index + 40,
                },
            }])
            answer = self.search(zone_hint=f"连廊 {index+101}")
            self.assertEqual(answer["decision"]["state"], "closure_notice_found", answer)
            for _ in range(usage_counts):
                self.record(answer)

    def record(self, answer):
        request = self.sample["request"]
        return self.call("record-notice-usage", {
            "shelf": request["shelf"], "actor": request["actor"],
            "channel": request["channel"], "query": answer["query"], "proof": answer["proof"],
        })

    def settle(self):
        return self.call("settle-notice-retention", {"shelf": self.sample["request"]["shelf"]})

    def test_month_end_keeps_top_twelve_by_verified_usage(self):
        self.seed()
        self.publish_notices(3, 1)          # three notices with one verified use each
        result = self.settle()
        self.assertEqual([row["document"] for row in result["retained"]],
                         ["batch-3", "batch-2", "batch-1", "bulletin-2", "bulletin-1"])
        self.assertEqual(result["withdrawn"], [])
        self.assertEqual(self.search(zone_hint="连廊 101")["citations"][0]["document"], "batch-1")

    def test_retry_of_hot_question_does_not_outrank_diverse_questions(self):
        self.seed()
        hot = self.search()
        for _ in range(20):                 # twenty rereads of one question
            self.record(hot)
        self.publish_notices(2, 1)
        self.settle()
        shelf = self.sample["request"]["shelf"]

        def usage_of(document):
            with self.app.storage.connection() as db:
                row = db.execute("SELECT usage FROM notice_retention WHERE shelf=? AND document=?",
                                 (shelf, document)).fetchone()
            return row[0] if row else 0

        self.assertEqual(usage_of("bulletin-1"), 1)   # not 20
        self.assertEqual(usage_of("batch-1"), 1)
        self.assertEqual(usage_of("batch-2"), 1)

    def test_more_than_twelve_withdraws_the_unused_ones_and_hides_them(self):
        self.seed()
        self.publish_notices(13, 0)          # no verified usage for the fresh batch
        result = self.settle()
        retained = [row["document"] for row in result["retained"]]
        withdrawn = [row["document"] for row in result["withdrawn"]]
        self.assertEqual(len(retained), 12)
        self.assertEqual(withdrawn, ["batch-1", "bulletin-2", "bulletin-1"])
        self.assertEqual(self.search(zone_hint="连廊 101")["citations"], [])
        self.assertEqual(self.search(zone_hint="连廊 102")["citations"][0]["document"], "batch-2")
        second = self.settle()
        self.assertEqual([row["document"] for row in second["withdrawn"]], withdrawn)

    def test_retention_is_keyed_to_the_editorial_revision(self):
        self.seed()
        self.settle()
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        shelf = self.sample["request"]["shelf"]
        with self.app.storage.connection() as db:
            old = db.execute("SELECT status FROM notice_retention WHERE document='bulletin-1'").fetchall()
            correction = db.execute("SELECT 1 FROM notice_retention WHERE document='correction-slip'").fetchone()
        self.assertTrue(old)
        self.assertIsNone(correction)
        self.assertEqual(self.search()["citations"][0]["document"], "correction-slip")

    def test_settlement_window_only_counts_new_usage(self):
        self.seed()
        answer = self.search()
        self.record(answer)
        first = self.settle()
        self.assertEqual(first["since"], -1)
        self.call("advance-evidence-clock", {"shelf": self.sample["request"]["shelf"],
                                             "expected": 10, "clock": 11})
        again = self.settle()
        self.assertEqual(again["since"], 10)
        self.assertEqual(again["retained"][0]["usage"], 0)
        self.assertEqual(again["retained"][0]["document"], "bulletin-2")
        # Repeating the settlement at the same clock reports the same decision.
        self.assertTrue(self.settle()["replayed"])

    def test_concurrent_retries_register_each_question_once(self):
        self.seed()
        request = self.sample["request"]
        answers = [self.search(words=f"北园 连廊 公告 {index}") for index in range(24)]
        bodies = [{"shelf": request["shelf"], "actor": request["actor"],
                   "channel": request["channel"], "query": answer["query"],
                   "proof": answer["proof"]} for answer in answers] * 3

        def send(body):
            started = time.perf_counter()
            result = self.call("record-notice-usage", body)
            return result, (time.perf_counter() - started) * 1000

        started = time.perf_counter()
        with ThreadPoolExecutor(32) as pool:
            results = list(pool.map(send, bodies))
        elapsed = (time.perf_counter() - started) * 1000
        latencies = [latency for _, latency in results]
        self.assertLess(percentile(latencies, 0.95), 1450,
                        "P95 for 32-way concurrent verification must stay under 1450 ms")
        self.assertLess(elapsed, 32 * 1450, "300 generic verifications must complete promptly")
        self.assertEqual({result["status"] for result, _ in results},
                         {"counted", "already_counted"})
        with self.app.storage.connection() as db:
            questions = db.execute("SELECT count(*) FROM usage_questions").fetchone()[0]
            rows = db.execute("SELECT count(*) FROM notice_usage").fetchone()[0]
        self.assertEqual(questions, 24)
        self.assertEqual(rows, 24)
