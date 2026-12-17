# AI Finance

A personal-finance web app: expense tracking, budgets, investments, goals, reports,
unusual-transaction detection and an AI assistant. Flask + SQLite backend, single-page HTML frontend.

## Run it

**Easiest**
- Windows: double-click `run.bat`
- Mac / Linux: `./run.sh`

**Manually**
```
python -m venv venv
venv\Scripts\activate          # Windows   (Mac/Linux: source venv/bin/activate)
pip install -r requirements.txt
python app.py
```
Open **http://localhost:5000**, click *Get Started*, create an account, then go to
**Settings → Load sample data** to see everything filled in.

Use the sidebar to add transactions, set monthly budgets, track investments, and create
savings goals. The dashboard, reports, and assistant update from your saved data.

> Charts load Chart.js from a CDN, so the first page view needs an internet connection.

## Synthetic labeled benchmark
`data/synthetic_transactions.csv` contains 172 labeled demo transactions. It is generated
for this project and is not real customer data or an external benchmark. Evaluate the
app's unusual-transaction rule with:
```
python evaluate_dataset.py
```
The resulting metrics describe only this constructed demo dataset; they should not be
interpreted as real-world fraud-detection performance.

## AI Assistant with Claude (optional)
1. Copy `_.env.example` to `.env`
2. Put your key in `ANTHROPIC_API_KEY=...`
3. Restart `python app.py`

Without a key the assistant still works, using built-in rules over your own data.

## Files
| File | Purpose |
|---|---|
| `app.py` | Flask backend + REST API + serves `index.html` |
| `index.html` | Frontend (landing page + dashboard app) |
| `requirements.txt` | Python dependencies |
| `data/synthetic_transactions.csv` | Labeled synthetic benchmark transactions |
| `evaluate_dataset.py` | Evaluates the unusual-transaction rule on the benchmark |
| `finance_rules.py` | Shared transaction anomaly rule |
| `.env.example` | Settings template |
| `finance.db` | SQLite database, created automatically on first run |
| `Procfile` | For deploying to Render / Railway / Heroku |

## Deploying online
Push the folder to GitHub, create a web service on Render/Railway, use
`pip install -r requirements.txt` as the build command and the `Procfile` command to start.
Set `ANTHROPIC_API_KEY` in the host's environment settings. Note: SQLite needs a persistent
disk on those hosts, otherwise data resets on every deploy (set `DB_PATH` to the disk's path).
