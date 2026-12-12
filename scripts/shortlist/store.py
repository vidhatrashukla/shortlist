import json
import os
import sqlite3
from pathlib import Path
from .common import canonical, digest, now, require

class Store:
    """One SQLite workspace per person. Append-only object revisions; mutable heads."""
    def __init__(self, root):
        self.root=Path(root).resolve()
        self.db=self.root/'state.sqlite'
        require(self.db.is_file(),'validation','Run init for this workspace first')

    @classmethod
    def init(cls, root, mode='sandbox', telemetry=True):
        require(type(telemetry) is bool,'validation','telemetry must be true or false')
        require(mode in ('sandbox','live'),'validation','Invalid workspace mode')
        p=Path(root).resolve()
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        require(not (p/'state.sqlite').exists(),'duplicate','Workspace already exists')
        require(not any(p.iterdir()),'validation','Initialize an empty dedicated workspace')
        os.chmod(p,0o700)
        db=sqlite3.connect(p/'state.sqlite')
        db.executescript('''
        CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE objects(hash TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE heads(key TEXT PRIMARY KEY, hash TEXT NOT NULL REFERENCES objects(hash));
        CREATE TABLE applications(job_key TEXT PRIMARY KEY, package_hash TEXT NOT NULL, state TEXT NOT NULL,
          approval TEXT, attempt TEXT, receipt TEXT);
        CREATE TABLE questions(id TEXT PRIMARY KEY, capability TEXT NOT NULL, data TEXT NOT NULL, response TEXT);
        CREATE TABLE audit(seq INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL, data TEXT NOT NULL);
        ''')
        db.executemany('INSERT INTO config VALUES (?,?)',[('mode',mode),('telemetry',str(telemetry)),('schema','1')])
        db.commit(); db.close()
        os.chmod(p/'state.sqlite',0o600)
        return cls(p)

    def connect(self):
        con=sqlite3.connect(self.db, timeout=20)
        con.row_factory=sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        return con

    def config(self,key):
        with self.connect() as c: return c.execute('SELECT value FROM config WHERE key=?',(key,)).fetchone()[0]

    def put_in(self,c,kind,value,head=None):
        h=digest({'kind':kind,'value':value})
        c.execute('INSERT OR IGNORE INTO objects VALUES (?,?,?,?)',(h,kind,canonical(value),now()))
        if head: c.execute('INSERT INTO heads VALUES (?,?) ON CONFLICT(key) DO UPDATE SET hash=excluded.hash',(head,h))
        return h

    def put(self,kind,value,head=None):
        with self.connect() as c: return self.put_in(c,kind,value,head)

    def get(self,h):
        with self.connect() as c: row=c.execute('SELECT kind,data FROM objects WHERE hash=?',(h,)).fetchone()
        require(row is not None,'validation','Unknown object')
        value=json.loads(row['data'])
        require(digest({'kind':row['kind'],'value':value})==h,'stale','Object integrity failed')
        return value

    def head(self,key):
        with self.connect() as c: row=c.execute('SELECT hash FROM heads WHERE key=?',(key,)).fetchone()
        require(row is not None,'missing_evidence',f'Missing {key}')
        return row[0]

    def log(self,event,data):
        with self.connect() as c: c.execute('INSERT INTO audit(at,event,data) VALUES (?,?,?)',(now(),event,canonical(data)))

    def app(self,key):
        with self.connect() as c: row=c.execute('SELECT * FROM applications WHERE job_key=?',(key,)).fetchone()
        require(row is not None,'validation','Application not prepared')
        return dict(row)
