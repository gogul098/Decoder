# Decoded

Live top-5 news in **Tech & AI, Indian Politics, World Politics, Terror & Security**. Each story is
decoded into the core idea, what changed, why, how, when, who it affects, the backstory built from
earlier news, and a readable narrative you can also **listen** to. The design is about 60% minimal paper
(calm background, serif reading type, hairline rules) and 40% neo-brutalism (ink outlines, small hard shadows
and colour on the cards, buttons, tags and folded corners). Opening a story flips the page over to a
colour-printed back before tossing it away.

```
 RSS (Google News) ──► ingester (cron in the workers, every 15 min)
                          │ writes today's top 5 to Redis + PUBLISH news:updates
                          ▼
                        Redis ◄──────────── queue + cache + shared model budgets
                          │ one subscription per API process
          ┌───────────────┼───────────────┐
        api #1          api #2          api #3     (behind nginx, least-busy routing)
          │  SSE  /api/stream             │  SSE  /api/decode/<id>/stream
          ▼                               ▼
     every open app: gets the top 5 instantly from Redis, then live pushes
     (phones never call RSS, and never talk to Redis directly)

 Open a story ─► queue ─► worker: earlier coverage ─► Groq (6 models, balanced) ─► Redis
                                   └─ PUBLISH decode:<id> progress: queued → finding → writing → ready
```

## Live news flow (SSE + Redis pub/sub)

- **Only the ingester touches RSS.** It runs inside the workers every `FEED_TTL_SECONDS`. A Redis lock
  makes sure only one worker ingests each category. It stores the ranked top 5 in Redis and publishes
  on `news:updates` only when the list changes.
- **The app opens one SSE stream at launch** (`/api/stream`). It immediately receives the current top 5
  for all four categories from Redis, then gets each new list the moment it's published. If you're
  looking at the list, a "New stories · show" pill appears instead of moving cards under your thumb.
- **Phones don't subscribe to Redis directly.** That would expose your database to the internet, and every
  phone would need its own Redis connection. Instead each API process keeps **one** Redis subscription
  and fans the messages out to all its connected phones. 10,000 open apps still means only a few Redis
  connections.
- **Decoding progress is live too** (`/api/decode/<id>/stream`). The app shows "Waiting for a free model →
  Read 6 earlier reports → Writing the story", then the result. Plain JSON endpoints remain as fallbacks.

## How it handles heavy traffic

- **Decode once, serve everyone.** When 1,000 people open the same story, only one Groq call happens
  (the job ID is the story ID). Everyone else gets the same live result. Results are cached for 24 h.
- **Queue + workers.** Requests never wait on Groq directly. To scale:
  `docker compose up -d --scale worker=6 --scale api=5`.
- **Multi-model balancer** (`backend/app/balancer.py`). Groq's limits are *per model*, so each model is its
  own lane with a requests-per-minute budget, counted atomically in Redis and shared by all workers.
  The best lane is picked by `weight × spare capacity × health ÷ in-flight`. On a 429 the lane cools down
  for Groq's `retry-after` and the job moves to the next model. Lanes also rest before Groq would refuse
  them, using the remaining-requests and remaining-tokens headers. Retired models are dropped automatically.
- **nginx** spreads traffic over the API replicas, keeps SSE streams unbuffered, and rate-limits abusive IPs.

Tested here with sample news and a stand-in LLM: 300 readers opening 20 stories at once over SSE →
exactly 20 model calls, all done in 1.2 s, spread over the 6 models by weight. An ingest published while
a phone was connected arrived on its stream immediately.

## 1. Run the backend on Render (free)

`render.yaml` sets up everything: one free web service (API + live streams + the queue worker in one
process) and one free Key Value (Redis).

1. Push this repo to your GitHub.
2. Go to dashboard.render.com, then **New → Blueprint**, and pick the repo.
3. When asked for `GROQ_API_KEYS`, paste your Groq key (several keys can be separated by commas).
4. Deploy. Your server is at `https://decoded-api.onrender.com` (or similar). Open `/api/health` to check it.

What to expect on the free plan:
- **It sleeps after 15 minutes without visitors.** Opening the app wakes it up in about a minute. The app
  shows "Waking server…", then loads the stories it already has and fetches fresh news right away.
- **No news is collected while it sleeps**, so the first list after a long break may be old. It's
  replaced automatically within a few seconds.
- **The free Redis can be wiped when Render restarts it.** Nothing important is lost: the news is
  fetched again and stories are decoded again on demand.
