"""One snapshot per roster per minute · 每组账户每分钟只记一份快照。"""

import json
import sqlite3
from hashlib import sha256
from itertools import pairwise
from math import fsum, isfinite

from . import HOUR, MASTER


def _roster(aliases, amounts):
    # Reassigning an alias starts a new history.
    if aliases and MASTER in amounts and MASTER not in aliases:
        aliases = {MASTER: MASTER, **aliases}
    if aliases and aliases.keys() != amounts.keys():
        raise ValueError("快照账户不一致")
    roster = aliases or {label: label for label in amounts}
    return sha256(json.dumps(roster, sort_keys=True).encode()).hexdigest()


class History:
    def __init__(self, path):
        self.risk, self.flows, self.account_flows = {}, {}, {}
        self.changed, self.gap_ms = False, 0
        self.breaks = {}
        self.legacy_end = 0
        self._window = None, 0, 0
        self._sources = set()
        self.db = sqlite3.connect(path, timeout=10)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS snapshots (
                roster TEXT, slot INTEGER, amounts TEXT NOT NULL,
                PRIMARY KEY (roster, slot)
            );
            CREATE INDEX IF NOT EXISTS snapshots_by_slot ON snapshots(slot);
            CREATE TABLE IF NOT EXISTS snapshot_details (
                roster TEXT, slot INTEGER, observed_ms INTEGER, risk TEXT, flow REAL,
                PRIMARY KEY (roster, slot)
            );
            CREATE TABLE IF NOT EXISTS account_flows (
                roster TEXT, slot INTEGER, alias TEXT, amount REAL NOT NULL,
                PRIMARY KEY (roster, slot, alias)
            );
            CREATE TABLE IF NOT EXISTS snapshot_reviews (
                slot INTEGER PRIMARY KEY, readings TEXT NOT NULL, status TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(snapshot_details)")}
        for name, kind in (("wallets", "TEXT"), ("next_ms", "INTEGER")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE snapshot_details ADD COLUMN {name} {kind}")

    def close(self):
        self.db.close()

    def select(self, aliases, portfolio):
        """Reuse larger rosters only when all selected identities still match."""
        self._sources.clear()
        if not portfolio:
            return
        for key, raw in self.db.execute("SELECT roster, amounts FROM snapshots GROUP BY roster"):
            names = json.loads(raw)
            prior = {name: aliases.get(name, name) for name in names}
            if set(portfolio) < names.keys() and _roster(prior, names) == key:
                self._sources.add(key)

    def baseline(self, aliases, end):
        row = self.db.execute(
            """SELECT roster, amounts, wallets FROM snapshots LEFT JOIN snapshot_details USING (roster, slot)
               WHERE slot < ? ORDER BY slot DESC, snapshots.rowid DESC LIMIT 1""",
            (end,),
        ).fetchone()
        if not row:
            return {}, {}
        amounts = json.loads(row[1])
        # Keep prior wallet checks when adding accounts, never across alias reassignments.
        prior = {name: aliases.get(name, name) for name in amounts}
        if row[0] != _roster(prior, amounts):
            return None, {}
        return amounts, json.loads(row[2] or "{}")

    def review(self, slot, readings):
        with self.db:
            self.db.execute(
                """INSERT INTO snapshot_reviews VALUES (?, ?, 'pending')
                   ON CONFLICT(slot) DO UPDATE SET readings=excluded.readings
                   WHERE snapshot_reviews.status='pending'""",
                (slot, json.dumps(readings, allow_nan=False)),
            )

    def _observations(self, end):
        # Filtering by roster would splice the two A periods in A → AB → A.
        return self.db.execute(
            """SELECT roster, slot, observed_ms, flow,
                      (SELECT COUNT(*) FROM account_flows
                       WHERE roster=s.roster AND slot=s.slot)
               FROM snapshots s LEFT JOIN snapshot_details USING (roster, slot)
               WHERE slot<=? ORDER BY slot DESC, s.rowid DESC""",
            (end,),
        )

    def previous(self, aliases, amounts, end):
        row = self._observations(end - 1).fetchone()
        if row and (row[0] in self._sources or row[0] == _roster(aliases, amounts)):
            observed = row[2] if row[2] is not None else row[1]
            if observed < end:
                return observed
        return None

    def _intervals(self, key, count, end):
        for current, prior in pairwise(self._observations(end)):
            roster, slot, right, net, known = current
            if roster != key or (prior[0] != key and prior[0] not in self._sources):
                break
            left = prior[2]
            valid = type(left) is int and type(right) is int and 0 <= left < right
            yield (slot, left, right) if valid else None, net is not None and known == count

    def gaps(self, aliases, amounts, end):
        intervals = self._intervals(_roster(aliases, amounts), len(amounts), end)
        return [span for span, complete in intervals if span and not complete]

    def recent(self, aliases, amounts, end):
        intervals = self._intervals(_roster(aliases, amounts), len(amounts), end - 1)
        span, complete = next(intervals, (None, False))
        return span if complete else None

    def overlap(self, aliases, amounts, end):
        """Revisit the hour before the previous observation, including after downtime."""
        last = self.recent(aliases, amounts, end)
        if not last:
            return []
        spans = [last]
        earlier = self._intervals(_roster(aliases, amounts), len(amounts), last[0] - 1)
        for span, _ in earlier:
            if not span or span[2] <= last[2] - HOUR or span[2] != spans[-1][1]:
                break
            spans.append(span)
        return spans[::-1]

    def repair(self, aliases, amounts, slot, transfers, *, recheck=False):
        key = _roster(aliases, amounts)
        if recheck:
            prior = dict(
                self.db.execute(
                    "SELECT alias, amount FROM account_flows WHERE roster=? AND slot=?", (key, slot)
                )
            )
            if prior.keys() != amounts.keys():
                return False
            transfers = prior | transfers
            if transfers == prior:
                return False
        if (
            not isinstance(transfers, dict)
            or transfers.keys() != amounts.keys()
            or any(type(n) not in (int, float) for n in transfers.values())
        ):
            raise ValueError("划转账户或金额无效")
        try:
            net = fsum(transfers.values())
        except (OverflowError, ValueError):
            raise ValueError("净划转金额无效") from None
        if not isfinite(net):
            raise ValueError("净划转金额无效")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            span, complete = next(self._intervals(key, len(amounts), slot), (None, False))
            if not span or span[0] != slot or (complete and not recheck):
                return False
            self.db.execute(
                "UPDATE snapshot_details SET flow=? WHERE roster=? AND slot=?", (net, key, slot)
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO account_flows VALUES (?, ?, ?, ?)",
                ((key, slot, alias, float(amount)) for alias, amount in transfers.items()),
            )
        roster, start, end = self._window
        if key == roster and start <= slot <= end:
            self.flows[slot] = net
            for alias, amount in transfers.items():
                self.account_flows.setdefault(alias, {})[slot] = amount
        return True

    def record(
        self,
        aliases,
        amounts,
        start,
        end,
        *,
        risk=None,
        flow=None,
        observed_ms=None,
        account_flows=None,
        wallets=None,
        next_ms=None,
    ):
        key = _roster(aliases, amounts)
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO snapshots VALUES (?, ?, ?)",
                (key, end, json.dumps(amounts, allow_nan=False)),
            )
            if inserted.rowcount:
                self.db.execute("UPDATE snapshot_reviews SET status='confirmed' WHERE slot=?", (end,))
                if flow is not None and not isfinite(flow):
                    raise ValueError("净划转金额无效")
                metrics = json.dumps(risk, allow_nan=False) if risk else None
                self.db.execute(
                    """INSERT INTO snapshot_details
                       (roster, slot, observed_ms, risk, flow, wallets, next_ms) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        key,
                        end,
                        observed_ms,
                        metrics,
                        flow,
                        json.dumps(wallets or {}, allow_nan=False),
                        next_ms,
                    ),
                )
                for alias, net in (account_flows or {}).items():
                    if net is None:
                        continue
                    if alias not in amounts or not isfinite(net):
                        raise ValueError("子账户净划转无效")
                    self.db.execute(
                        "INSERT INTO account_flows VALUES (?, ?, ?, ?)", (key, end, alias, net)
                    )
        return self.read(aliases, amounts, start, end)

    def read(self, aliases, amounts, start, end):
        key = _roster(aliases, amounts)
        prior = self._observations(end - 1).fetchone()
        sources = (key, *self._sources)
        marks = ",".join("?" for _ in sources)
        self.changed = bool(prior and prior[0] not in sources)
        self.gap_ms = end - prior[1] if prior and not self.changed else 0
        boundary = self.db.execute(
            f"SELECT MAX(slot) FROM snapshots WHERE slot<? AND roster NOT IN ({marks})", (end, *sources)
        ).fetchone()[0]
        if boundary is not None:
            # The last roster recorded in a shared minute determines continuity.
            latest = self._observations(boundary).fetchone()[0]
            start = max(start, boundary if latest in sources else boundary + 1)
        self._window = key, start, end
        curves = {name: {} for name in amounts}
        self.risk, self.flows, self.account_flows = {}, {}, {}
        self.breaks, self.legacy_end = {}, 0
        expected = None
        projected = {}
        rows = self.db.execute(
            f"""SELECT slot, amounts, risk, flow, next_ms, roster, wallets, MAX(snapshots.rowid)
               FROM snapshots LEFT JOIN snapshot_details USING (roster, slot)
               WHERE roster IN ({marks}) AND slot BETWEEN ? AND ? GROUP BY slot ORDER BY slot""",
            (*sources, start, end),
        )
        for slot, raw, metrics, net, following, source, wallets, _ in rows:
            if expected is not None and expected < slot:
                self.breaks[slot] = expected
            if following is None:
                self.legacy_end = slot
            expected = following or slot + HOUR
            values = json.loads(raw)
            if source != key:
                projected[slot] = source
                net = None
                # Combined exposures cannot be split while an excluded wallet was funded.
                parts = json.loads(wallets or "{}")
                for name in values.keys() - amounts.keys():
                    if values[name] or not parts.get(name) or any(parts[name].values()):
                        metrics = None
                        break
            elif values.keys() != amounts.keys():
                raise RuntimeError("快照账户不一致")
            if metrics is not None:
                self.risk[slot] = json.loads(metrics)
            if net is not None:
                self.flows[slot] = net
            for label in curves:
                curves[label][slot] = values[label]
        rows = self.db.execute(
            f"""SELECT alias, slot, amount, roster FROM account_flows
                WHERE roster IN ({marks}) AND slot BETWEEN ? AND ? ORDER BY slot""",
            (*sources, start, end),
        )
        for alias, slot, net, source in rows:
            if source == projected.get(slot, key) and alias in curves:
                self.account_flows.setdefault(alias, {})[slot] = net
        for slot in projected:
            if all(slot in self.account_flows.get(name, {}) for name in curves):
                self.flows[slot] = fsum(self.account_flows[name][slot] for name in curves)
        return curves
