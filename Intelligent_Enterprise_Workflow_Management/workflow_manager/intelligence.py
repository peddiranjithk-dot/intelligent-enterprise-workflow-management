"""Rule-based "intelligence" for FlowDesk.

Everything here is plain Python with no external dependencies, so the logic is
easy to read, test and tune. It provides three things:

1. analyze()      - score a request and derive a priority with human-readable reasons
2. build_route()  - decide which approval stages a request must pass through
3. SLA_HOURS      - how long each priority level is allowed to stay pending
"""
import re

CATEGORIES = ["Leave", "Purchase", "IT Support", "Access", "Other"]

# Base urgency contributed by the type of request.
CATEGORY_WEIGHT = {
    "Leave": 10,
    "Purchase": 15,
    "IT Support": 20,
    "Access": 20,
    "Other": 10,
}

# Words that signal urgency or risk when found in the title/description.
KEYWORDS = {
    "breach": 35,
    "outage": 30,
    "emergency": 30,
    "critical": 30,
    "urgent": 25,
    "asap": 25,
    "security": 25,
    "immediately": 20,
    "down": 20,
    "production": 15,
    "blocked": 15,
    "deadline": 15,
    "client": 10,
}
KEYWORD_CAP = 60

# (minimum amount, extra points) - checked from highest to lowest.
AMOUNT_TIERS = [(100000, 25), (50000, 15), (10000, 8)]

# (minimum score, priority) - checked from highest to lowest.
PRIORITY_BANDS = [(70, "Critical"), (45, "High"), (25, "Medium"), (0, "Low")]

# Hours a request may stay pending before it is flagged overdue.
SLA_HOURS = {"Critical": 4, "High": 24, "Medium": 72, "Low": 120}

# Requests at or above this amount, or marked Critical, also need admin sign-off.
ADMIN_THRESHOLD = 50000


def analyze(title, description, category, amount):
    """Return (score, priority, reasons) for a request."""
    text = f"{title} {description}".lower()
    words = set(re.findall(r"[a-z]+", text))
    score = CATEGORY_WEIGHT.get(category, 10)
    reasons = [f"Category {category} (+{score})"]

    keyword_points = 0
    for word, points in KEYWORDS.items():
        if word in words:
            keyword_points += points
            reasons.append(f'Keyword "{word}" (+{points})')
    if keyword_points > KEYWORD_CAP:
        reasons.append(f"Keyword points capped at {KEYWORD_CAP}")
        keyword_points = KEYWORD_CAP
    score += keyword_points

    for minimum, points in AMOUNT_TIERS:
        if amount >= minimum:
            score += points
            reasons.append(f"Amount >= {minimum:,} (+{points})")
            break

    score = min(score, 100)
    priority = next(name for floor, name in PRIORITY_BANDS if score >= floor)
    return score, priority, reasons


def build_route(requester_role, amount, priority):
    """Return the ordered list of approver roles a request must pass through.

    An empty list means the request is auto-approved (admins approving their
    own routine requests).
    """
    needs_admin = amount >= ADMIN_THRESHOLD or priority == "Critical"
    if requester_role == "admin":
        return []
    if requester_role == "manager":
        return ["admin"]
    return ["manager", "admin"] if needs_admin else ["manager"]
