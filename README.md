# Polygon Migration Tool

A Django web app that copies a competitive-programming problem from
[Polygon](https://polygon.codeforces.com/) (Codeforces' problem-preparation
platform) into **your own** system:

```text
Polygon ──fetch──► Review in the UI ──► PostgreSQL (problem, tags, test rows)
                                   └──► Cloud storage (full test files)
```

| Component | Role in this app |
|-----------|------------------|
| **Polygon** | Where the problem is authored: statement, reference solution, tests. We read it through the signed Polygon API. |
| **PostgreSQL** | The app's database. Stores *structured data*: the `Problem` row (title, statement, limits, difficulty, tags, reference solution), sample tests, and one `ProblemTestCase` row per test (with a short preview). |
| **Redis** | A 30-minute cache of the fetched problem. Fetching costs 2 Polygon calls per test, so the later steps reuse the reviewed data instead of re-downloading it. If Redis is down the app still works, just slower. |
| **Cloud storage** | Stores the *full test files* a judge would read, one file per input and one per expected output. Azure Blob Storage and S3-compatible providers (AWS S3, Cloudflare R2, MinIO) are supported behind one interface. |

**Saving to the database vs uploading to storage.** The database holds
searchable records (metadata, plus the first 260 characters of each test as a
preview). Storage holds the complete, possibly large, test files that the
judge reads.

---

## 1. Prerequisites

| Tool | Version | Notes |
|------|---------|-------|
| Python | 3.10 – 3.13 | `python --version` |
| PostgreSQL | 13+ | Local install or Docker |
| Redis | 6+ | Optional but recommended (Docker, Memurai on Windows, or WSL) |
| Git | any | |
| Docker | optional | The easiest way to run PostgreSQL and Redis |
| g++ | optional | Only to compile *custom* checkers |

Node.js is **not** needed: the UI is server-rendered by Django.

## 2. Installation

```bash
git clone https://github.com/anjali-2201/plygon-migration-assignment.git
cd plygon-migration-assignment      # repository root = the folder that contains manage.py

python -m venv venv
# Windows (PowerShell):  venv\Scripts\Activate.ps1
# Windows (cmd):         venv\Scripts\activate.bat
# macOS / Linux:         source venv/bin/activate

pip install -r requirements.txt
pip install -r requirements-dev.txt   # optional: needed for the S3 test
```

## 3. Start PostgreSQL and Redis

With Docker:

```bash
docker run --name polygon-postgres -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=polygon_migration -p 5432:5432 -d postgres:16
docker run --name polygon-redis -p 6379:6379 -d redis:7
```

Without Docker, create the database yourself:

```sql
-- psql -U postgres
CREATE DATABASE polygon_migration;
```

## 4. Environment setup

```bash
# Windows: copy .env.example .env      macOS/Linux: cp .env.example .env
```

Open `.env` and fill in the values marked **[YOU]**:

| Variable | What to put | Where to get it |
|----------|-------------|-----------------|
| `SECRET_KEY` | any long random string | `python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"` |
| `DB_PASSWORD` (and `DB_USER`/`DB_NAME` if different) | your PostgreSQL credentials | your local Postgres setup |
| `POLYGON_API_KEY`, `POLYGON_API_SECRET` | your Polygon API key pair | Polygon → Settings → API Keys → Create |
| `STORAGE_PROVIDER` | `azure` (or `s3` / `r2` / `minio`) | your choice |
| `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_CONTAINER_NAME` | for Azure | Azure Portal → Storage account → Access keys |
| `S3_*` | for S3/R2/MinIO | your provider's console |

Everything else has working defaults. `.env` is in `.gitignore`; never commit it.

## 5. Database setup

```bash
python manage.py migrate
python manage.py createsuperuser     # log in with this email + password
```

`createsuperuser` asks for email, first/last name, username, contact number,
college, graduation year and gender (the project's custom user model). Any
values work.

## 6. Running the application

```bash
python manage.py runserver
```

Open <http://localhost:8000/>. You will be redirected to the staff login
page. Sign in with your superuser **email** and password.

At the top of the page, a status bar shows whether PostgreSQL, Redis, Polygon
credentials and storage are configured. The same information is available as
JSON at <http://localhost:8000/health/>, which never shows secret values.
The admin panel is at <http://localhost:8000/admin/>.

Run the tests:

```bash
python manage.py test problems
```

## 7. Polygon setup

1. Create an account at <https://polygon.codeforces.com/>.
2. **New problem**: give it a short name.
3. **General info**: set the time and memory limits. **Statement**: fill in
   name, legend, input format, output format (and notes if needed).
4. **Solution files**: add a correct solution and mark it **Main correct** (tag `MA`).
5. **Tests**: add at least **3 tests marked "Use in statements"** (samples)
   and **at least 10 more** regular tests (manual or generated). Click
   **Commit changes**.
6. Optionally **Package → Create package** (standard). If there is a built
   package, the app shows the statement exactly as Polygon renders it.
   Otherwise it falls back to the statements API and shows raw LaTeX.
7. **Settings (top-right) → API Keys → Create**, then copy the key and secret
   into `.env`.
8. The **problem ID** is the number in the "ID" column of your Polygon problem
   list. Enter it in step 1 of the app.

## 8. Storage setup

Provider code lives in `problems/storage/`:

```text
Migration service (problems/services.py)
        │  uses only
        ▼
TestCaseStorage interface (problems/storage/base.py)
        ├── AzureBlobStorage  (azure_blob.py)  STORAGE_PROVIDER=azure
        ├── S3Storage         (s3.py)          STORAGE_PROVIDER=s3 | r2 | minio
        └── LocalStorage      (local.py)       STORAGE_PROVIDER=local  (dev/tests only)
```

To add a provider, implement `upload`, `list`, `read`, `delete`,
`check_connection` and `describe`, then register it in
`problems/storage/__init__.py`. The migration flow stays the same.

**Azure (default).**
1. Create a Storage account in the Azure Portal.
2. Go to *Data storage → Containers → + Container* and name it, e.g. `testcases`.
3. Go to *Security + networking → Access keys → Show → copy Connection string*.
4. Set `AZURE_STORAGE_CONNECTION_STRING` and `AZURE_CONTAINER_NAME` in `.env`.

**AWS S3 / Cloudflare R2 / MinIO.** Create a bucket and an access key with
read/write access to it. Set `STORAGE_PROVIDER` and `S3_BUCKET_NAME`,
`S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION`, plus
`S3_ENDPOINT_URL` for R2 or MinIO.

## 9. Migration workflow

```text
Fetch → Review → Migrate Problem → Migrate Test Cases → Upload Test Cases → Verify Storage
```

1. **Fetch.** Enter the Polygon problem ID. The app calls `problem.info`,
   `problem.statements`, `problem.packages`/`problem.package`,
   `problem.solutions`/`viewSolution`, `problem.tests`, and
   `problem.testInput`/`testAnswer` for every test. The result is cached in Redis.
2. **Review.** Check the statement, input/output format, samples, every test
   (click **View** for the full content) and the reference solution. Badges
   show whether the problem has ≥ 3 samples and ≥ 10 regular tests.
3. **Migrate problem.** Choose a difficulty and at least 2 tags. This creates
   or updates the `Problem` row, links the `ProblemTag`s, stores the reference
   solution, and replaces `SampleTestCase` rows. Re-running it updates the
   same row: no duplicates, and the slug is kept unique.
4. **Migrate test cases.** Replaces the problem's `ProblemTestCase` rows (one
   per Polygon test, `order` = Polygon test number).
