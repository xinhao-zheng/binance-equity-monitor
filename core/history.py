"""One snapshot per roster per minute · 每组账户每分钟只记一份快照。"""

import json
import sqlite3
import zlib
from bisect import bisect_right
from collections import defaultdict
from hashlib import sha256
from itertools import pairwise
from math import fsum, isfinite

from . import HOUR, MASTER
from .flows import Flows


def _roster(aliases, amounts):
    if aliases and MASTER in amounts and MASTER not in aliases:
        aliases = {MASTER: MASTER, **aliases}
    if aliases and aliases.keys() != amounts.keys():
        raise ValueError("快照账户不一致")
    roster = aliases or {label: label for label in amounts}
    return sha256(json.dumps(roster, sort_keys=True).encode()).hexdigest()


def _labels(epochs):
    """Keep an account's current label across renames. Separate reused labels."""
    automatic = defaultdict(set)
    for _, members in epochs.values():
        for name, identity in members.items():
            if name != identity:
                automatic[f"Sub {identity[:8]}"].add(identity)
    labels, groups = {}, {}
    for t, (_, members) in reversed(epochs.items()):
        groups[t] = {}
        for name, identity in members.items():
            if name == identity and len(automatic[name]) == 1:
                (identity,) = automatic[name]
            if identity not in labels:
                label = name
                while label in labels.values():
                    label += f" {identity[:6]}"
                labels[identity] = label
            groups[t][name] = labels[identity]
    return groups


