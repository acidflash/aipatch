"""Per-host SQLite state.

States:
  pending    request sent, waiting for a button click
  declined   declined, ask again after remind_at
  rebooting  reboot in progress
  rebooted   reboot successful, waiting for PatchMon to clear the flag (remind_at = grace period)
  unmanaged  host missing from hosts.yml, notification sent
  resolved   reboot no longer needed
"""
import sqlite3
import time
from dataclasses import dataclass

from .patching import TERMINAL, PatchState


@dataclass
class HostState:
    host_id: str
    name: str
    state: str
    message_id: int | None
    remind_at: float | None


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS host_state(
                host_id TEXT PRIMARY KEY, name TEXT, state TEXT NOT NULL,
                message_id INTEGER, remind_at REAL, updated_at REAL);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, ts REAL, host_id TEXT, name TEXT,
                action TEXT, actor TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS host_link(
                host_id TEXT PRIMARY KEY, remote TEXT NOT NULL, vmid INTEGER NOT NULL,
                linked_by TEXT, linked_at REAL);
            CREATE TABLE IF NOT EXISTS patch_state(
                host_id TEXT PRIMARY KEY, name TEXT, run_id TEXT, status TEXT NOT NULL,
                message_id INTEGER, triggered_at REAL);
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        """)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(patch_state)")}
        if "attempts" not in cols:
            self.db.execute("ALTER TABLE patch_state ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")

    def get(self, host_id: str) -> HostState | None:
        r = self.db.execute("SELECT * FROM host_state WHERE host_id=?", (host_id,)).fetchone()
        if not r:
            return None
        return HostState(r["host_id"], r["name"], r["state"], r["message_id"], r["remind_at"])

    def all_active(self) -> list[HostState]:
        rows = self.db.execute("SELECT * FROM host_state WHERE state!='resolved'").fetchall()
        return [HostState(r["host_id"], r["name"], r["state"], r["message_id"], r["remind_at"]) for r in rows]

    def upsert(self, host_id: str, name: str, state: str, message_id: int | None = None,
               remind_at: float | None = None):
        self.db.execute("""
            INSERT INTO host_state(host_id,name,state,message_id,remind_at,updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(host_id) DO UPDATE SET name=excluded.name, state=excluded.state,
              message_id=excluded.message_id, remind_at=excluded.remind_at,
              updated_at=excluded.updated_at
        """, (host_id, name, state, message_id, remind_at, time.time()))

    def transition(self, host_id: str, from_state: str, to_state: str,
                   remind_at: float | None = None) -> bool:
        """Atomic transition. Return False if the state already changed (e.g. a double click)."""
        cur = self.db.execute(
            "UPDATE host_state SET state=?, remind_at=?, updated_at=? WHERE host_id=? AND state=?",
            (to_state, remind_at, time.time(), host_id, from_state))
        return cur.rowcount == 1

    def claim_pending(self, host_id: str, name: str, prev: HostState | None) -> bool:
        """Set pending (without a message) only if the state hasn't changed since reading prev.
        An approval may have arrived in the meantime, in which case we must skip the request."""
        now = time.time()
        if prev is None:
            cur = self.db.execute("""INSERT INTO host_state(host_id,name,state,message_id,remind_at,updated_at)
                                     VALUES(?,?,'pending',NULL,NULL,?) ON CONFLICT(host_id) DO NOTHING""",
                                  (host_id, name, now))
        else:
            cur = self.db.execute("""UPDATE host_state SET name=?, state='pending', message_id=NULL,
                                       remind_at=NULL, updated_at=?
                                     WHERE host_id=? AND state=? AND message_id IS ?""",
                                  (name, now, host_id, prev.state, prev.message_id))
        return cur.rowcount == 1

    def release_pending(self, host_id: str, prev: HostState | None):
        """Undo claim_pending after a failed send only if the state hasn't changed since."""
        if prev is None:
            self.db.execute("DELETE FROM host_state WHERE host_id=? AND state='pending' AND message_id IS NULL",
                            (host_id,))
        else:
            self.db.execute("""UPDATE host_state SET state=?, message_id=?, remind_at=?, updated_at=?
                               WHERE host_id=? AND state='pending' AND message_id IS NULL""",
                            (prev.state, prev.message_id, prev.remind_at, time.time(), host_id))

    def set_message(self, host_id: str, message_id: int):
        self.db.execute("UPDATE host_state SET message_id=? WHERE host_id=?", (message_id, host_id))

    def log(self, host_id: str, name: str, action: str, actor: str = "", detail: str = ""):
        self.db.execute("INSERT INTO events(ts,host_id,name,action,actor,detail) VALUES(?,?,?,?,?,?)",
                        (time.time(), host_id, name, action, actor, detail))

    # --- automatic patching ---
    @staticmethod
    def _ps(r) -> PatchState:
        return PatchState(r["host_id"], r["name"], r["run_id"], r["status"], r["message_id"], r["triggered_at"],
                          r["attempts"])

    def get_patch(self, host_id: str) -> PatchState | None:
        r = self.db.execute("SELECT * FROM patch_state WHERE host_id=?", (host_id,)).fetchone()
        return self._ps(r) if r else None

    def active_patches(self) -> list[PatchState]:
        q = "SELECT * FROM patch_state WHERE status NOT IN (%s)" % ",".join("?" * len(TERMINAL))
        return [self._ps(r) for r in self.db.execute(q, tuple(TERMINAL)).fetchall()]

    def set_patch(self, host_id: str, name: str, run_id: str | None, status: str,
                  message_id: int | None = None, triggered_at: float | None = None, attempts: int = 1):
        self.db.execute("""
            INSERT INTO patch_state(host_id,name,run_id,status,message_id,triggered_at,attempts)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(host_id) DO UPDATE SET name=excluded.name, run_id=excluded.run_id,
              status=excluded.status, message_id=excluded.message_id,
              triggered_at=excluded.triggered_at, attempts=excluded.attempts
        """, (host_id, name, run_id, status, message_id, triggered_at or time.time(), attempts))

    def set_patch_status(self, host_id: str, status: str, at: float | None = None):
        """Set at to move triggered_at, e.g. to the time of failure so retries and cooldowns
        count from then instead of when a queued run started."""
        if at is None:
            self.db.execute("UPDATE patch_state SET status=? WHERE host_id=?", (status, host_id))
        else:
            self.db.execute("UPDATE patch_state SET status=?, triggered_at=? WHERE host_id=?",
                            (status, at, host_id))

    def events(self, host_id: str, limit: int = 5) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM events WHERE host_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                               (host_id, limit)).fetchall()

    def all_patches(self) -> list[PatchState]:
        return [self._ps(r) for r in self.db.execute("SELECT * FROM patch_state").fetchall()]

    # --- manual host -> guest link ---
    def links(self) -> dict[str, tuple[str, int]]:
        return {r["host_id"]: (r["remote"], r["vmid"]) for r in self.db.execute("SELECT * FROM host_link")}

    def set_link(self, host_id: str, remote: str, vmid: int, by: str):
        self.db.execute("""INSERT INTO host_link(host_id,remote,vmid,linked_by,linked_at) VALUES(?,?,?,?,?)
                           ON CONFLICT(host_id) DO UPDATE SET remote=excluded.remote, vmid=excluded.vmid,
                             linked_by=excluded.linked_by, linked_at=excluded.linked_at""",
                        (host_id, remote, vmid, by, time.time()))

    def del_link(self, host_id: str) -> bool:
        return self.db.execute("DELETE FROM host_link WHERE host_id=?", (host_id,)).rowcount == 1

    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value) -> None:
        """Save a single value. None removes the key."""
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, str(value)))