- It runs as a single process. The queue, workers, multi-model balancer and SSE fan-out all still work;
  they just share one small machine.

### Scaling up later

The same code runs the full high-traffic setup. Set `EMBEDDED_WORKER=0` and run separate workers, either
with Render paid services (a web service plus a background worker running `arq app.worker.WorkerSettings`)
or with Docker on any server:

```bash
cd backend && cp .env.example .env   # add GROQ_API_KEYS
docker compose up -d --build         # nginx + 3 API + 3 workers + Redis
```

## 2. Get the APK (no Android Studio needed)

1. Push this repo to GitHub.
2. Optional: Settings → Secrets and variables → Actions → **Variables** → `API_BASE` = your Render URL
   (e.g. `https://decoded-api.onrender.com`).
3. Actions tab → **Build APK** → Run workflow. In about 5 min the APK is under the run's artifacts and in
   the release named **latest**.
4. Install it on your phone (allow "install unknown apps"). If you skipped step 2, open ⚙ in the app and
   enter the server address.

## Updates: new APKs and server moves

**New app version.** Push changes under `app/` to `main`. GitHub Actions builds a new APK, numbers it
(`1.0.<build>`), and publishes it with `update.json` in the **latest** release. The server relays that
release at `/api/update` and `/api/apk`, so the repo can stay private: set `GITHUB_TOKEN` on Render to a
fine-grained token with read-only **Contents** access to this repo. The link to share the app is
`<your server>/api/apk`. Every installed app checks `/api/update` when it opens or comes back to the foreground (at most every 10 minutes). When a newer build
exists, it shows an **Update available** card with the first paragraph of your commit message as
"what's new". **Download update** fetches the APK, which you then open to install over the old app.
"Later" snoozes it for 12 hours. Settings also has **Check for updates**. To write the notes yourself,
run the workflow by hand (Actions → Build APK → Run workflow) and fill in "What's new".

**Server moved (new Render link).** Edit `config/app.json`, set `api_base` to the new address and push.
No APK rebuild is needed. Apps read this file on launch, and again whenever the server stays unreachable
for 20 seconds, then switch over and show "Switched to the new server". An address typed by hand in
Settings always wins; **Use default server** goes back to the published one.

## Signing

Android only installs an update over an existing app if both APKs are signed with the same key. The key
is never stored in this repo. The workflow reads it from four repository secrets
(Settings → Secrets and variables → Actions → **Secrets**): `KEYSTORE_B64` (the keystore file,
base64-encoded), `KEYSTORE_PASSWORD`, `KEY_ALIAS` and `KEY_PASSWORD`. Without them the build stops with
a clear message.

> **The first signing key leaked.** `app/android/app/decoded.keystore` and its password were committed
> in November 2026 (commit `159ff82`) and are still readable in this public repo's history. Anyone can
> sign an APK with that key that Android would install as an "update" to Decoded. The build now
> **refuses** to sign with that key (fingerprint `5E:D6:72:60:…:44:AF:3A`, checked in
> `.github/workflows/build-apk.yml`), so it stops until the key is replaced.

### Replacing the key (one time)

1. **Install a JDK** on your computer for `keytool`, e.g. `sudo apt install openjdk-17-jdk-headless`
   (Linux), `brew install openjdk` (macOS), or use the JDK inside Android Studio
   (`<Android Studio>/jbr/bin/keytool`). Optionally install the GitHub CLI and run `gh auth login`.
2. **Make the key:** from the repo root run `bash scripts/new-signing-key.sh`. It asks for a password,
   creates `~/decoded-signing/decoded-release.keystore` (RSA 4096, valid ~27 years), prints its
   fingerprint and, if `gh` is signed in, uploads the four secrets for you.
3. **No `gh`?** Add the secrets by hand in GitHub → Settings → Secrets and variables → Actions:
   `KEYSTORE_B64` = output of `base64 < ~/decoded-signing/decoded-release.keystore | tr -d '\n'`,
   `KEYSTORE_PASSWORD` and `KEY_PASSWORD` = your password, `KEY_ALIAS` = `decoded-release`.
4. **Back up** the keystore file and password (password manager or encrypted drive). Never commit it;
   `*.keystore` and `*.jks` are in `.gitignore`.
5. **Build:** Actions → Build APK → Run workflow, with "What's new" set to something like
   *"New signing key: please uninstall the old app and install this one."* The log shows
   `Signing with key SHA-256 …` with the new fingerprint.
