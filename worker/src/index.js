// Wazzup news trigger (#373). GitHub delivers only a few of the scheduled
// news.yml runs, hours late, so this Worker's Cron Trigger dispatches the
// workflow on time with gated=true and lets the workflow's freshness gate
// decide whether to generate. The same tick watches the live site and asks the
// news-stale.yml relay to open a news-stale issue when it stops updating.

const API_VERSION = '2022-11-28';
const USER_AGENT = 'wazzup-news-trigger';
const ACTIVE_START_HOUR = 7;
const ACTIVE_END_HOUR = 22;
// Bounds each request including its body read, so a stalled endpoint cannot
// hold the tick until the 15-minute Cron Trigger limit.
export const REQUEST_TIMEOUT_MS = 15000;

export function localClock(date, timeZone) {
  const parts = new Intl.DateTimeFormat('en-GB', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    .formatToParts(date)
    .reduce((acc, part) => ({ ...acc, [part.type]: part.value }), {});
  return { hour: Number(parts.hour), minute: Number(parts.minute) };
}

export function isActiveLocalTime(date, timeZone) {
  const { hour } = localClock(date, timeZone);
  return hour >= ACTIVE_START_HOUR && hour < ACTIVE_END_HOUR;
}

// Age in whole hours when the site counts as stale, otherwise null. Nothing is
// generated overnight, so the active window must also have been open for the
// threshold; otherwise every morning would raise an alarm at 07:00.
export function staleAgeHours(generatedAt, now, timeZone, staleAfterHours) {
  const generatedMs = Date.parse(generatedAt);
  if (Number.isNaN(generatedMs)) return null;
  const { hour, minute } = localClock(now, timeZone);
  if (hour < ACTIVE_START_HOUR || hour >= ACTIVE_END_HOUR) return null;
  const ageMinutes = (now.getTime() - generatedMs) / 60000;
  const windowOpenMinutes = (hour - ACTIVE_START_HOUR) * 60 + minute;
  const thresholdMinutes = staleAfterHours * 60;
  if (ageMinutes < thresholdMinutes || windowOpenMinutes < thresholdMinutes) return null;
  return Math.floor(ageMinutes / 60);
}

export function dispatchRequest(env, workflow, inputs) {
  return {
    url: `https://api.github.com/repos/${env.GITHUB_REPOSITORY}/actions/workflows/${workflow}/dispatches`,
    init: {
      method: 'POST',
      headers: {
        accept: 'application/vnd.github+json',
        authorization: `Bearer ${env.GITHUB_PAT}`,
        'content-type': 'application/json',
        'user-agent': USER_AGENT,
        'x-github-api-version': API_VERSION,
      },
      body: JSON.stringify({ ref: env.WORKFLOW_REF, inputs }),
    },
  };
}

function describeFailure(response) {
  const retryAfter = response.headers.get('retry-after');
  const remaining = response.headers.get('x-ratelimit-remaining');
  const reset = response.headers.get('x-ratelimit-reset');
  if (response.status === 429 || (response.status === 403 && (retryAfter || remaining === '0'))) {
    const resetAt = reset ? new Date(Number(reset) * 1000).toISOString() : 'unknown';
    return `rate limited (HTTP ${response.status}, retry-after ${retryAfter || 'n/a'}, reset ${resetAt}); the next tick retries`;
  }
  return `HTTP ${response.status}`;
}

async function dispatchWorkflow(fetchFn, env, workflow, inputs) {
  const { url, init } = dispatchRequest(env, workflow, inputs);
  const response = await fetchFn(url, { ...init, signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
  if (!response.ok) {
    const detail = (await response.text()).slice(0, 300);
    throw new Error(`dispatch ${workflow} failed: ${describeFailure(response)} ${detail}`.trim());
  }
}

async function readGeneratedAt(fetchFn, env, now) {
  const base = env.SITE_URL.endsWith('/') ? env.SITE_URL : `${env.SITE_URL}/`;
  const url = new URL('data/latest.json', base);
  // Pages serves latest.json with a short CDN max-age, so bust that cache too.
  url.searchParams.set('t', String(now.getTime()));
  const response = await fetchFn(url.toString(), {
    cache: 'no-store',
    headers: { 'user-agent': USER_AGENT },
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) throw new Error(`read ${url} failed: HTTP ${response.status}`);
  const latest = await response.json();
  if (typeof latest?.generatedAt !== 'string' || Number.isNaN(Date.parse(latest.generatedAt))) {
    throw new Error('latest.json has no valid generatedAt');
  }
  return latest.generatedAt;
}

async function checkStaleness(fetchFn, env, now) {
  const generatedAt = await readGeneratedAt(fetchFn, env, now);
  const ageHours = staleAgeHours(generatedAt, now, env.TIME_ZONE, Number(env.STALE_AFTER_HOURS));
  if (ageHours === null) return { stale: false, dispatched: false };
  try {
    await dispatchWorkflow(fetchFn, env, env.STALE_WORKFLOW, { state: 'stale', generatedAt, ageHours: String(ageHours) });
    return { stale: true, dispatched: true };
  } catch (error) {
    return { stale: true, dispatched: false, error: error.message };
  }
}

export async function runTick(env, now, fetchFn) {
  const result = { at: now.toISOString(), active: false, stale: null, dispatched: [], errors: [] };
  if (!isActiveLocalTime(now, env.TIME_ZONE)) return result;
  result.active = true;
  if (!env.GITHUB_PAT) {
    result.errors.push('GITHUB_PAT secret is not set');
    return result;
  }

  // The monitor and the News dispatch run side by side, so a slow or failing
  // staleness check never delays the dispatch that would fix the staleness.
  const [monitor, news] = await Promise.allSettled([
    checkStaleness(fetchFn, env, now),
    dispatchWorkflow(fetchFn, env, env.NEWS_WORKFLOW, { gated: 'true' }),
  ]);
  if (monitor.status === 'fulfilled') {
    result.stale = monitor.value.stale;
    if (monitor.value.dispatched) result.dispatched.push(env.STALE_WORKFLOW);
    if (monitor.value.error) result.errors.push(`staleness alarm: ${monitor.value.error}`);
  } else {
    result.errors.push(`staleness check: ${monitor.reason.message}`);
  }
  if (news.status === 'fulfilled') {
    result.dispatched.push(env.NEWS_WORKFLOW);
  } else {
    result.errors.push(news.reason.message);
  }
  return result;
}

export default {
  async scheduled(controller, env) {
    const result = await runTick(env, new Date(controller.scheduledTime), (input, init) => fetch(input, init));
    console.log(JSON.stringify({ event: 'tick', cron: controller.cron, ...result }));
    if (result.errors.length) {
      // Fail the invocation so it is reported as an error in Workers Logs.
      throw new Error(result.errors.join('; '));
    }
  },
};
