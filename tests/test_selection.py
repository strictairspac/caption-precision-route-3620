import time
import unittest

from app.domain.contracts import POLICY, RECORDS
from app.domain.selection import readback_score, select
from app.errors import BusinessError, Conflict


LESSONS = {
    "CP-SPOT-1": (3, "语速片·河岸", "speaker"),
    "CP-SPOT-2": (1, "语速片·菜市", "speaker"),
    "CP-SOUND-1": (1, "背景片·校园", "sound"),
    "CP-PACE-1": (2, "短访谈·午场", "pacing"),
    "CP-DENSE-1": (1, "对话片·发车", "density"),
}


def ticket(
    key,
    learner,
    checks,
    errors,
    *,
    lesson="CP-SPOT-2",
    day=50,
    status="approved",
    rubric="QC-2",
):
    revision, asset, skill = LESSONS[lesson]
    return {
        "id": key,
        "kind": "evidence",
        "learner": learner,
        "lesson": lesson,
        "asset": asset,
        "lesson_revision": revision,
        "skill": skill,
        "day": day,
        "rubric_revision": rubric,
        "score": 100,
        "source": f"SRC-{key}",
        "assessor": "coach",
        "status": status,
        "checks": checks,
        "errors": errors,
    }


class SelectionTests(unittest.TestCase):
    def report(self, rows, **kwargs):
        return select([dict(row) for row in RECORDS] + rows, POLICY, **kwargs)

    def candidate(self, report, learner):
        return next(item for item in report["candidates"] if item["learner"] == learner)

    def test_two_hundred_items_one_error_reads_back_full(self):
        self.assertEqual(readback_score(200, 1), 100)
        self.assertEqual(readback_score(6, 1), 83)

    def test_full_readback_is_admitted_and_visible_error_is_not(self):
        report = self.report([ticket("E-201", "learner-full", 200, 1),
                              ticket("E-202", "learner-error", 6, 1, lesson="CP-SPOT-1")])
        admitted = {item["learner"] for item in report["candidates"] if item["admitted"]}
        self.assertEqual(admitted, {"learner-full"})
        error = self.candidate(report, "learner-error")
        self.assertEqual((error["score"], error["loss_per_mille"]), (83, 170))
        self.assertEqual(error["supplementary"], "rate_above_limit")
        self.assertEqual(error["tickets"], ["E-202"])

    def test_quota_keeps_two_and_others_wait_for_a_separate_appointment(self):
        rows = [ticket("E-301", "a", 200, 0, lesson="CP-SPOT-1"),
                ticket("E-302", "b", 200, 1, lesson="CP-SPOT-2"),
                ticket("E-303", "c", 200, 1, lesson="CP-SOUND-1"),
                ticket("E-304", "d", 6, 1, lesson="CP-PACE-1")]
        report = self.report(rows)
        admitted = [entry["learner"] for entry in report["candidates"] if entry["admitted"]]
        self.assertEqual(len(admitted), 2)
        waiting = [entry for entry in report["supplementary"] if entry["reason"] == "quota_full"]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["recheck"], "separate_appointment")

    def test_one_bad_ticket_disqualifies_a_candidate(self):
        rows = [ticket("E-401", "steady", 200, 0, lesson="CP-SPOT-1"),
                ticket("E-402", "steady", 6, 1, lesson="CP-SPOT-2")]
        report = self.report(rows)
        candidate = self.candidate(report, "steady")
        self.assertFalse(candidate["eligible"])
        self.assertEqual(candidate["supplementary"], "rate_above_limit")

    def test_repeated_ticket_is_counted_once(self):
        rows = [ticket("E-501", "a", 200, 1, lesson="CP-SPOT-1"),
                ticket("E-502", "a", 200, 1, lesson="CP-SPOT-1")]
        report = self.report(rows)
        candidate = self.candidate(report, "a")
        self.assertEqual(candidate["assets"], 1)
        self.assertEqual(candidate["tickets"], ["E-502"])

    def test_rejected_or_old_rubric_tickets_are_ignored(self):
        rows = [ticket("E-601", "a", 200, 1, status="voided"),
                ticket("E-602", "b", 200, 1, rubric="QC-3"),
                ticket("E-603", "c", 200, 1, day=10)]
        report = select(rows, POLICY, day=50)
        self.assertFalse(report["candidates"])


class EliteServiceTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from app.service import CatalogService

        temporary = tempfile.TemporaryDirectory(prefix="elite-tests-")
        self.addCleanup(temporary.cleanup)
        self.service = CatalogService(Path(temporary.name) / "catalog.sqlite3")
        self.service.seed()
        self.publisher = __import__("tests.support", fromlist=["PUBLISHER"]).PUBLISHER
        self.viewer = __import__("tests.support", fromlist=["VIEWER"]).VIEWER

    def assess(self, key, learner, checks, errors, key_name, lesson="CP-SPOT-1", revision=3, asset="语速片·河岸"):
        payload = {
            "command": "assess_clip",
            "expected_generation": self.service.status()["generation"],
            "payload": {"evidence": key, "source": f"SRC-{key}", "learner": learner,
                        "lesson": lesson, "lesson_revision": revision, "asset": asset,
                        "rubric_revision": "QC-2", "day": 50, "checks": checks, "errors": errors},
        }
        return self.service.edit(self.publisher, "operate", payload, key_name)

    def test_shortlist_reflects_live_published_tickets(self):
        self.assess("E-701", "learner-full", 200, 1, "assess-full")
        report = self.service.elite(self.viewer)
        candidate = next(item for item in report["candidates"] if item["learner"] == "learner-full")
        self.assertTrue(candidate["admitted"])

    def test_withdrawn_ticket_revokes_qualification_immediately(self):
        issued = self.assess("E-702", "learner-full", 200, 1, "assess-full")
        self.assertIn("learner-full", self.service.elite(self.viewer)["admitted"])
        withdraw = {
            "command": "void_evidence",
            "expected_generation": issued["generation"],
            "payload": {"evidence": "E-702", "source": "SRC-E-702", "reason": "错绑切片已复核"},
        }
        self.service.edit(self.publisher, "operate", withdraw, "withdraw-full")
        report = self.service.elite(self.viewer)
        self.assertNotIn("learner-full", report["admitted"])
        self.assertFalse(any(item["eligible"] for item in report["candidates"]))

    def test_failed_publication_switch_keeps_previous_complete_tickets(self):
        issued = self.assess("E-703", "learner-full", 200, 1, "assess-full")
        stale = {"command": "void_evidence", "expected_generation": issued["generation"] - 1,
                 "payload": {"evidence": "E-703", "source": "SRC-E-703", "reason": "旧版本切换"}}
        with self.assertRaises(Conflict):
            self.service.edit(self.publisher, "operate", stale, "stale-switch")
        report = self.service.elite(self.viewer)
        self.assertEqual(report["generation"], issued["generation"])
        self.assertIn("learner-full", report["admitted"])
        self.assertIn("E-703", {ticket for item in report["candidates"] for ticket in item["tickets"]})

    def test_replaying_the_same_batch_does_not_score_twice(self):
        issued = self.assess("E-704", "learner-full", 200, 1, "assess-full")
        replay = {"command": "assess_clip", "expected_generation": issued["generation"],
                  "payload": {"evidence": "E-704", "source": "SRC-E-704", "learner": "learner-full",
                              "lesson": "CP-SPOT-1", "lesson_revision": 3, "asset": "语速片·河岸",
                              "rubric_revision": "QC-2", "day": 50, "checks": 200, "errors": 1}}
        with self.assertRaises(BusinessError):
            self.service.edit(self.publisher, "operate", replay, "replay-batch")
        with self.assertRaises(Conflict):
            self.service.edit(self.publisher, "operate",
                              {**replay, "payload": {**replay["payload"], "checks": 6, "errors": 1}},
                              "assess-full")
        report = self.service.elite(self.viewer)
        candidate = next(item for item in report["candidates"] if item["learner"] == "learner-full")
        self.assertEqual(candidate["tickets"], ["E-704"])
        self.assertEqual(candidate["checks"], 200)

    def test_twelve_concurrent_readbacks_stay_within_budget(self):
        import threading
        rows = []
        for index in range(1200):
            rows.append({"id": f"PERF-{index:04d}", "sequence": 1, "record": {
                "id": f"PERF-{index:04d}", "kind": "evidence", "learner": f"P-{index % 60:03d}",
                "lesson": "CP-SPOT-2", "asset": "语速片·菜市", "lesson_revision": 1,
                "skill": "speaker", "day": 50, "rubric_revision": "QC-2", "score": 100,
                "source": f"PERF-SRC-{index:04d}", "assessor": "coach", "status": "approved",
                "checks": 200 if index % 3 else 6, "errors": 0 if index % 2 else 1}})
        from app import inventory, releases
        with self.service.store.transaction(write=True) as db:
            inventory.ingest(db, rows)
            current = releases.active(db)
            releases.publish(db, current["revision"], current["generation"], "perf")
        latencies = []
        guard = threading.Lock()

        def read():
            start = time.perf_counter()
            self.service.elite(self.viewer)
            with guard:
                latencies.append((time.perf_counter() - start) * 1000)

        for _ in range(12):
            workers = [threading.Thread(target=read) for _ in range(12)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        latencies.sort()
        p95 = latencies[int(len(latencies) * 0.95)]
        self.assertLessEqual(p95, 650)
        self.assertLess(self.peak_memory_mib(), 240)

    @staticmethod
    def peak_memory_mib():
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


if __name__ == "__main__":
    unittest.main()
