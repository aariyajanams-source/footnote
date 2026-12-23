"""Deterministic synthetic warehouse for the demo and the tests.

Everything here is fabricated. The company, accounts and numbers do not describe any real
business. The generator is seeded, so the same seed always yields the same database.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

SEED = 20261210
DATA_START = date(2025, 1, 1)
DATA_END = date(2026, 6, 30)
USAGE_WINDOW_DAYS = 120
PARTNER_INTRODUCED = date(2026, 3, 1)

SCHEMA = """
CREATE TABLE accounts (
  account_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  segment TEXT NOT NULL,          -- SMB | Mid-Market | Enterprise | Partner
  region TEXT NOT NULL,
  created_at TEXT NOT NULL,       -- YYYY-MM-DD
  is_test INTEGER NOT NULL        -- 1 = internal or demo account
);
CREATE TABLE contacts (
  contact_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(account_id),
  email TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE events (
  event_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  event_date TEXT NOT NULL,
  kind TEXT NOT NULL              -- conference | webinar | roadshow
);
CREATE TABLE event_registrations (
  reg_id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES events(event_id),
  contact_id INTEGER NOT NULL REFERENCES contacts(contact_id),
  registered_at TEXT NOT NULL,
  status TEXT NOT NULL            -- attended | no_show | cancelled
);
CREATE TABLE deals (
  deal_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(account_id),
  created_at TEXT NOT NULL,
  closed_at TEXT,                 -- NULL while open
  stage TEXT NOT NULL,            -- open | won | lost
  amount REAL NOT NULL,
  source TEXT NOT NULL,           -- event | outbound | inbound | partner
  is_renewal INTEGER NOT NULL
);
CREATE TABLE subscriptions (
  sub_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(account_id),
  plan TEXT NOT NULL,
  mrr REAL NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT                   -- NULL while active
);
CREATE TABLE usage_daily (
  account_id INTEGER NOT NULL REFERENCES accounts(account_id),
  day TEXT NOT NULL,
  active_users INTEGER NOT NULL,
  queries INTEGER NOT NULL,
  PRIMARY KEY (account_id, day)
);
CREATE TABLE support_tickets (
  ticket_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(account_id),
  opened_at TEXT NOT NULL,        -- YYYY-MM-DD HH:MM:SS
  resolved_at TEXT,               -- NULL while open
  priority TEXT NOT NULL          -- P1 | P2 | P3
);
CREATE INDEX idx_deals_account ON deals(account_id);
CREATE INDEX idx_subs_account ON subscriptions(account_id);
CREATE INDEX idx_regs_event ON event_registrations(event_id);
CREATE INDEX idx_tickets_account ON support_tickets(account_id);
"""

EVENT_NAMES = [
    ("Data Summit 2025", date(2025, 3, 12), "conference"),
    ("Spring Webinar Series 2025", date(2025, 4, 22), "webinar"),
    ("Context Conf 2025", date(2025, 6, 18), "conference"),
    ("Governance Roadshow Mumbai", date(2025, 8, 5), "roadshow"),
    ("Agents in Production Webinar", date(2025, 9, 16), "webinar"),
    ("Data Summit Fall 2025", date(2025, 10, 21), "conference"),
    ("Winter Webinar 2025", date(2025, 12, 9), "webinar"),
    ("Analytics Leaders Roadshow", date(2026, 1, 28), "roadshow"),
    ("Context Conf 2026", date(2026, 3, 11), "conference"),
    ("Spring Webinar Series 2026", date(2026, 4, 14), "webinar"),
    ("Data Summit 2026", date(2026, 5, 20), "conference"),
    ("Governance Roadshow Bengaluru", date(2026, 6, 9), "roadshow"),
]

PLANS = {
    "SMB": [("Starter", 180.0), ("Team", 420.0)],
    "Mid-Market": [("Team", 900.0), ("Business", 2400.0)],
    "Enterprise": [("Business", 6500.0), ("Enterprise", 14000.0)],
    "Partner": [("Partner", 300.0)],
}
DEAL_AMOUNT = {
    "SMB": (3000, 9000),
    "Mid-Market": (15000, 45000),
    "Enterprise": (80000, 260000),
    "Partner": (4000, 12000),
}
CYCLE_DAYS = {
    "SMB": (10, 45),
    "Mid-Market": (30, 90),
    "Enterprise": (75, 210),
    "Partner": (20, 60),
}


def _d(x: date) -> str:
    return x.isoformat()


def build(db_path: str | Path, seed: int = SEED) -> Path:
    """Create (or replace) the demo warehouse at db_path and return the path."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    rng = random.Random(seed)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)

    # accounts
    accounts = []
    for account_id in range(1, 401):
        created = DATA_START - timedelta(days=rng.randint(0, 200)) + timedelta(days=rng.randint(0, 540 + 200))
        created = min(created, DATA_END - timedelta(days=5))
        if created >= PARTNER_INTRODUCED and rng.random() < 0.18:
            segment = "Partner"
        else:
            segment = rng.choices(["SMB", "Mid-Market", "Enterprise"], weights=[55, 30, 15])[0]
        region = rng.choice(["NA", "EMEA", "APAC", "LATAM"])
        is_test = 1 if rng.random() < 0.04 else 0
        accounts.append(
            (
                account_id,
                f"Account {account_id:03d}",
                segment,
                region,
                _d(created),
                is_test,
            )
        )
    conn.executemany("INSERT INTO accounts VALUES (?,?,?,?,?,?)", accounts)
    acct = {a[0]: a for a in accounts}

    # contacts
    contacts = []
    cid = 0
    for a in accounts:
        for _ in range(rng.randint(2, 6)):
            cid += 1
            contacts.append((cid, a[0], f"user{cid}@account{a[0]:03d}.example", a[4]))
    conn.executemany("INSERT INTO contacts VALUES (?,?,?,?)", contacts)
    by_account: dict[int, list[int]] = {}
    for c in contacts:
        by_account.setdefault(c[1], []).append(c[0])

    # events and registrations
    conn.executemany(
        "INSERT INTO events VALUES (?,?,?,?)",
        [(i + 1, n, _d(d), k) for i, (n, d, k) in enumerate(EVENT_NAMES)],
    )
    regs = []
    rid = 0
    event_accounts: dict[int, list[int]] = {}
    for i, (_, ev_date, _) in enumerate(EVENT_NAMES):
        eid = i + 1
        eligible = [a for a in accounts if date.fromisoformat(a[4]) <= ev_date + timedelta(days=30)]
        chosen = rng.sample(eligible, k=min(len(eligible), rng.randint(35, 70)))
        event_accounts[eid] = [a[0] for a in chosen]
        for a in chosen:
            n_contacts = min(len(by_account[a[0]]), rng.randint(1, 4))
            for contact in rng.sample(by_account[a[0]], n_contacts):
                rid += 1
                status = rng.choices(["attended", "no_show", "cancelled"], weights=[58, 30, 12])[0]
                regs.append(
                    (
                        rid,
                        eid,
                        contact,
                        _d(ev_date - timedelta(days=rng.randint(3, 40))),
                        status,
                    )
                )
    conn.executemany("INSERT INTO event_registrations VALUES (?,?,?,?,?)", regs)

    # subscriptions
    subs = []
    sid = 0
    for a in accounts:
        created = date.fromisoformat(a[4])
        n_subs = rng.choices([0, 1, 2], weights=[20, 62, 18])[0]
        start = created + timedelta(days=rng.randint(0, 60))
        for _ in range(n_subs):
            if start > DATA_END:
                break
            sid += 1
            plan, base = rng.choice(PLANS[a[2]])
            mrr = round(base * rng.uniform(0.8, 1.35), 2)
            ended = None
            if rng.random() < 0.32:
                end = start + timedelta(days=rng.randint(40, 330))
                if end <= DATA_END:
                    ended = _d(end)
            subs.append((sid, a[0], plan, mrr, _d(start), ended))
            if ended:
                start = date.fromisoformat(ended) + timedelta(days=rng.randint(-10, 20))
            else:
                break
    conn.executemany("INSERT INTO subscriptions VALUES (?,?,?,?,?,?)", subs)

    # deals
    deals = []
    did = 0
    attended_by_account: dict[int, dict[int, date]] = {}
    contact_account = {c[0]: c[1] for c in contacts}
    event_date = {i + 1: d for i, (_, d, _) in enumerate(EVENT_NAMES)}
    for r in regs:
        if r[4] == "attended":
            attended_by_account.setdefault(contact_account[r[2]], {})[r[1]] = event_date[r[1]]
    for a in accounts:
        created = date.fromisoformat(a[4])
        seg = a[2]
        n_deals = rng.choices([0, 1, 2, 3], weights=[18, 42, 28, 12])[0]
        # event-sourced deals: some attending accounts open a deal shortly after the event
        attended_events = attended_by_account.get(a[0], {})
        extra = []
        for _eid, ed in attended_events.items():
            if rng.random() < 0.35:
                extra.append((ed + timedelta(days=rng.randint(1, 80)), "event"))
        # a few deals created BEFORE the event (should not count as event pipeline)
        for _eid, ed in attended_events.items():
            if rng.random() < 0.12:
                extra.append((ed - timedelta(days=rng.randint(5, 60)), "outbound"))
        plain = [
            (
                created + timedelta(days=rng.randint(0, 240)),
                rng.choice(["outbound", "inbound", "partner"]),
            )
            for _ in range(n_deals)
        ]
        for d_created, source in plain + extra:
            if d_created > DATA_END or d_created < DATA_START - timedelta(days=60):
                continue
            did += 1
            lo, hi = DEAL_AMOUNT[seg]
            amount = round(rng.uniform(lo, hi), 2)
            cyc_lo, cyc_hi = CYCLE_DAYS[seg]
            close = d_created + timedelta(days=rng.randint(cyc_lo, cyc_hi))
            is_renewal = 1 if rng.random() < 0.2 else 0
            if close > DATA_END:
                stage, closed = "open", None
            else:
                win_p = 0.78 if is_renewal else 0.34
                stage = "won" if rng.random() < win_p else "lost"
                closed = _d(close)
            deals.append((did, a[0], _d(d_created), closed, stage, amount, source, is_renewal))
    conn.executemany("INSERT INTO deals VALUES (?,?,?,?,?,?,?,?)", deals)

    # usage, last USAGE_WINDOW_DAYS days, for accounts with a subscription active at DATA_END
    active_accounts = {
        s[1] for s in subs if s[5] is None or date.fromisoformat(s[5]) > DATA_END - timedelta(days=USAGE_WINDOW_DAYS)
    }
    usage = []
    for account_id in sorted(active_accounts):
        base_users = rng.randint(1, 40)
        dormant_from = None
        if rng.random() < 0.15:
            dormant_from = DATA_END - timedelta(days=rng.randint(5, 100))
        for k in range(USAGE_WINDOW_DAYS):
            day = DATA_END - timedelta(days=k)
            if day < date.fromisoformat(acct[account_id][4]):
                continue
            if dormant_from and day >= dormant_from:
                continue
            if day.weekday() >= 5 and rng.random() < 0.7:
                continue
            users = max(0, int(rng.gauss(base_users * 0.6, base_users * 0.2)))
            queries = users * rng.randint(0, 12)
            usage.append((account_id, _d(day), users, queries))
    conn.executemany("INSERT INTO usage_daily VALUES (?,?,?,?)", usage)

    # tickets
    tickets = []
    for tid in range(1, 701):
        a = rng.choice(accounts)
        opened = datetime.combine(
            DATA_START + timedelta(days=rng.randint(0, (DATA_END - DATA_START).days)),
            datetime.min.time(),
        ) + timedelta(hours=rng.randint(0, 23), minutes=rng.randint(0, 59))
        priority = rng.choices(["P1", "P2", "P3"], weights=[15, 35, 50])[0]
        scale = {"P1": 6, "P2": 20, "P3": 60}[priority]
        resolved = opened + timedelta(hours=rng.expovariate(1 / scale))
        resolved_s = (
            resolved.strftime("%Y-%m-%d %H:%M:%S") if resolved <= datetime.combine(DATA_END, datetime.max.time()) else None
        )
        tickets.append((tid, a[0], opened.strftime("%Y-%m-%d %H:%M:%S"), resolved_s, priority))
    conn.executemany("INSERT INTO support_tickets VALUES (?,?,?,?,?)", tickets)

    conn.commit()
    conn.close()
    return db_path


if __name__ == "__main__":  # pragma: no cover
    import sys

    out = build(sys.argv[1] if len(sys.argv) > 1 else "warehouse.db")
    print(f"built {out}")
