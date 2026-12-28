"""WeCom delivery queue · 仅续发最新一期。"""

import logging
from hashlib import sha256
from time import monotonic_ns

from . import HOUR, MINUTE, wecom

log = logging.getLogger(__name__)
BACKOFF = (MINUTE, 2 * MINUTE)


def _prepare(db):
    db.execute("CREATE TABLE IF NOT EXISTS deliveries (slot INTEGER PRIMARY KEY, status TEXT NOT NULL)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS delivery_parts (
            slot INTEGER, part INTEGER, target BLOB, payload BLOB,
            attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
            PRIMARY KEY (slot, part)
        )
    """)


def reserved(db, slot):
    """Any recorded status blocks a second batch for the same slot."""
    _prepare(db)
    return db.execute("SELECT 1 FROM deliveries WHERE slot=?", (slot,)).fetchone() is not None


def _discard(db, slot, reason):
    db.execute("DELETE FROM delivery_parts WHERE slot=?", (slot,))
    db.execute("UPDATE deliveries SET status=? WHERE slot=? AND status='pending'", (reason, slot))
    log.warning("delivery %d  %s, discarded remaining messages", slot, reason)


def enqueue(db, slot, webhook, images, text):
    """Reserve the slot and save the ordered messages in the same transaction."""
    _prepare(db)
    with db:
        if not db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, 'pending')", (slot,)).rowcount:
            return False
        if slot < db.execute("SELECT max(slot) FROM deliveries").fetchone()[0]:
            _discard(db, slot, "superseded")
            return False
        wecom.validate_webhook(webhook)
        parts = list(images.values())
        for png in parts:
            wecom.validate_image(png)
        if text:
            wecom.validate_text(text)
            parts.append(text)
        if not parts:
            raise ValueError("企业微信报表不能为空")
        if old := db.execute("SELECT slot FROM delivery_parts LIMIT 1").fetchone():
            _discard(db, old[0], "superseded")
        target = sha256(webhook.encode()).digest()
        db.executemany(
            "INSERT INTO delivery_parts(slot, part, target, payload) VALUES (?, ?, ?, ?)",
            ((slot, i, target, payload) for i, payload in enumerate(parts, 1)),
        )
    return True


def _finish(db, slot, part, status):
    with db:
        db.execute("DELETE FROM delivery_parts WHERE slot=? AND part=?", (slot, part))
        if (
            status == "complete"
            and db.execute("SELECT 1 FROM delivery_parts WHERE slot=?", (slot,)).fetchone()
        ):
            return
        # Never overwrite an uncertain receipt with a later success or refusal.
        changed = db.execute(
            "UPDATE deliveries SET status=? WHERE slot=? AND (status='pending' OR ?='uncertain')",
            (status, slot, status),
        )
    if changed.rowcount:
        log.info("delivery %d  %s", slot, status)


def flush(db, webhook, now):
    """Release the database lock before each POST."""
    started = monotonic_ns()
    destination = sha256(webhook.encode()).digest()
    _prepare(db)
    while row := db.execute("SELECT * FROM delivery_parts ORDER BY slot, part LIMIT 1").fetchone():
        slot, part, target, payload, attempts, due = row
        expired = now + (monotonic_ns() - started) // 1_000_000 >= slot + HOUR
        if expired or target != destination:
            with db:
                _discard(db, slot, "expired" if expired else "webhook_changed")
            continue
        if due is None:
            log.warning("delivery %d/%d  interrupted, receipt uncertain, skipping", slot, part)
            _finish(db, slot, part, "uncertain")
            continue
        if now < max(slot, due):
            return
        # A crash after this commit leaves the receipt unknown. Never replay the POST.
        with db:
            if not db.execute(
                "UPDATE delivery_parts SET due=NULL WHERE slot=? AND part=? AND due=?",
                (slot, part, due),
            ).rowcount:
                return
        try:
            send = wecom.send_image if isinstance(payload, bytes) else wecom.send_text
            send(webhook, payload)
        except wecom.RetryableError:
            if attempts < len(BACKOFF):
                delay = BACKOFF[attempts]
                with db:
                    db.execute(
                        "UPDATE delivery_parts SET attempts=attempts+1, due=? WHERE slot=? AND part=?",
                        (now + delay, slot, part),
                    )
                log.warning("delivery %d/%d  retry in %ds", slot, part, delay // 1000)
                return
            log.warning("delivery %d/%d  retries exhausted", slot, part)
            _finish(db, slot, part, "failed")
        except (wecom.RejectedError, ValueError):
            log.warning("delivery %d/%d  rejected, skipping", slot, part)
            _finish(db, slot, part, "failed")
        except RuntimeError:
            log.warning("delivery %d/%d  receipt uncertain, skipping", slot, part)
            _finish(db, slot, part, "uncertain")
        else:
            _finish(db, slot, part, "complete")
