"""Count verified notice usage once per question and settle monthly retention.

The audit stream answers "what did an operator do"; this ledger answers "which
public notices were actually relied on by a verified answer".

Decision points are recorded here so the retention outcome stays explainable:

* The counting unit is the question (shelf + normalized query).  Rereading,
  retrying and re-verifying the same question under a newer permission epoch
  never adds usage, so a single hot question cannot inflate a notice.
* A verified answer that cites several documents gives **each cited document
  one use**, not just the first one.  Every cited notice was part of the
  answer's basis; giving only the first slot the use would systematically
  starve supporting notices and withdraw them at month end.
* Usage is stored against the exact document revision.  A correction leaves the
  historical rows on the old revision and a new verification lands only on the
  new revision.
* Neither a stale proof nor a reader without current permission reaches the
  counting step; both stop before any row is written.
"""
from collections import Counter
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import index, releases


RETAIN_LIMIT = 12
PROOF = re.compile(r"[0-9a-f]{64}\Z")
CITATION_POLICY = "each_cited_document_once"
QUESTION_UNIT = "shelf-query"


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS usage_questions (
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        question TEXT NOT NULL, actor TEXT NOT NULL, channel TEXT NOT NULL,
        query TEXT NOT NULL, first_clock INTEGER NOT NULL,
        PRIMARY KEY(shelf, question)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS notice_usage (
        shelf TEXT NOT NULL, question TEXT NOT NULL,
        document TEXT NOT NULL, digest TEXT NOT NULL, notice INTEGER NOT NULL,
        edition TEXT NOT NULL, epoch INTEGER NOT NULL, clock INTEGER NOT NULL,
        PRIMARY KEY(shelf, question, document, digest),
        FOREIGN KEY(shelf, question) REFERENCES usage_questions(shelf, question),
        FOREIGN KEY(shelf, document, digest) REFERENCES document_revisions(shelf, document, digest)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS usage_by_notice ON notice_usage(shelf, document, digest)")
    db.execute("""CREATE TABLE IF NOT EXISTS notice_retention (
        shelf TEXT NOT NULL REFERENCES live_shelf(id),
        document TEXT NOT NULL, digest TEXT NOT NULL, notice INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('retained','withdrawn')),
        usage INTEGER NOT NULL, rank INTEGER, decided_at INTEGER NOT NULL,
        PRIMARY KEY(shelf, document, digest),
        FOREIGN KEY(shelf, document, digest) REFERENCES document_revisions(shelf, document, digest)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS retention_state (
        shelf TEXT PRIMARY KEY REFERENCES live_shelf(id),
        since INTEGER NOT NULL, applied_at INTEGER NOT NULL, runs INTEGER NOT NULL,
        keep_limit INTEGER NOT NULL
    )""")


def policy():
    return {"question_unit": QUESTION_UNIT, "citations": CITATION_POLICY,
            "retain_limit": RETAIN_LIMIT}


def question_id(request):
    """Stable identity of one question: the shelf and the normalized query."""
    return payload_hash({"shelf": request["shelf"], "query": request["query"]})


def record(db, raw):
    """Verify a supplied answer proof and count each cited notice exactly once."""
    releases.fields(raw, ("shelf", "actor", "channel", "query", "proof"))
    request = index.normalize({key: value for key, value in raw.items() if key != "proof"})
    shelf = releases.head(db, request["shelf"])
    # index.answer re-checks the reader's current permission, so a revoked or
    # expired reader cannot reach the counting step.
    current = index.answer(db, request)
    proof = releases.text(raw["proof"], 64)
    if not PROOF.fullmatch(proof):
        raise ValueError("Proof digest must use 64 lower-case hexadecimal characters")
    if proof != current["proof"]:
        raise ServiceError(409, "proof_stale", "The answer proof no longer matches current evidence")
    question = question_id(request)
    if not current["decision"]["issuable"]:
        return {"status": "not_issuable", "question": question, "edition": current["edition"],
                "proof": current["proof"], "counted": [], "duplicates": [], "policy": policy()}
    db.execute("""INSERT OR IGNORE INTO usage_questions VALUES(?,?,?,?,?,?)""",
               (shelf["id"], question, request["actor"], request["channel"],
                encode(request["query"]), current["clock"]))
    counted, duplicates = [], []
    for citation in current["citations"]:
        document, revision = citation["document"], citation["revision"]
        row = db.execute("""SELECT record, scope FROM document_revisions
                            WHERE shelf=? AND document=? AND digest=?""",
                         (shelf["id"], document, revision)).fetchone()
        if row is None:
            raise RuntimeError("A cited revision must exist in the shelf")
        notice = json.loads(row["record"])["notice_number"]
        existing = db.execute("""SELECT 1 FROM notice_usage
                                 WHERE shelf=? AND question=? AND document=? AND digest=?""",
                              (shelf["id"], question, document, revision)).fetchone()
        item = {"document": document, "revision": revision, "notice": notice,
                "scope": row["scope"]}
        if existing:
            duplicates.append(item)  # A retry of the same question never adds usage.
            continue
        db.execute("""INSERT INTO notice_usage VALUES(?,?,?,?,?,?,?,?)""",
                   (shelf["id"], question, document, revision, notice,
                    current["edition"], current["profile_epoch"], current["clock"]))
        counted.append(item)
    status = "already_counted" if counted == [] else ("partly_counted" if duplicates else "counted")
    return {"status": status, "question": question, "edition": current["edition"],
            "proof": current["proof"], "counted": counted, "duplicates": duplicates,
            "policy": policy()}


def _usage_counts(db, shelf, since):
    counts = Counter()
    for row in db.execute("""SELECT document, digest, COUNT(*) AS total FROM notice_usage
                             WHERE shelf=? AND clock > ? AND clock <= ?
                             GROUP BY document, digest""",
                          (shelf["id"], since, shelf["clock"])):
        counts[(row["document"], row["digest"])] = row["total"]
    return counts


def _candidates(db, shelf, since):
    counts = _usage_counts(db, shelf, since)
    withdrawn = {(row["document"], row["digest"]) for row in db.execute(
        "SELECT document, digest FROM notice_retention WHERE shelf=? AND status='withdrawn'",
        (shelf["id"],))}
    candidates = []
    if shelf["active"] is None:
        return candidates
    for row in db.execute("""SELECT c.document, c.digest, d.record FROM edition_contents c
                             JOIN document_revisions d
                             ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
                             WHERE c.shelf=? AND c.edition=? AND d.scope='published'""",
                          (shelf["id"], shelf["active"])):
        if (row["document"], row["digest"]) in withdrawn:
            continue  # Once withdrawn, a revision stays out; only a newer one returns.
        payload = json.loads(row["record"])
        candidates.append({"document": row["document"], "revision": row["digest"],
                           "notice": payload["notice_number"],
                           "usage": counts.get((row["document"], row["digest"]), 0)})
    # Verified usage first, then the newest notice, then a stable tie-break.
    candidates.sort(key=lambda item: (-item["usage"], -item["notice"],
                                      item["document"], item["revision"]))
    return candidates


def _withdrawn_rows(db, shelf):
    return [dict(row) for row in db.execute(
        """SELECT document, digest, notice, status, usage, rank, decided_at
           FROM notice_retention WHERE shelf=? AND status='withdrawn'
           ORDER BY rank, notice DESC, document, digest""", (shelf["id"],))]


def _retained_rows(db, shelf, decided_at):
    return [dict(row) for row in db.execute(
        """SELECT document, digest, notice, status, usage, rank, decided_at
           FROM notice_retention WHERE shelf=? AND status='retained' AND decided_at=?
           ORDER BY rank, document, digest""", (shelf["id"], decided_at))]


def settle(db, raw):
    """Month-end retention: keep the top public notices and withdraw the rest."""
    releases.fields(raw, ("shelf",), ("limit",))
    shelf = releases.head(db, raw["shelf"])
    limit = releases.integer(raw.get("limit", RETAIN_LIMIT), 1, 256)
    state = db.execute("SELECT * FROM retention_state WHERE shelf=?", (shelf["id"],)).fetchone()
    if state is not None and state["applied_at"] == shelf["clock"]:
        # One settlement per business clock.  Report the decision already made
        # rather than recompute it from a now-empty usage window.
        return {"shelf": shelf["id"], "clock": shelf["clock"], "limit": state["keep_limit"],
                "since": state["since"], "retained": _retained_rows(db, shelf, shelf["clock"]),
                "withdrawn": _withdrawn_rows(db, shelf), "replayed": True, "policy": policy()}
    since = state["since"] if state else -1
    retained = []
    for rank, item in enumerate(_candidates(db, shelf, since), 1):
        status = "retained" if rank <= limit else "withdrawn"
        if status == "retained":
            retained.append(item | {"status": status, "rank": rank})
        db.execute("""INSERT INTO notice_retention VALUES(?,?,?,?,?,?,?,?)
                      ON CONFLICT(shelf, document, digest) DO UPDATE SET
                      status=excluded.status, usage=excluded.usage,
                      rank=excluded.rank, decided_at=excluded.decided_at""",
                   (shelf["id"], item["document"], item["revision"], item["notice"], status,
                    item["usage"], rank, shelf["clock"]))
    db.execute("""INSERT INTO retention_state VALUES(?,?,?,?,1)
                  ON CONFLICT(shelf) DO UPDATE SET
                  since=excluded.since, applied_at=excluded.applied_at, runs=runs+1,
                  keep_limit=excluded.keep_limit""",
               (shelf["id"], shelf["clock"], shelf["clock"], limit))
    return {"shelf": shelf["id"], "clock": shelf["clock"], "limit": limit, "since": since,
            "retained": retained, "withdrawn": _withdrawn_rows(db, shelf),
            "replayed": False, "policy": policy()}


def inspect(db, raw):
    """Audit usage by question and by current notice, plus the retention decision."""
    releases.fields(raw, ("shelf",), ("limit",))
    shelf = releases.head(db, raw["shelf"])
    limit = releases.integer(raw.get("limit", 100), 1, 1000)
    active = {(row["document"], row["digest"]) for row in db.execute(
        "SELECT document, digest FROM edition_contents WHERE shelf=? AND edition=?",
        (shelf["id"], shelf["active"]))} if shelf["active"] is not None else set()
    decisions_rows = []
    for row in db.execute("""SELECT * FROM notice_retention WHERE shelf=?
                             ORDER BY COALESCE(rank, 999999), document, digest LIMIT ?""",
                          (shelf["id"], limit)):
        item = dict(row)
        item["current"] = (item["document"], item["digest"]) in active
        decisions_rows.append(item)
    state = db.execute("SELECT * FROM retention_state WHERE shelf=?", (shelf["id"],)).fetchone()
    return {"shelf": shelf["id"], "questions": _questions(db, shelf, limit),
            "notices": _notices(db, shelf, limit),
            "decisions": decisions_rows,
            "retention": dict(state) if state else None, "policy": policy()}


def _questions(db, shelf, limit):
    questions = []
    for row in db.execute("""SELECT * FROM usage_questions WHERE shelf=?
                             ORDER BY first_clock, question LIMIT ?""",
                          (shelf["id"], limit)):
        notices = [dict(item) for item in db.execute(
            """SELECT document, digest, notice, edition, epoch, clock
               FROM notice_usage WHERE shelf=? AND question=?
               ORDER BY document, digest""", (shelf["id"], row["question"]))]
        questions.append({"question": row["question"], "actor": row["actor"],
                          "channel": row["channel"], "query": json.loads(row["query"]),
                          "first_clock": row["first_clock"], "notices": notices})
    return questions


def _notices(db, shelf, limit):
    """Aggregate verified usage per notice revision, with its retention status."""
    return [dict(row) for row in db.execute(
        """SELECT u.document, u.digest, u.notice, COUNT(*) AS usage,
                  r.status AS retention, r.rank
           FROM notice_usage u
           LEFT JOIN notice_retention r
           ON r.shelf=u.shelf AND r.document=u.document AND r.digest=u.digest
           WHERE u.shelf=?
           GROUP BY u.document, u.digest, u.notice, r.status, r.rank
           ORDER BY usage DESC, u.document, u.digest LIMIT ?""",
        (shelf["id"], limit))]
