import assert from 'node:assert/strict';
import { afterEach, describe, it, mock } from 'node:test';

import worker, { dispatchRequest, isActiveLocalTime, REQUEST_TIMEOUT_MS, runTick, staleAgeHours } from '../src/index.js';

const ENV = {
  GITHUB_REPOSITORY: 'DevSecNinja/wazzup',
  WORKFLOW_REF: 'main',
  NEWS_WORKFLOW: 'news.yml',
  STALE_WORKFLOW: 'news-stale.yml',
  SITE_URL: 'https://news.example.test/',
  TIME_ZONE: 'Europe/Amsterdam',
  STALE_AFTER_HOURS: '4',
  GITHUB_PAT: 'test-token',
};

function json(body, init = {}) {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' }, ...init });
}

function fakeFetch({ generatedAt, site, dispatch } = {}) {
  const calls = [];
  const fetchFn = async (url, init = {}) => {
    calls.push({ url, init, body: init.body ? JSON.parse(init.body) : undefined });
    if (url.startsWith('https://news.example.test/')) return site ? site() : json({ generatedAt });
    return dispatch ? dispatch(url) : new Response(null, { status: 204 });
  };
  return { calls, fetchFn };
}

const dispatches = (calls) => calls.filter((call) => call.url.startsWith('https://api.github.com/'));

describe('local-hour gate', () => {
  it('follows Europe/Amsterdam across CET and CEST', () => {
    // 05:17 UTC is 07:17 CEST in summer but 06:17 CET in winter.
    assert.equal(isActiveLocalTime(new Date('2026-07-15T05:17:00Z'), ENV.TIME_ZONE), true);
    assert.equal(isActiveLocalTime(new Date('2026-01-15T05:17:00Z'), ENV.TIME_ZONE), false);
    // 20:47 UTC is 22:47 CEST in summer but 21:47 CET in winter.
    assert.equal(isActiveLocalTime(new Date('2026-07-15T20:47:00Z'), ENV.TIME_ZONE), false);
    assert.equal(isActiveLocalTime(new Date('2026-01-15T20:47:00Z'), ENV.TIME_ZONE), true);
    // DST switch day (2026-03-29): 05:17 UTC is already 07:17 CEST.
    assert.equal(isActiveLocalTime(new Date('2026-03-29T05:17:00Z'), ENV.TIME_ZONE), true);
  });

  it('does nothing outside the active window', async () => {
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-01-14T20:00:00Z' });
    const result = await runTick(ENV, new Date('2026-01-15T05:17:00Z'), fetchFn);
    assert.equal(result.active, false);
    assert.deepEqual(calls, []);
  });
});

