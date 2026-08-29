# Smart Deal Analyser

Smart Deal Analyser is the existing full-stack Deal Finder application. It searches product providers in priority order, normalizes and caches results, falls back to recent PostgreSQL data when live providers are unavailable, and supports Firebase-authenticated wishlist/history data while retaining guest access.

## Repository layout

- `frontend/smart-deal-finder/` — static HTML, CSS, and JavaScript frontend
- `backend/deal-finder-mvp-api/` — FastAPI API, provider adapters, PostgreSQL/Redis integration, and tests

## Local setup

Create `backend/deal-finder-mvp-api/.env` from `.env.example` and supply credentials locally. Never commit `.env` or Firebase Admin service-account files.

```powershell
Set-Location backend/deal-finder-mvp-api
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Serve the static frontend from `frontend/smart-deal-finder` on an HTTP localhost origin such as port 8080.

## Environment variables

- `RAPIDAPI_KEY`
- `SEARCHAPI_KEY`
- `EARNKARO_API_KEY`
- `DATABASE_URL`
- `REDIS_URL`
- `FIREBASE_CREDENTIALS` or `GOOGLE_APPLICATION_CREDENTIALS`
- `ENABLE_SCRAPER` (optional)
- `PORT` (set by the deployment platform)

Firebase Web SDK configuration in the frontend is public client configuration. Firebase Admin credentials are private deployment secrets.

## Validation

```powershell
Set-Location backend/deal-finder-mvp-api
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\python.exe -m pip check
.\venv\Scripts\python.exe -m compileall -q .
Set-Location ..\..\frontend\smart-deal-finder
node --check script.js
```

## Container and Northflank

The Docker build context must be `backend/deal-finder-mvp-api`, with `Dockerfile` inside that context:

```powershell
docker build -t smart-deal-analyser-api backend/deal-finder-mvp-api
```

The container binds to `0.0.0.0:$PORT`. Configure provider, database, Redis, EarnKaro, and Firebase Admin values through Northflank secrets; do not place them in GitHub or the Dockerfile. Add the final production frontend domain to Firebase Authentication Authorized Domains after that domain is known.
