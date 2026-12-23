def decide_loan(loan):
    if loan["amount"] >= 1000:
        return "declined"
    return "approved"
