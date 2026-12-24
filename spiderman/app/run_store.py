"""Versioned local task snapshots for a single Controller owner."""
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from ..decision import Decision


class SqliteRunStore:
    def __init__(self, path, *, readonly=False):
        self.path = Path(path)
        if not readonly:
            self.path.parent.mkdir(parents=True,exist_ok=True)
        self.connection = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True) if readonly else sqlite3.connect(self.path)
        try:
            version = self.connection.execute('PRAGMA user_version').fetchone()[0]
            if version not in ((1,) if readonly else (0,1)):
                raise ValueError('unsupported task store version')
            if not readonly:
                self.connection.execute('PRAGMA journal_mode=WAL')
                self.connection.execute('PRAGMA synchronous=FULL')
                with self.connection:
                    self.connection.execute('CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
                    self.connection.execute('PRAGMA user_version=1')
        except Exception:
            self.connection.close()
            raise

    def create(self, run):
        try:
            with self.connection:
                self.connection.execute('INSERT INTO runs VALUES (?,?)',
                    (run.task_id,json.dumps(asdict(run),ensure_ascii=False,allow_nan=False)))
        except sqlite3.IntegrityError:
            raise ValueError('duplicate persisted task: '+run.task_id) from None

    def save(self, run):
        with self.connection:
            result = self.connection.execute('UPDATE runs SET payload=? WHERE task_id=?',
                (json.dumps(asdict(run),ensure_ascii=False,allow_nan=False),run.task_id))
            if result.rowcount != 1:
                raise ValueError('task was not reserved in store')

    def load(self):
        from .controller import Run
        result = []
        for key, payload in self.connection.execute('SELECT task_id,payload FROM runs ORDER BY task_id'):
            try:
                data = json.loads(payload)
                if data.get('task_id') != key:
                    raise ValueError('task identity mismatch')
                if data.get('decision') is not None:
                    data['decision'] = Decision(**data['decision'])
                run = Run(**data)
                if run.state not in {'analyzing','reported','rejected','unsupported','sent',
                                     'accepted','running','unknown','succeeded','failed','cancelled'}:
                    raise ValueError('invalid task state')
                result.append(run)
            except (TypeError,ValueError,AttributeError) as exc:
                raise ValueError('invalid persisted task: '+key) from exc
        return result

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
