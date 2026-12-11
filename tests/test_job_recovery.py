"""B01 integration tests for a disposable loopback PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[1]
SMALL = "/v1/small-evaluations"
LARGE = "/v1/batch-selections"
META = {"contractVersion": 2, "batchId": "2026-W51", "asOf": "2026-12-17T18:00:00+09:00",
        "variant": "D0", "timeMode": "STRICT"}


def small(request_id):
    return {"meta": META, "companyId": "005930", "evaluationId": request_id,
            "snapshotId": "SN-005930", "snapshot": {}}


def large(request_id):
    return {"meta": META, "selectionId": request_id, "entries": [
        {"companyId": "005930", "expectedEvaluationId": "EV-1", "expectedSnapshotId": "SN-005930",
         "runStatus": "FAILED", "evaluation": None},
    ]}


class Worker:
    def __init__(self, path, dsn, mode):
        self.path = path
        self.process = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), "worker", str(path), mode],
            cwd=ROOT, env={**os.environ, "PROCESSOR_DATABASE_URL": dsn},
        )

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)

    def request(self, method, route, data=None):
        port = (self.path / "port").read_text(encoding="ascii")
        request = Request(f"http://127.0.0.1:{port}{route}", method=method,
                          data=json.dumps(data).encode() if data is not None else None,
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.code, json.load(response)


class JobRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ.get("PROCESSOR_TEST_DATABASE_URL")
        cls.admin_dsn = os.environ.get("PROCESSOR_TEST_ADMIN_DATABASE_URL")
        if not cls.dsn or not cls.admin_dsn:
            raise unittest.SkipTest("set both isolated B01 test database URLs")
        app, admin = map(conninfo_to_dict, (cls.dsn, cls.admin_dsn))
        for settings, user in ((app, "b01_app"), (admin, "b01_owner")):
            if (settings.get("host") != "127.0.0.1" or settings.get("hostaddr")
                    or settings.get("dbname") != "processor_b01_test" or settings.get("user") != user
                    or not settings.get("port", "").isdigit() or int(settings["port"]) <= 5432):
                raise ValueError("B01 tests require the dedicated roles and isolated loopback port")
        if app["port"] != admin["port"]:
            raise ValueError("B01 test URLs must point to the same isolated server")

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="processor-b01-")))
        self.worker_count = 0
        self.prefix = f"{self.directory.name}:"
        self.addCleanup(self.cleanup_rows)

    def cleanup_rows(self):
        with psycopg.connect(self.admin_dsn) as connection:
            connection.execute(
                "DELETE FROM processor.jobs WHERE left(request_id, %s) = %s", (len(self.prefix), self.prefix),
            )

    def query(self, statement, parameters=()):
        with psycopg.connect(self.admin_dsn, autocommit=True) as connection:
            return connection.execute(statement, parameters).fetchone()

    def wait_for(self, probe, description):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            value = probe()
            if value:
                return value
            sleep(0.025)
        self.fail(f"timed out waiting for {description}")

    def start(self, mode="normal"):
        self.worker_count += 1
        path = self.directory / str(self.worker_count)
        path.mkdir()
        worker = Worker(path, self.dsn, mode)
        self.addCleanup(worker.stop)

        def healthy():
            self.assertIsNone(worker.process.poll(), "worker exited before serving health")
            try:
                return worker.request("GET", "/health")[0] == 200
            except (FileNotFoundError, URLError):
                return False

        self.wait_for(healthy, "worker health")
        return worker

    def submit(self, worker, route, body):
        status, response = worker.request("POST", route, body)
        self.assertEqual(status, 202, response)
        return response["jobId"]

    def job(self, worker, job_id):
        status, job = worker.request("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200, job)
        return job

    def terminal(self, worker, job_id):
        def done():
            job = self.job(worker, job_id)
            return job if job["status"] in ("COMPLETED", "FAILED") else None

        return self.wait_for(done, "terminal job status")

    def test_acceptance_survives_process_restart(self):
        first = self.start("before")
        payload = small(self.prefix + "acceptance")
        job_id = self.submit(first, SMALL, payload)
        self.assertEqual(self.query(
            "SELECT request_payload FROM processor.jobs WHERE job_id = %s", (job_id,),
        ), (payload | {"conditions": []},))
        first.stop()
        second = self.start()
        self.assertEqual(self.job(second, job_id)["jobId"], job_id)
        self.assertEqual(self.submit(second, SMALL, payload), job_id)

    def test_sequential_duplicates_keep_first_request_and_result(self):
        worker = self.start()
        request_id = self.prefix + "sequential"
        job_ids = set()
        for route, build in ((SMALL, small), (LARGE, large)):
            with self.subTest(route=route):
                body = build(request_id)
                job_id = self.submit(worker, route, body)
                original = self.terminal(worker, job_id)
                self.assertEqual(original["status"], "COMPLETED")
                replacement = body | {"meta": META | {"batchId": "replacement"}}
                self.assertEqual(self.submit(worker, route, replacement), job_id)
                self.assertEqual(self.job(worker, job_id), original)
                self.assertEqual(self.query(
                    "SELECT request_payload->'meta' FROM processor.jobs WHERE job_id = %s", (job_id,),
                ), (META,))
                job_ids.add(job_id)
        self.assertEqual(len(job_ids), 2)

    def test_overlapping_duplicate_requests_wait_for_commit_and_create_one_job(self):
        worker = self.start()
        for kind, route, build in (("small", SMALL, small), ("large", LARGE, large)):
            with self.subTest(kind=kind):
                request_id = self.prefix + kind
                body = build(request_id)
                with ThreadPoolExecutor(max_workers=2) as callers:
                    with psycopg.connect(self.admin_dsn) as blocker:
                        blocker.execute(
                            "INSERT INTO processor.jobs (job_id, kind, request_id, request_payload) "
                            "VALUES (%s, %s, %s, %s)", (uuid4(), kind, request_id, Jsonb(body)),
                        )
                        pending = [callers.submit(self.submit, worker, route, body) for _ in range(2)]
                        self.wait_for(lambda: self.query(
                            "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'processor-api' "
                            "AND wait_event_type = 'Lock' AND query LIKE '%%INSERT INTO processor.jobs%%'",
                        )[0] == 2, "both HTTP requests waiting on the conflicting insert")
                        self.assertFalse(any(call.done() for call in pending))
                        blocker.rollback()
                    first, second = (call.result(timeout=12) for call in pending)
                self.assertEqual(first, second)
                self.assertEqual(self.query(
                    "SELECT count(*) FROM processor.jobs WHERE kind = %s AND request_id = %s", (kind, request_id),
                ), (1,))
                self.assertEqual(self.terminal(worker, first)["status"], "COMPLETED")
                self.assertEqual((worker.path / "calls").read_text().splitlines().count(request_id), 1)

    def wait_at_boundary(self, worker):
        self.wait_for(lambda: (worker.path / "boundary").exists(), "interrupted worker boundary")

    def test_pre_call_restart_resumes_same_job(self):
        first = self.start("before")
        job_id = self.submit(first, SMALL, small(self.prefix + "pre-call"))
        self.wait_at_boundary(first)
        self.assertEqual(self.query(
            "SELECT status, call_started_at FROM processor.jobs WHERE job_id = %s", (job_id,),
        ), ("RUNNING", None))
        self.assertFalse((first.path / "calls").exists())
        first.stop()
        second = self.start()
        self.assertEqual(self.terminal(second, job_id)["status"], "COMPLETED")
        self.assertEqual((second.path / "calls").read_text().splitlines(), [self.prefix + "pre-call"])

    def assert_lost(self, worker, job_id):
        job = self.terminal(worker, job_id)
        self.assertEqual(job["status"], "FAILED")
        self.assertEqual(job["error"]["code"], "LLM_RESULT_LOST")
        self.assertIsNone(job["result"])
        return job

    def test_started_and_ambiguous_calls_are_never_replayed(self):
        for mode in ("calling", "ambiguous"):
            with self.subTest(mode=mode):
                first = self.start(mode)
                request_id = self.prefix + mode
                job_id = self.submit(first, SMALL, small(request_id))
                self.wait_at_boundary(first)
                status, started = self.query(
                    "SELECT status, call_started_at FROM processor.jobs WHERE job_id = %s", (job_id,),
                )
                self.assertEqual(status, "RUNNING")
                self.assertIsNotNone(started)
                self.assertEqual((first.path / "calls").exists(), mode == "calling")
                first.stop()
                second = self.start()
                lost = self.assert_lost(second, job_id)
                self.assertEqual(self.submit(second, SMALL, small(request_id)), job_id)
                next_id = self.submit(second, SMALL, small(request_id + "-next"))
                self.assertEqual(self.terminal(second, next_id)["status"], "COMPLETED")
                self.assertEqual(self.job(second, job_id), lost)
                self.assertEqual((second.path / "calls").read_text().splitlines(), [request_id + "-next"])
                second.stop()

    def test_restart_keeps_completed_result_and_input_failure(self):
        first = self.start()
        completed_id = self.submit(first, LARGE, large(self.prefix + "completed"))
        failed_id = self.submit(first, LARGE, large(self.prefix + "empty") | {"entries": []})
        records = {job_id: self.terminal(first, job_id) for job_id in (completed_id, failed_id)}
        self.assertEqual(records[completed_id]["status"], "COMPLETED")
        self.assertEqual(records[failed_id]["error"]["code"], "INPUT_INVALID")
        first.stop()
        second = self.start()
        for job_id, record in records.items():
            self.assertEqual(self.job(second, job_id), record)
        self.assertFalse((second.path / "calls").exists())

    def calls(self, worker):
        path = worker.path / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_runs_at_most_five_model_calls_at_once(self):
        worker = self.start("hold")
        request_ids = [f"{self.prefix}parallel-{index}" for index in range(6)]
        job_ids = [self.submit(worker, SMALL, small(request_id)) for request_id in request_ids]
        self.wait_for(lambda: len(self.calls(worker)) == 5, "five model calls in flight")
        # Longer than the runner poll interval: the sixth job must stay queued while five calls are held.
        sleep(2.5)
        self.assertEqual(len(self.calls(worker)), 5)
        self.assertEqual(self.query(
            "SELECT count(*) FILTER (WHERE status = 'RUNNING' AND call_started_at IS NOT NULL), "
            "count(*) FILTER (WHERE status = 'QUEUED') FROM processor.jobs WHERE left(request_id, %s) = %s",
            (len(self.prefix), self.prefix),
        ), (5, 1))
        (worker.path / "release").touch()
        for job_id in job_ids:
            self.assertEqual(self.terminal(worker, job_id)["status"], "COMPLETED")
        self.assertEqual(sorted(self.calls(worker)), sorted(request_ids))

    def test_restart_marks_every_started_concurrent_call_lost_without_replay(self):
        first = self.start("hold")
        request_ids = [f"{self.prefix}inflight-{index}" for index in range(3)]
        job_ids = [self.submit(first, SMALL, small(request_id)) for request_id in request_ids]
        self.wait_for(lambda: len(self.calls(first)) == 3, "three model calls in flight")
        first.stop()
        second = self.start()
        for job_id in job_ids:
            self.assert_lost(second, job_id)
        self.assertEqual(self.calls(second), [])

    def test_lock_loss_fences_every_late_concurrent_result(self):
        old = self.start("hold")
        request_ids = [f"{self.prefix}fenced-{index}" for index in range(2)]
        job_ids = [self.submit(old, SMALL, small(request_id)) for request_id in request_ids]
        self.wait_for(lambda: len(self.calls(old)) == 2, "two model calls in flight")
        pid = int((old.path / "db-pid").read_text())
        owner = self.start()
        self.assertEqual(self.query("SELECT pg_terminate_backend(%s, 3000)", (pid,)), (True,))
        lost = [self.assert_lost(owner, job_id) for job_id in job_ids]
        (old.path / "release").touch()
        self.wait_for(lambda: (old.path / "returned").exists(), "late fake model responses")
        self.wait_for(lambda: (old.path / "runner-ended").exists(), "old runner to stop after losing its session")
        sleep(1)
        self.assertEqual([self.job(owner, job_id) for job_id in job_ids], lost)
        self.assertEqual(self.calls(owner), [])

    def test_lock_loss_fences_late_worker_result_and_further_work(self):
        old = self.start("calling")
        lost_id = self.submit(old, SMALL, small(self.prefix + "lost-lock"))
        self.wait_at_boundary(old)
        pid = int((old.path / "db-pid").read_text())
        self.assertEqual(self.query(
            "SELECT xact_start IS NULL FROM pg_stat_activity WHERE pid = %s AND usename = 'b01_app'", (pid,),
        ), (True,))
        owner = self.start()
        self.wait_for(lambda: self.query(
            "SELECT pid FROM pg_stat_activity WHERE application_name = 'processor-runner' "
            "AND usename = 'b01_app' AND pid <> %s AND state = 'idle' AND query LIKE '%%pg_try_advisory_lock%%'",
            (pid,),
        ), "standby runner waiting for the existing advisory lock")
        self.assertEqual(self.job(owner, lost_id)["status"], "RUNNING")
        self.assertFalse((owner.path / "calls").exists())
        self.assertEqual(self.query("SELECT pg_terminate_backend(%s, 3000)", (pid,)), (True,))
        lost = self.assert_lost(owner, lost_id)
        (old.path / "release").touch()
        self.wait_for(lambda: (old.path / "returned").exists(), "late fake model response")
        self.wait_for(lambda: (old.path / "runner-ended").exists(), "old runner to stop after losing its session")
        later_id = self.submit(old, SMALL, small(self.prefix + "new-owner"))
        self.assertEqual(self.terminal(owner, later_id)["status"], "COMPLETED")
        self.assertEqual(self.job(owner, lost_id), lost)
        self.assertEqual((old.path / "calls").read_text().splitlines(), [self.prefix + "lost-lock"])
        self.assertEqual((owner.path / "calls").read_text().splitlines(), [self.prefix + "new-owner"])


def serve(path, mode):
    sys.path.insert(0, str(ROOT))
    import uvicorn
    import main
    from jobs import JobRunner, PostgresJobs

    def pause():
        (path / "boundary").touch()
        while not (path / "release").exists():
            sleep(0.025)

    execute = main.execute_job
    mark = PostgresJobs.mark_call_started
    run = JobRunner.run

    def mark_call(store, connection, job_id):
        pid = connection.execute("SELECT pg_backend_pid()").fetchone()[0]
        (path / "db-pid").write_text(str(pid))
        if mode == "before":
            pause()
        started = mark(store, connection, job_id)
        if mode == "ambiguous":
            pause()
        return started

    def model(kind, payload):
        with (path / "calls").open("a") as log:
            log.write(payload["evaluationId" if kind == "small" else "selectionId"] + "\n")
        if mode == "calling":
            pause()
        if mode == "hold":
            while not (path / "release").exists():
                sleep(0.025)
        result = execute(kind, payload)
        (path / "returned").touch()
        return result

    def report_exit(runner):
        try:
            run(runner)
        finally:
            (path / "runner-ended").touch()

    PostgresJobs.mark_call_started = mark_call
    JobRunner.run = report_exit
    main.execute_job = model

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        (path / "port").write_text(str(listener.getsockname()[1]), encoding="ascii")
        server = uvicorn.Server(uvicorn.Config(main.app, lifespan="on", log_level="warning"))
        server.run(sockets=[listener])


if __name__ == "__main__" and sys.argv[1:2] == ["worker"]:
    serve(Path(sys.argv[2]), sys.argv[3])
