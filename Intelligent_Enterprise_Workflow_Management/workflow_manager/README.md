# FlowDesk - Intelligent Enterprise Workflow Management

A compact web application where employees submit requests (leave, purchases, IT support, access) and the system
**automatically prioritises, routes and tracks them** through the right approvals.

Built with **Python, Flask and SQLite**. No build step, no external services.

## What makes it "intelligent"

| Feature | How it works |
|---|---|
| **Auto-priority scoring** | Each request gets a 0-100 score from its category, urgency/risk keywords (e.g. *urgent*, *outage*, *security*) and amount. The score maps to Low / Medium / High / Critical. |
| **Dynamic approval routing** | Normal requests go to a manager. Amounts of 50,000 or more, or Critical requests, are escalated to an admin as a second stage. Manager requests go straight to an admin. Admin requests are auto-approved. |
| **Workload-balanced assignment** | The approver is the person in the required role from the **same department** with the **fewest pending items**. |
| **SLA tracking** | Critical 4h, High 24h, Medium 72h, Low 120h. Pending requests past their deadline are flagged overdue. |
| **Live routing preview** | The new-request form shows the predicted priority, SLA and approval route as you type. |
| **Analytics** | Managers and admins see totals, overdue count, SLA-met %, average resolution time and breakdowns by priority, category and status. |
| **Audit trail** | Every submission, assignment, approval, rejection, cancellation and comment is logged. |

All the rules live in `intelligence.py` and are easy to tune (keyword weights, thresholds, SLA hours).

## Quick start

```bash
cd workflow_manager
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000

The database (`workflow.db`) and demo data are created automatically on first run. Delete the file to reset.

### Demo accounts

| Role | Email | Password |
|---|---|---|
| Admin | admin@example.com | admin123 |
| Manager (Engineering) | manager.eng@example.com | manager123 |
| Manager (Sales) | manager.sales@example.com | manager123 |
| Employee (Engineering) | employee1@example.com | employee123 |
| Employee (Sales) | employee2@example.com | employee123 |

New users who register become **employees**; an admin can change roles and departments under **Users**.

## Try this flow

1. Sign in as **employee1** and create a request, e.g. title *"Server down"*, category *Access*, description *"urgent production outage"*. Watch the preview turn Critical.
2. Submit it. It is routed to the Engineering manager, then (being Critical) to an admin.
3. Sign in as **manager.eng** and approve it from the dashboard queue.
4. Sign in as **admin** and give the final approval. View the full activity timeline on the request page.

## Project structure

```
workflow_manager/
├── app.py                 # Flask app: routes, DB, workflow engine
├── intelligence.py        # Scoring, priority, SLA and routing rules
├── requirements.txt
├── templates/             # Jinja2 pages
├── static/style.css
└── tests/test_app.py      # Unit + workflow tests
```

## Tests

```bash
python -m unittest discover -s tests -v
```

## Configuration

| Environment variable | Purpose | Default |
|---|---|---|
| `SECRET_KEY` | Session signing key. **Set this in any real deployment.** | dev value |
| `WORKFLOW_DB` | Path to the SQLite file | `./workflow.db` |
| `FLASK_DEBUG` | Set to `1` for debug mode | off |

## Security notes

Passwords are hashed (Werkzeug), all POST forms carry CSRF tokens, queries are parameterised, templates auto-escape
output, and role checks are enforced server-side. For production, run behind a WSGI server (e.g. `gunicorn app:app`)
with HTTPS and a strong `SECRET_KEY`.

## Ideas for extending

Email/Slack notifications, file attachments, delegation when an approver is on leave, configurable workflows per
category, a REST API with tokens, or swapping SQLite for PostgreSQL.