class History:
    def __init__(self, path):
        self.risk, self.flows, self.account_flows = {}, {}, {}
        self.changed, self.gap_ms = False, 0
        self.breaks = {}
        self.legacy_end = 0
        self._selected = {}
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
            CREATE TABLE IF NOT EXISTS flow_events (
                roster TEXT, slot INTEGER, event TEXT, legs TEXT NOT NULL,
                PRIMARY KEY (slot, roster, event)
            );
            CREATE INDEX IF NOT EXISTS events_by_id ON flow_events(event);
            CREATE TABLE IF NOT EXISTS membership (
                slot INTEGER PRIMARY KEY, roster TEXT NOT NULL, members TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS snapshot_reviews (
                slot INTEGER PRIMARY KEY, readings TEXT NOT NULL, status TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(snapshot_details)")}
        for name, kind in (("wallets", "TEXT"), ("next_ms", "INTEGER"), ("positions", "BLOB")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE snapshot_details ADD COLUMN {name} {kind}")

        self._epochs = {
            t: (key, json.loads(names))
            for t, key, names in self.db.execute("SELECT * FROM membership ORDER BY slot")
        }

    def close(self):
        self.db.close()

    def select(self, aliases, portfolio):
        """Freeze the last active scope on upgrade, including compatible wider snapshots."""
        if self._epochs:
            return
        row = self.db.execute(
            "SELECT roster, slot, amounts FROM snapshots ORDER BY slot DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if not row:
            return
        key, end, raw = row
        amounts = json.loads(raw)
        prior = {k: v for k, v in aliases.items() if k in amounts}
        if (prior and set(prior) != amounts.keys() - {MASTER}) or _roster(prior, amounts) != key:
            prior = {}
            if _roster({}, amounts) != key:
                return
        if portfolio and set(portfolio) < amounts.keys():
            amounts = {k: amounts[k] for k in portfolio}
            prior = {k: v for k, v in prior.items() if k in amounts}
            key = _roster(prior, amounts)
        sources = [key]
        if portfolio:
            for source, data in self.db.execute(
                "SELECT roster, amounts FROM snapshots GROUP BY roster"
            ):
                names = json.loads(data)
                mapping = {k: aliases.get(k, k) for k in names}
                if amounts.keys() < names.keys() and _roster(mapping, names) == source:
                    sources.append(source)
        marks = ",".join("?" for _ in sources)
        first = self.db.execute(
            f"""SELECT MIN(slot) FROM snapshots WHERE slot > COALESCE(
                (SELECT MAX(slot) FROM snapshots WHERE roster NOT IN ({marks})), -1)""",
            sources,
        ).fetchone()[0]
        with self.db:
            self._membership(prior, amounts, key, first if first is not None else end)

    def _membership(self, aliases, amounts, key, slot):
        if self._epochs and self._epochs[max(self._epochs)][0] == key:
            return
        members = {
            name: sha256(aliases[name].encode()).hexdigest() if name in aliases else name
            for name in amounts
        }
        self.db.execute(
            "INSERT OR REPLACE INTO membership VALUES (?, ?, ?)", (slot, key, json.dumps(members))
        )
        self._epochs[slot] = key, members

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
        # The final observation of a slot wins across restarts.
        return self.db.execute(
            """SELECT roster, slot, observed_ms, flow,
                      (SELECT COUNT(*) FROM account_flows
                       WHERE roster=s.roster AND slot=s.slot)
               FROM snapshots s LEFT JOIN snapshot_details USING (roster, slot)
               WHERE slot<=? AND s.rowid=(SELECT MAX(rowid) FROM snapshots WHERE slot=s.slot)
               ORDER BY slot DESC""",
            (end,),
        )

    def previous(self, aliases, amounts, end):
        row = self._observations(end - 1).fetchone()
        if row and (self._epochs or row[0] == _roster(aliases, amounts)):
            observed = row[2] if row[2] is not None else row[1]
            if observed < end:
                return observed
        return None

    def _intervals(self, key, count, end):
        for current, prior in pairwise(self._observations(end)):
            roster, slot, right, net, known = current
            if roster != key or prior[1] < next(iter(self._epochs), 0):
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

    def booked(self, event, exclude=None):
        # A restart can replace the roster in the same slot. Only its final snapshot counts.
        row = self.db.execute(
            """SELECT 1 FROM flow_events e WHERE event=? AND slot IS NOT ?
               AND roster=(SELECT roster FROM snapshots WHERE slot=e.slot
                           ORDER BY rowid DESC LIMIT 1)""",
            (event, exclude),
        ).fetchone()
        return row is not None

    def _save_events(self, key, slot, events):
        self.db.executemany(
            "INSERT OR REPLACE INTO flow_events VALUES (?, ?, ?, ?)",
            ((key, slot, event, json.dumps(legs)) for event, legs in events.items()),
        )

    def _internal(self, slot, names, events):
        # Match both legs of each transfer before netting multiple transfers.
        parts = defaultdict(list)
        for legs in events:
            if len(legs) != 2 or not legs.keys() <= names.keys():
                continue
            if fsum(map(float, legs.values())) == 0:
                for alias, value in legs.items():
                    parts[names[alias]].append(float(value))
        self.internal[slot] = {name: fsum(values) for name, values in parts.items()}

    def repair(self, aliases, amounts, slot, transfers, *, recheck=False):
        key = _roster(aliases, amounts)
        events = transfers.events if isinstance(transfers, Flows) else {}
        if recheck:
            prior = dict(
                self.db.execute(
                    "SELECT alias, amount FROM account_flows WHERE roster=? AND slot=?", (key, slot)
                )
            )
            if prior.keys() != amounts.keys():
                return False
            if events:
                # A partial replay must not erase another posting in the same interval.
                saved = {
                    event: json.loads(legs)
                    for event, legs in self.db.execute(
                        "SELECT event, legs FROM flow_events WHERE roster=? AND slot=?", (key, slot)
                    )
                }
                # Older snapshots have only a net amount. Never replace it with a partial replay.
                if not saved and any(v and transfers.get(k) != v for k, v in prior.items()):
                    return False
                events = saved | events
                if events == saved:
                    return False
                transfers = Flows(events)
            transfers = prior | transfers
            if not events and transfers == prior:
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
            self._save_events(key, slot, events)
            self.db.execute(
                "UPDATE snapshot_details SET flow=? WHERE roster=? AND slot=?", (net, key, slot)
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO account_flows VALUES (?, ?, ?, ?)",
                ((key, slot, alias, float(amount)) for alias, amount in transfers.items()),
            )
        if slot in self._selected and self._selected[slot][0] == key:
            if events:
                self._internal(slot, self._selected[slot][1], events.values())
            self.flows[slot] = net
            for alias, amount in transfers.items():
                label = self._selected[slot][1][alias]
                self.account_flows.setdefault(label, {})[slot] = amount
        return True

    def past_groups(self, end, full):
        """Only revisit prior groups with recent or unresolved transfers."""
        for (_, (key, members)), (stop, _) in pairwise(self._epochs.items()):
            recent = end - stop <= HOUR
            intervals = self._intervals(key, len(members), stop - 1)
            if recent or (full and any(span and not done for span, done in intervals)):
                yield stop, members, recent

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
        positions=None,
    ):
        key = _roster(aliases, amounts)
        if not self._epochs:
            self.select(aliases, tuple(amounts))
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
                       (roster, slot, observed_ms, risk, flow, wallets, next_ms, positions)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        key,
                        end,
                        observed_ms,
                        metrics,
                        flow,
                        json.dumps(wallets or {}, allow_nan=False),
                        next_ms,
                        zlib.compress(json.dumps(positions, allow_nan=False).encode())
                        if positions
                        else None,
                    ),
                )
                if isinstance(account_flows, Flows):
                    self._save_events(key, end, account_flows.events)
                for alias, net in (account_flows or {}).items():
                    if net is None:
                        continue
                    if alias not in amounts or not isfinite(net):
                        raise ValueError("子账户净划转无效")
                    self.db.execute(
                        "INSERT INTO account_flows VALUES (?, ?, ?, ?)", (key, end, alias, net)
                    )
                self._membership(aliases, amounts, key, end)
        return self.read(aliases, amounts, start, end)

    def read(self, aliases, amounts, start, end):
        key = _roster(aliases, amounts)
        prior = self._observations(end - 1).fetchone()
        self.changed = bool(prior and end in self._epochs and end != next(iter(self._epochs)))
        self.gap_ms = end - prior[1] if prior else 0
        epochs = self._epochs or {0: (key, {name: name for name in amounts})}
        starts = list(epochs)
        start = max(start, starts[0])
        self.risk, self.flows, self.account_flows = {}, {}, {}
        self.breaks, self.legacy_end = {}, 0
        groups = _labels(epochs)
        curves = {name: {} for name in groups[starts[bisect_right(starts, end) - 1]].values()}
        self._selected, projected = {}, {}
        self.internal = {}
        self.transitions = {}
        expected = previous = None
        rows = self.db.execute(
            """SELECT slot, amounts, risk, flow, next_ms, roster, wallets, MAX(snapshots.rowid)
               FROM snapshots LEFT JOIN snapshot_details USING (roster, slot)
               WHERE slot BETWEEN ? AND ? GROUP BY slot ORDER BY slot""",
            (start, end),
        )
        for slot, raw, metrics, net, following, source, wallets, _ in rows:
            if expected is not None and expected < slot:
                self.breaks[slot] = expected
            if following is None:
                self.legacy_end = slot
            expected = following or slot + HOUR
            values = json.loads(raw)
            epoch = starts[bisect_right(starts, slot) - 1]
            names = groups[epoch]
            self._selected[slot] = source, names
            if slot == epoch and previous is not None:
                self.transitions[slot] = previous
            previous = slot
            if source != epochs[epoch][0] and epoch == starts[0] and names.keys() < values.keys():
                projected[slot] = names
                net = None
                # Old aggregated positions cannot be split across funded accounts.
                parts = json.loads(wallets or "{}")
                for name in values.keys() - names.keys():
                    if values[name] or not parts.get(name) or any(parts[name].values()):
                        metrics = None
                        break
            elif source != epochs[epoch][0] or values.keys() != names.keys():
                raise RuntimeError("快照账户不一致")
            if metrics is not None:
                self.risk[slot] = json.loads(metrics)
            if net is not None:
                self.flows[slot] = net
            for name, label in names.items():
                curves.setdefault(label, {})[slot] = values[name]
        rows = self.db.execute(
            "SELECT alias, slot, amount, roster FROM account_flows WHERE slot BETWEEN ? AND ? ORDER BY slot",
            (start, end),
        )
        for alias, slot, net, source in rows:
            roster, names = self._selected[slot]
            if source == roster and alias in names:
                self.account_flows.setdefault(names[alias], {})[slot] = net
        events = defaultdict(list)
        for slot, source, legs in self.db.execute(
            "SELECT slot, roster, legs FROM flow_events WHERE slot BETWEEN ? AND ?", (start, end)
        ):
            if self._selected[slot][0] == source:
                events[slot].append(json.loads(legs))
        for slot, postings in events.items():
            self._internal(slot, self._selected[slot][1], postings)
        for slot, names in projected.items():
            if all(slot in self.account_flows.get(k, {}) for k in names.values()):
                self.flows[slot] = fsum(self.account_flows[k][slot] for k in names.values())
        return curves