describe('workflow dispatch', () => {
  it('builds the gated news.yml dispatch request', () => {
    const { url, init } = dispatchRequest(ENV, 'news.yml', { gated: 'true' });
    assert.equal(url, 'https://api.github.com/repos/DevSecNinja/wazzup/actions/workflows/news.yml/dispatches');
    assert.equal(init.method, 'POST');
    assert.equal(init.headers.authorization, 'Bearer test-token');
    assert.equal(init.headers.accept, 'application/vnd.github+json');
    assert.equal(init.headers['x-github-api-version'], '2022-11-28');
    assert.ok(init.headers['user-agent']);
    assert.deepEqual(JSON.parse(init.body), { ref: 'main', inputs: { gated: 'true' } });
  });

  it('dispatches news.yml with gated=true on an in-window tick', async () => {
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-07-15T09:30:00Z' });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.deepEqual(result.errors, []);
    assert.equal(result.stale, false);
    assert.deepEqual(result.dispatched, ['news.yml']);
    assert.deepEqual(dispatches(calls).map((call) => call.body), [{ ref: 'main', inputs: { gated: 'true' } }]);
    assert.equal(calls[0].init.cache, 'no-store');
    assert.match(calls[0].url, /^https:\/\/news\.example\.test\/data\/latest\.json\?t=\d+$/);
  });

  it('resolves latest.json for a site URL without a trailing slash', async () => {
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-07-15T09:30:00Z' });
    await runTick({ ...ENV, SITE_URL: 'https://news.example.test' }, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.match(calls[0].url, /^https:\/\/news\.example\.test\/data\/latest\.json\?t=\d+$/);
  });

  it('skips the API when the secret is missing', async () => {
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-07-15T09:30:00Z' });
    const result = await runTick({ ...ENV, GITHUB_PAT: '' }, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.deepEqual(result.errors, ['GITHUB_PAT secret is not set']);
    assert.deepEqual(calls, []);
  });
});

describe('staleness alarm', () => {
  it('reports a stale site to the relay and still dispatches news.yml', async () => {
    // 12:17 CEST; data from 07:00 CEST is 5 hours old.
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-07-15T05:00:00Z' });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.equal(result.stale, true);
    assert.deepEqual(result.dispatched, ['news-stale.yml', 'news.yml']);
    const relay = dispatches(calls).find((call) => call.url.includes('/news-stale.yml/'));
    const news = dispatches(calls).find((call) => call.url.includes('/news.yml/'));
    assert.deepEqual(relay.body, {
      ref: 'main',
      inputs: { state: 'stale', generatedAt: '2026-07-15T05:00:00Z', ageHours: '5' },
    });
    assert.deepEqual(news.body.inputs, { gated: 'true' });
  });

  it('does not report the expected overnight gap early in the morning', () => {
    const lastEvening = '2026-07-14T19:30:00Z'; // 21:30 CEST
    assert.equal(staleAgeHours(lastEvening, new Date('2026-07-15T05:17:00Z'), ENV.TIME_ZONE, 4), null);
    assert.equal(staleAgeHours(lastEvening, new Date('2026-07-15T08:47:00Z'), ENV.TIME_ZONE, 4), null);
    // 11:17 CEST: the window has been open over four hours with no update.
    assert.equal(staleAgeHours(lastEvening, new Date('2026-07-15T09:17:00Z'), ENV.TIME_ZONE, 4), 13);
  });

  it('treats data younger than the threshold as fresh', () => {
    assert.equal(staleAgeHours('2026-07-15T07:00:00Z', new Date('2026-07-15T10:47:00Z'), ENV.TIME_ZONE, 4), null);
    assert.equal(staleAgeHours('not a date', new Date('2026-07-15T10:47:00Z'), ENV.TIME_ZONE, 4), null);
  });

  it('reports a failed relay dispatch without losing the news dispatch', async () => {
    const { fetchFn } = fakeFetch({
      generatedAt: '2026-07-15T05:00:00Z',
      dispatch: (url) => (url.includes('/news-stale.yml/') ? new Response('nope', { status: 500 }) : new Response(null, { status: 204 })),
    });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.equal(result.stale, true);
    assert.deepEqual(result.dispatched, ['news.yml']);
    assert.deepEqual(result.errors, ['staleness alarm: dispatch news-stale.yml failed: HTTP 500 nope']);
  });

  it('dispatches news.yml without waiting for the site probe', async () => {
    let releaseSite;
    const site = new Promise((resolve) => {
      releaseSite = () => resolve(json({ generatedAt: '2026-07-15T09:30:00Z' }));
    });
    const { calls, fetchFn } = fakeFetch({ site: () => site });
    const tick = runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(dispatches(calls).length, 1, 'news.yml dispatched while the site read is pending');
    releaseSite();
    assert.deepEqual((await tick).dispatched, ['news.yml']);
  });

  it('bounds every request with a timeout', async () => {
    const { calls, fetchFn } = fakeFetch({ generatedAt: '2026-07-15T05:00:00Z' });
    await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.equal(calls.length, 3);
    for (const call of calls) assert.ok(call.init.signal instanceof AbortSignal, call.url);
    assert.ok(REQUEST_TIMEOUT_MS > 0 && REQUEST_TIMEOUT_MS < 60000);
  });

  it('reports a timed-out site probe and still dispatches news.yml', async () => {
    const { fetchFn } = fakeFetch({ site: () => Promise.reject(new DOMException('The operation timed out.', 'TimeoutError')) });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.deepEqual(result.dispatched, ['news.yml']);
    assert.deepEqual(result.errors, ['staleness check: The operation timed out.']);
  });

  it('still dispatches news.yml when the site cannot be read', async () => {
    const { calls, fetchFn } = fakeFetch({ site: () => new Response('nope', { status: 503 }) });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.equal(result.stale, null);
    assert.deepEqual(result.dispatched, ['news.yml']);
    assert.equal(result.errors.length, 1);
    assert.match(result.errors[0], /staleness check: read .* failed: HTTP 503/);
    assert.equal(dispatches(calls).length, 1);
  });
});

describe('error handling', () => {
  afterEach(() => mock.restoreAll());

  it('reports GitHub rate limits without throwing from runTick', async () => {
    const { fetchFn } = fakeFetch({
      generatedAt: '2026-07-15T09:30:00Z',
      dispatch: () =>
        new Response('{"message":"API rate limit exceeded"}', {
          status: 403,
          headers: { 'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1784110000' },
        }),
    });
    const result = await runTick(ENV, new Date('2026-07-15T10:17:00Z'), fetchFn);
    assert.deepEqual(result.dispatched, []);
    assert.match(result.errors[0], /dispatch news\.yml failed: rate limited \(HTTP 403/);
    assert.match(result.errors[0], /the next tick retries/);
  });

  it('fails the scheduled invocation when a step failed', async () => {
    mock.method(console, 'log', () => {});
    mock.method(globalThis, 'fetch', async (url) =>
      url.startsWith('https://news.example.test/') ? json({ generatedAt: '2026-07-15T09:30:00Z' }) : new Response('boom', { status: 500 }),
    );
    const controller = { cron: '17,47 5-20 * * *', scheduledTime: Date.parse('2026-07-15T10:17:00Z') };
    await assert.rejects(worker.scheduled(controller, ENV), /dispatch news\.yml failed: HTTP 500 boom/);
  });

  it('completes the scheduled invocation when every step succeeded', async () => {
    const log = mock.method(console, 'log', () => {});
    mock.method(globalThis, 'fetch', async (url) =>
      url.startsWith('https://news.example.test/') ? json({ generatedAt: '2026-07-15T09:30:00Z' }) : new Response(null, { status: 204 }),
    );
    const controller = { cron: '17,47 5-20 * * *', scheduledTime: Date.parse('2026-07-15T10:17:00Z') };
    await worker.scheduled(controller, ENV);
    const entry = JSON.parse(log.mock.calls[0].arguments[0]);
    assert.equal(entry.event, 'tick');
    assert.deepEqual(entry.dispatched, ['news.yml']);
  });
});
