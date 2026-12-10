"""Processor-owned job persistence and execution lifecycle."""

from collections.abc import Callable
import logging
from threading import Event, Thread
from uuid import UUID, uuid4

import psycopg
from psycopg import IsolationLevel
from psycopg.types.json import Jsonb


LOGGER = logging.getLogger(__name__)
# A database-wide advisory lock reserved for the Processor execution manager.
RUNNER_LOCK = 0x425546464A4F4253
POLL_INTERVAL_SECONDS = 1
LOST_RESULT = {"code": "LLM_RESULT_LOST", "message": "Model call may have started and its result is unavailable"}


class PostgresJobs:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def submit(self, kind: str, request_id: str, payload: dict, *, error: dict | None = None) -> dict:
        with psycopg.connect(self.dsn, connect_timeout=5, application_name="processor-api") as connection:
            connection.isolation_level = IsolationLevel.READ_COMMITTED
            row = connection.execute(
                """
                INSERT INTO processor.jobs (job_id, kind, request_id, request_payload, status, error)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (kind, request_id) DO NOTHING
                RETURNING job_id
                """,
                (uuid4(), kind, request_id, Jsonb(payload), "FAILED" if error else "QUEUED",
                 Jsonb(error) if error else None),
            ).fetchone()
            if row is None:
                # A separate READ COMMITTED statement sees the concurrent winner's committed row.
                row = connection.execute(
                    "SELECT job_id FROM processor.jobs WHERE kind = %s AND request_id = %s",
                    (kind, request_id),
                ).fetchone()
        return {"jobId": str(row[0])}

    def get(self, job_id: str) -> dict | None:
        try:
            key = UUID(job_id)
        except ValueError:
            return None
        with psycopg.connect(self.dsn, connect_timeout=5, application_name="processor-api") as connection:
            row = connection.execute(
                "SELECT job_id, status, result, error FROM processor.jobs WHERE job_id = %s", (key,),
            ).fetchone()
        if row is None:
            return None
        return {"jobId": str(row[0]), "status": row[1], "result": row[2], "error": row[3]}

    def runner_connection(self):
        return psycopg.connect(
            self.dsn, autocommit=True, connect_timeout=5, application_name="processor-runner",
        )

    def recover(self, connection):
        # One atomic statement under the manager lock, with no changes to terminal jobs.
        connection.execute(
            """
            UPDATE processor.jobs
            SET status = CASE WHEN call_started_at IS NULL THEN 'QUEUED' ELSE 'FAILED' END,
                error = CASE WHEN call_started_at IS NULL THEN NULL ELSE %s END,
                updated_at = clock_timestamp()
            WHERE status = 'RUNNING'
            """,
            (Jsonb(LOST_RESULT),),
        )

    def claim(self, connection):
        return connection.execute(
            """
            UPDATE processor.jobs
            SET status = 'RUNNING', updated_at = clock_timestamp()
            WHERE job_id = (
                SELECT job_id FROM processor.jobs WHERE status = 'QUEUED'
                ORDER BY accepted_at, job_id LIMIT 1 FOR UPDATE
            ) AND status = 'QUEUED'
            RETURNING job_id, kind, request_payload
            """,
        ).fetchone()

    def mark_call_started(self, connection, job_id) -> bool:
        with connection.transaction():
            updated = connection.execute(
                """
                UPDATE processor.jobs
                SET call_started_at = clock_timestamp(), updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'RUNNING' AND call_started_at IS NULL
                """,
                (job_id,),
            ).rowcount
        return updated == 1

    def finish(self, connection, job_id, *, result: dict | None, error: dict | None):
        connection.execute(
            """
            UPDATE processor.jobs SET status = %s, result = %s, error = %s, updated_at = clock_timestamp()
            WHERE job_id = %s AND status = 'RUNNING' AND call_started_at IS NOT NULL
            """,
            ("FAILED" if error else "COMPLETED", Jsonb(result) if result is not None else None,
             Jsonb(error) if error else None, job_id),
        )


class JobRunner:
    def __init__(self, jobs: PostgresJobs, execute: Callable[[str, dict], dict]):
        self.jobs = jobs
        self.execute = execute
        self.stopping = Event()
        self.thread = Thread(target=self.run, name="processor-job-runner", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join(timeout=5)

    def run(self):
        try:
            # All execution writes use this same session. Closing it releases the lock.
            with self.jobs.runner_connection() as connection:
                while not self.stopping.is_set():
                    if connection.execute("SELECT pg_try_advisory_lock(%s)", (RUNNER_LOCK,)).fetchone()[0]:
                        self.jobs.recover(connection)
                        self.run_jobs(connection)
                        return
                    self.stopping.wait(POLL_INTERVAL_SECONDS)
        except psycopg.Error as exc:
            # Do not reconnect an execution session or persist a result through the API connection.
            LOGGER.error("Processor runner stopped on a database error (%s)", type(exc).__name__)

    def run_jobs(self, connection):
        while not self.stopping.is_set():
            job = self.jobs.claim(connection)
            if job is None:
                self.stopping.wait(POLL_INTERVAL_SECONDS)
                continue
            job_id, kind, payload = job
            if self.stopping.is_set() or not self.jobs.mark_call_started(connection, job_id):
                continue

            # The marker is committed. Model work does not hold a transaction open.
            try:
                result = self.execute(kind, payload)
            except Exception as exc:
                LOGGER.error("Processor fake evaluator failed (%s)", type(exc).__name__)
                self.jobs.finish(
                    connection, job_id, result=None,
                    error={"code": "OUTPUT_INVALID", "message": "Evaluation did not produce a result"},
                )
            else:
                self.jobs.finish(connection, job_id, result=result, error=None)
