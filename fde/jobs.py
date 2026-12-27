"""Local pilot queue. The browser never owns the worker's lifetime."""

import asyncio
import fcntl
import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from time import time
from uuid import uuid4

from azure.core.exceptions import AzureError


class Conflict(Exception):
    pass


class Full(Exception):
    pass


class Jobs:
    def __init__(self, path, *, capacity=10, ttl=1800, clock=time):
        self.path, self.capacity, self.ttl, self.clock = path, capacity, ttl, clock
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, request TEXT NOT NULL, digest TEXT NOT NULL,
                state TEXT NOT NULL, expires REAL NOT NULL, payload TEXT, events TEXT NOT NULL DEFAULT '[]',
                checkpoint TEXT, resumed INTEGER NOT NULL DEFAULT 0,
                UNIQUE(owner, request))''')

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA secure_delete=ON')
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM jobs WHERE expires <= ?', (self.clock(),))
            yield db

    def submit(self, owner, request, payload):
        body = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self.transaction() as db:
            existing = db.execute('SELECT id, digest FROM jobs WHERE owner=? AND request=?', (owner, request)).fetchone()
            if existing:
                if existing['digest'] != digest:
                    raise Conflict
                return existing['id']
            if db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running','paused')").fetchone()[0] >= self.capacity:
                raise Full
            job = uuid4().hex
            db.execute('''INSERT INTO jobs (id,owner,request,digest,state,expires,payload)
                          VALUES (?,?,?,?,'queued',?,?)''', (job, owner, request, digest, self.clock() + self.ttl, body))
            return job

    def read(self, owner, job):
        with self.transaction() as db:
            row = db.execute('SELECT state,events FROM jobs WHERE id=? AND owner=?', (job, owner)).fetchone()
        if row:
            return dict(id=job, status=row['state'], events=json.loads(row['events']))

    def claim(self):
        with self.transaction() as db:
            row = db.execute("SELECT id,payload,checkpoint FROM jobs WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE jobs SET state='running',expires=? WHERE id=?", (self.clock() + self.ttl, row['id']))
        return row['id'], json.loads(row['payload']), json.loads(row['checkpoint'] or 'null')

    def checkpoint(self, job, evidence):
        with self.transaction() as db:
            db.execute("UPDATE jobs SET checkpoint=? WHERE id=? AND state='running' AND resumed=0",
                       (json.dumps(evidence), job))

    def running(self, job):
        with self.transaction() as db:
            return db.execute("SELECT 1 FROM jobs WHERE id=? AND state='running'", (job,)).fetchone() is not None

    def interrupt(self, job=None, failure=None):
        with self.transaction() as db:
            db.execute('''UPDATE jobs SET state='paused' WHERE state='running' AND checkpoint IS NOT NULL
                          AND resumed=0 AND (? IS NULL OR id=?)''', (job, job))
            failure = failure or dict(type='error', code='interrupted', message='Worker interrupted. No answer was released.')
            db.execute('''UPDATE jobs SET state='failed',payload=NULL,checkpoint=NULL,
                          events=json_insert(events,'$[#]',json(?)) WHERE state='running' AND (? IS NULL OR id=?)''',
                       (json.dumps(failure), job, job))

    def resume(self, owner, job):
        with self.transaction() as db:
            db.execute('''UPDATE jobs SET state='queued',resumed=1,events='[]',expires=?
                          WHERE id=? AND owner=? AND state='paused' ''', (self.clock() + self.ttl, job, owner))
        return self.read(owner, job)

    def record(self, job, event):
        state = {'progress': 'running', 'result': 'succeeded', 'error': 'failed'}[event['type']]
        with self.transaction() as db:
            changed = db.execute('''UPDATE jobs SET state=:state,events=json_insert(events,'$[#]',json(:event)),
                payload=CASE WHEN :state='running' THEN payload END,
                checkpoint=CASE WHEN :state='running' THEN checkpoint END,
                expires=:expires WHERE id=:id AND state='running' ''',
                dict(state=state, event=json.dumps(event), expires=self.clock() + self.ttl, id=job))
            return bool(changed.rowcount)

    def cancel(self, owner, job):
        with self.transaction() as db:
            db.execute('''UPDATE jobs SET state='cancelled',payload=NULL,checkpoint=NULL,events='[]'
                          WHERE id=? AND owner=? AND state IN ('queued','running','paused')''', (job, owner))
        return self.read(owner, job)


class Workers:
    def __init__(self, jobs, run, *, parallel=2, seconds=600):
        self.jobs, self.run = jobs, run
        self.parallel, self.seconds = parallel, seconds
        self.wake = asyncio.Event()
        self.active = {}

    @asynccontextmanager
    async def lifespan(self):
        local = isinstance(self.jobs, Jobs)
        with self.jobs.path.with_suffix('.lock').open('a') if local else nullcontext() as lock:
            if local:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                await asyncio.to_thread(self.jobs.interrupt)
            tasks = [asyncio.create_task(self.consume()) for _ in range(self.parallel)]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if local:
                    await asyncio.to_thread(self.jobs.interrupt)

    async def consume(self):
        while True:
            self.wake.clear()
            try:
                claimed = await asyncio.to_thread(self.jobs.claim)
            except AzureError:
                claimed = None
            if not claimed:
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=30)
                except TimeoutError:
                    pass
                continue
            job, payload, checkpoint = claimed
            task = self.active[job] = asyncio.create_task(self.execute(job, payload, checkpoint))
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except AzureError:
                continue
            finally:
                self.active.pop(job, None)
                del payload, checkpoint, claimed, task

    async def execute(self, job, payload, checkpoint):
        async def publish(event):
            if event['type'] == 'checkpoint':
                await asyncio.to_thread(self.jobs.checkpoint, job, event['evidence'])
            else:
                await asyncio.to_thread(self.jobs.record, job, event)

        try:
            if not await asyncio.to_thread(self.jobs.running, job):
                return
            async with asyncio.timeout(self.seconds):
                terminal = await self.run(payload, checkpoint, publish)
        except TimeoutError:
            terminal = dict(type='error', code='turn_timeout', message='Research job deadline reached.')
        except Exception:
            terminal = dict(type='error', code='run_failed', message='Research could not finish.')
        if terminal.get('code') in ('turn_timeout', 'model_timeout', 'model_read_timeout', 'model_connection',
                                    'model_capacity'):
            await asyncio.to_thread(self.jobs.interrupt, job, terminal)
        else:
            await publish(terminal)

    async def cancel(self, owner, job):
        state = await asyncio.to_thread(self.jobs.cancel, owner, job)
        if state and state['status'] == 'cancelled' and job in self.active:
            self.active[job].cancel()
        return state