6. **Tell users to reinstall once.** Phones that have the old-key app can't install the new APK over it,
   because Android sees a different signer. They must uninstall Decoded and then install from
   `<your server>/api/apk`. After that, in-app updates work as before.

Rewriting git history wouldn't help: the old key has already been public, so it must be treated as
compromised whatever happens to the history.

## Markets chips

Markets is split into its own top-5 feeds, shown as chips under the Markets tab: All, Stocks,
SIP & Mutual Funds, Bonds & Rates, IPOs, Gold & Silver, Rupee & Forex and Crypto
(`SUBTOPICS` in `backend/app/news.py`). They're ingested with the other topics and arrive on the
same live stream. A quiet chip (a day with no IPO news) just shows fewer stories.

## iPhone and browsers (web app)

The same app also runs as a web app, served by the Decoded server itself at its own address
(for example `https://decoded-api-v0tv.onrender.com`). `.github/workflows/web.yml` builds it and
attaches it to the **latest** release as `web.zip`; the server loads it from there (with
`GITHUB_TOKEN` once the repo is private), keeps a copy in Redis, and checks for a new build every
5 minutes. On an iPhone, open the address in Safari, tap **Share → Add to Home Screen**, and
Decoded opens full-screen like an app. Story alerts work there too (iOS 16.4 or later, after adding
it to the Home Screen) through Web Push: the server makes its own push keys on first start, and
`.github/workflows/push-alerts.yml` wakes the free server a few times a day so the alert goes out.
The home-screen widget and in-app APK updates are Android-only.

## Local development

```bash
# backend, fully offline with sample data
cd backend && pip install -r requirements-dev.txt && pytest
redis-server &  NEWS_MOCK=1 LLM_MOCK=1 GROQ_API_KEYS=x arq app.worker.WorkerSettings &
NEWS_MOCK=1 LLM_MOCK=1 GROQ_API_KEYS=x uvicorn app.main:app --port 8000
# app
cd app && npm install && VITE_API_BASE=http://localhost:8000 npm run dev
# the API only answers browsers from CORS_ORIGINS, so add the dev page, e.g.
# CORS_ORIGINS=http://localhost:5173 when starting uvicorn
```

## Settings (backend `.env`)

| Variable | Default | What it does |
|---|---|---|
| `GROQ_API_KEYS` | none | One or more keys, comma separated |
| `GROQ_MODELS` | 5 models (gpt-oss-120b, qwen3.8-27b, gpt-oss-20b, qwen3-32b, llama-4-scout) | `model:rpm:weight` list, one lane per model per key |
| `NEWS_REGION` | `IN` | Google News edition |
| `FEED_TTL_SECONDS` | `900` | How often the ingester pulls RSS and publishes to Redis |
| `PREWARM` | `0` | `1` = decode every top story before anyone opens it (instant, but uses more Groq quota) |
| `WORKER_CONCURRENCY` | `8` | Jobs per worker process |
| `CLIENT_RPM` | `60` | Requests per minute allowed per phone/IP |
| `EMBEDDED_WORKER` | `0` | `1` = run the queue worker inside the API process (used on Render Free) |
| `DECODE_PER_IP_DAY` | `80` | New decodes one IP can start per day (already-decoded stories are free) |
| `DECODE_DAILY_CAP` | `400` | New decodes for everyone per day, so Groq's daily token budget is never used up |
| `TRANSLATE_DAILY_CAP` | `600` | Translation batches per day; past it, stories stay in English |
| `STREAMS_PER_IP` | `8` | Live streams one IP can hold open |
| `CORS_ORIGINS` | the app's own origins | Web pages allowed to call the API |
| `GITHUB_TOKEN` | none | Read-only token for the private repo's releases (app updates) |
| `DEBUG_TOKEN` | none | Unlocks `/api/debug` and the detailed `/api/health` (`?token=…` or `X-Debug-Token`) |

## Security

- `/api/img` only relays images the server itself attached to a story, checks every address and redirect
  against private and internal networks, and only returns real image types.
- Rate limits use the address Render's proxy saw, so a faked `X-Forwarded-For` header doesn't help.
- Groq spend is capped per IP and per day; when a cap is hit the app says "Decoding is busy".
- The app only talks HTTPS, only opens web links in the browser, and only installs APKs from this repo's
  releases.

News comes from Google News RSS (headlines and short snippets only). The AI writes only from those
headlines, so the app shows every source and says when something is unclear.