5. **Upload test cases.** Writes each test's full input and expected output
   to storage (overwriting existing files). The result counts uploaded and
   failed tests; nothing is reported as a success unless every file exists
   afterwards. Old files that no longer belong to the problem are removed
   only after a fully successful upload.
6. **Verify storage.** Lists the problem's folder *from the provider* and
   checks that every test has both files with the right sizes. You can also
   open any input/output pair downloaded from storage.

## 10. Storage structure

```text
test_cases/
  <problem_id>/      ← the problem's database ID (Problem.id), shown in the UI
    1                ← input of test 1
    1.a              ← expected output of test 1
    2
    2.a
    ...
    custom_checker   ← only if the problem uses a custom checker
```

`<n>` is the Polygon test number, with no zero-padding.

## 11. Troubleshooting

| Symptom | Fix |
|---------|-----|
| `could not connect to server` / `password authentication failed` on `migrate` | PostgreSQL is not running, or `DB_*` in `.env` is wrong. Check with `psql -h localhost -U postgres -d polygon_migration`. |
| `database "polygon_migration" does not exist` | `CREATE DATABASE polygon_migration;` |
| Status bar: **Redis ✗** | Start Redis (`docker start polygon-redis`). Without it the app works, but every step re-downloads from Polygon. |
| **Polygon authentication failed** | Wrong or old `POLYGON_API_KEY`/`POLYGON_API_SECRET`, or no spaces/quotes around them in `.env`. Restart `runserver` after editing `.env`. Also check that your computer clock is correct (signatures include the time). |
| **Problem not found on Polygon** | Wrong ID, or the API key's account has no access to the problem. |
| Fetch says *No built package found* | Not an error. Build a package on Polygon for nicer statement formatting. |
| *Could not fetch input/answer for test N* | The test generator or main solution fails on Polygon. Open **Tests** on Polygon and click *Preview tests*. |
| **Storage is not configured** | `STORAGE_PROVIDER` and its variables are missing. See section 8. |
| **Storage authentication failed** | The connection string or keys are wrong, or have been rotated. Copy them again from the console. |
| `container ... does not exist` / `Bucket ... does not exist` | Create the container/bucket, or fix `AZURE_CONTAINER_NAME`/`S3_BUCKET_NAME`. |
| **Upload incomplete** | The listed tests failed (network or permissions). Fix the cause and click Upload again. Files are overwritten, never duplicated. |
| `Error: That port is already in use.` | Another server uses port 8000. Run `python manage.py runserver 8001`. For Postgres/Redis port clashes, change `DB_PORT`/`REDIS_PORT` and the Docker `-p` mapping. |
| `No migrations to apply` but columns are missing / `relation does not exist` | Run `python manage.py migrate` again and check `python manage.py showmigrations`. If the DB was created by an old version, drop and recreate it. |
| Login says *You do not have staff access* | Use an account created with `createsuperuser`, or tick *staff status* in `/admin/`. |

Server logs are written to the console and `logs/project.log`. Secrets are
never logged.

## 12. Project structure

```text
<repository root>/
├── manage.py
├── requirements.txt / requirements-dev.txt
├── .env.example
├── PolygonMigration/        settings.py, urls.py
├── problems/
│   ├── polygon_api.py       signed Polygon API client + typed errors
│   ├── services.py          the migration flow (fetch, DB, storage, verify)
│   ├── cache.py             Redis cache of fetched problems
│   ├── storage/             TestCaseStorage interface + Azure / S3 / local providers
│   ├── models.py            Problem, ProblemTag, SampleTestCase, ProblemTestCase
│   ├── views.py             staff-only UI + /health/
│   ├── templates/problems/index.html
│   └── tests.py             unit + integration tests (fake Polygon, local/S3 storage)
├── users/                   email-login custom user model
└── contents/                Topic model (unchanged)
```
