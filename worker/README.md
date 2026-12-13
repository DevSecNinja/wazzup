# Wazzup news trigger Worker

GitHub delivers only a few of the scheduled `news.yml` runs, often hours late, so the site went stale ([#373](https://github.com/DevSecNinja/wazzup/issues/373)). This Cloudflare Worker is now the primary trigger. Its Cron Trigger dispatches `news.yml` on time, and the GitHub `schedule` stays in place as a fallback. The same tick also watches the live site and raises a `news-stale` alarm when it stops updating.

## What each tick does

1. Cloudflare runs the Worker on `17,47 5-20 * * *` (UTC, 32 ticks a day). The Worker computes the Europe/Amsterdam local hour with `Intl` and drops ticks outside 07:00-21:59, so the window is correct in both CET and CEST. That leaves 30 active ticks a day.
2. It reads `generatedAt` from the live `data/latest.json`, bypassing caches. If the data is stale, it dispatches [`news-stale.yml`](../.github/workflows/news-stale.yml) with `state=stale`.
3. It dispatches `news.yml` on `main` with `gated=true`. The workflow's existing freshness and cadence gate decides whether to generate, exactly as for `schedule`, so the site regenerates about every two hours (7-8 generations a day). Model pins, the model policy and the `WAZZUP_MAX_AI_COST_USD` cap are unchanged.

The site check and the News dispatch run side by side, and every request has a 15-second timeout, so a slow or failing staleness check never delays the dispatch. API errors and GitHub rate limits are logged as one JSON line per tick, the invocation is marked as failed in Workers Logs, and the next tick retries. Repeated dispatches are harmless because the workflow gate re-checks freshness.

## Staleness alarm

- **Stale** means the live data is more than 4 hours old (`STALE_AFTER_HOURS`) _and_ the 07:00 window has been open for at least 4 hours. Nothing is generated overnight, so without that grace period every morning would raise an alarm.
- The relay workflow opens one `news-stale` issue as `github-actions[bot]`, so it reaches your notifications. An issue created with your own PAT would not, because GitHub doesn't notify you about your own activity. The relay is serialized by a concurrency group and keeps an existing open issue instead of opening a second one.
- After every successful Pages deploy, `pages.yml` dispatches the relay with `state=fresh`. The relay closes the alarm only when the live `latest.json` is younger than 4 hours, so a push that redeploys old news leaves it open.
- The relay re-reads the live `latest.json` before it opens an issue too. A stale report that a newer generation has already superseded never opens an alarm; it closes an open one if the live data is fresh, because it may have replaced a pending `fresh` run. A late report can't reopen a resolved alarm.
- The `news-stale` label comes from [`.github/labels.yaml`](../.github/labels.yaml) through label-sync, and the relay creates it if the first alarm comes before that sync.
- The PWA shows "Last updated N hours ago" when the data is more than 3 hours old during 07:00-21:59 local time, using the same grace rule ([`public/freshness.js`](../public/freshness.js)).

## Cloudflare limits (Workers Free)

Checked against the [Workers limits](https://developers.cloudflare.com/workers/platform/limits/) and [Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/) docs.

| Limit                      | Free plan | This Worker                                                          |
| -------------------------- | --------- | -------------------------------------------------------------------- |
| Cron Triggers per account  | 5         | 1 (one expression). The account needs one free slot.                 |
| Requests per day           | 100,000   | 32 scheduled invocations                                             |
| Subrequests per invocation | 50        | At most 3 (site read, relay dispatch, news dispatch)                 |
| CPU time per Cron Trigger  | 10 ms     | Well under 1 ms of CPU; time spent waiting on `fetch` is not counted |
| Duration per Cron Trigger  | 15 min    | Seconds                                                              |

Cron Trigger changes take up to 15 minutes to propagate after a deploy, and ticks can be missed until then.

## Token choice: fine-grained PAT, not a GitHub App

| Aspect      | Fine-grained PAT (implemented)                                                   | GitHub App                                                             |
| ----------- | -------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| Scope       | `DevSecNinja/wazzup` only, Actions read and write (plus mandatory Metadata read) | Same permissions, installed on one repository                          |
| Lifetime    | Up to 366 days; rotate yearly (GitHub emails before expiry)                      | Long-lived private key, 1-hour installation tokens, no yearly rotation |
| Identity    | Acts as you                                                                      | Acts as the app bot                                                    |
| Worker code | One `Authorization` header                                                       | About 50 more lines: RS256 JWT via WebCrypto plus a token exchange     |
| Owner setup | One token, one secret                                                            | Register and install the app, convert the key to PKCS#8, three secrets |

Recommendation: use the PAT. Because the alarm issue is written by the relay workflow, the PAT only needs Actions write, which is the smallest useful grant. An App would avoid the yearly rotation, but it adds code and setup and isn't simpler. Revisit it if more automations need a GitHub identity outside Actions.

## Owner runbook

Run the shell steps from an up-to-date `main` checkout of this repository, in zsh or bash. Each block is one step.

### 1. Check the Cron Trigger budget

Workers Free allows 5 Cron Triggers per Cloudflare account and this Worker uses 1. In the Cloudflare dashboard, open **Workers & Pages**, then each Worker's **Settings** > **Triggers**, and confirm the account uses at most 4 today.

### 2. Create the token

Open this pre-filled form. It sets the name, description, owner `DevSecNinja`, a 366-day expiry and **Actions: Read and write**:

```text
https://github.com/settings/personal-access-tokens/new?name=wazzup-news-trigger&description=Cloudflare+Worker+that+dispatches+news.yml+and+news-stale.yml+%28DevSecNinja%2Fwazzup%23373%29&target_name=DevSecNinja&expires_in=366&actions=write
```

Under **Repository access**, choose **Only select repositories** and pick `DevSecNinja/wazzup`. Leave every other permission at **No access** (GitHub adds **Metadata: Read-only** itself). Generate the token and keep it only in your clipboard for step 5.

### 3. Install the pinned Wrangler

```sh
cd "$(git rev-parse --show-toplevel)/worker" && npm ci
```

### 4. Sign in to Cloudflare

```sh
npx wrangler login
```

### 5. Store the token as a Worker secret

```sh
npx wrangler secret put GITHUB_PAT
```

Paste the token at the prompt. The first time, Wrangler says the Worker doesn't exist yet and offers to create it: answer `Y`. Never pass the token as a command argument or put it in a file in this repository.

### 6. Deploy the Worker

```sh
npx wrangler deploy
```

`secrets.required` in [`wrangler.jsonc`](wrangler.jsonc) makes this fail if step 5 was skipped.

### 7. Watch the next tick

Ticks run at :17 and :47 past the hour between 07:00 and 21:59 Amsterdam time. Stream the Worker logs until one tick logs `"event":"tick"`, then press Ctrl+C:

```sh
npx wrangler tail --format pretty
```

### 8. Confirm the dispatched run

```sh
gh run list --repo DevSecNinja/wazzup --workflow news.yml --event workflow_dispatch --limit 5
```

The run summary shows the gate decision, for example `Skipped gated run (workflow_dispatch): state is 40 minutes old`.

### Yearly token rotation

GitHub emails you about a week before the token expires. Do these two steps back to back, because regenerating invalidates the old token straight away.

1. Open the token page, choose `wazzup-news-trigger`, then **Regenerate token** with a 366-day expiry. Repository access and permissions stay the same:

   ```text
   https://github.com/settings/personal-access-tokens
   ```

2. Replace the Worker secret. `secret put` deploys a new Worker version immediately, so no redeploy is needed:

   ```sh
   cd "$(git rev-parse --show-toplevel)/worker" && npx wrangler secret put GITHUB_PAT
   ```

Then repeat steps 7 and 8.

### Updating the Worker

Renovate bumps the pinned `wrangler` in [`package.json`](package.json). After changing `src/`, `wrangler.jsonc` or the Wrangler version, redeploy from `main`:

```sh
cd "$(git rev-parse --show-toplevel)/worker" && npm ci && npx wrangler deploy
```

### When the news-stale issue opens

1. Check the latest [News runs](https://github.com/DevSecNinja/wazzup/actions/workflows/news.yml) and their summaries. A failed generation (for example a Copilot or model-policy error) blocks new runs for 55 minutes through the failure backoff.
2. If no `workflow_dispatch` runs appear around :17 and :47, check the Worker with `npx wrangler tail --format pretty`. An HTTP 401 means the token expired or was revoked, so rotate it. HTTP 403 or 429 is a rate limit, which clears on its own.
3. To refresh the site by hand, dispatch an ungated run:

   ```sh
   gh workflow run news.yml --repo DevSecNinja/wazzup --ref main
   ```

The issue closes automatically once a Pages deploy serves fresh data.

## Local development

The Worker is plain JavaScript without runtime dependencies. Its tests use the Node.js test runner and mock `fetch`, and they run in CI through `task test:js`:

```sh
node --test "worker/test/*.test.js"
```

`npx wrangler deploy --dry-run` bundles and validates the configuration without deploying or signing in.

## Follow-ups

- repo-steward (separate repository): add a content-age probe to `health/deploy-stale` (wazzup: `latest.json` / `generatedAt` / 6 hours) and fix the outdated "rebuilt about every 6 hours" policy comment, as described in #373.
- Broader pipeline observability stays tracked in [#55](https://github.com/DevSecNinja/wazzup/issues/55).
