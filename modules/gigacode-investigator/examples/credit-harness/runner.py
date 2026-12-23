"""Create two isolated synthetic applications and read the persisted outcomes."""

import json
import sqlite3
import sys
from contextlib import closing

from credit import decide_loan


def run(cases):
    with closing(sqlite3.connect(":memory:")) as db, db:
        db.execute("CREATE TABLE loan (id INTEGER PRIMARY KEY, amount INTEGER, status TEXT)")
        result = {"events": []}
        for label in ("normal", "boundary"):
            loan = cases[label]
            if set(loan) != {"amount"} or type(loan["amount"]) is not int or loan["amount"] <= 0:
                raise ValueError("Expected one positive integer amount")
            key = db.execute(
                "INSERT INTO loan(amount, status) VALUES (?, 'pending')", (loan["amount"],)
            ).lastrowid
            db.execute("UPDATE loan SET status=? WHERE id=?", (decide_loan(loan), key))
            amount, status = db.execute(
                "SELECT amount,status FROM loan WHERE id=?", (key,)
            ).fetchone()
            result[label] = status
            result["events"].append(
                dict(case=label, local_id=key, amount=amount, status=status, synthetic=True)
            )
        return result


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
