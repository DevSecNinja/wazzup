import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { staleAgeHours, staleNoticeText } from '../../public/freshness.js';

const TZ = 'Europe/Amsterdam';

describe('PWA staleness indicator', () => {
  it('shows the age once data is over three hours old in the active window', () => {
    // 14:30 CEST; data from 10:00 CEST.
    assert.equal(staleNoticeText('2026-07-15T08:00:00Z', new Date('2026-07-15T12:30:00Z'), TZ), 'Last updated 4 hours ago');
    assert.equal(staleAgeHours('2026-07-15T08:00:00Z', new Date('2026-07-15T11:00:00Z'), TZ), 3);
  });

  it('stays hidden for fresh data', () => {
    assert.equal(staleNoticeText('2026-07-15T10:00:00Z', new Date('2026-07-15T12:30:00Z'), TZ), '');
    assert.equal(staleNoticeText('2026-07-15T08:01:00Z', new Date('2026-07-15T11:00:00Z'), TZ), '');
  });

  it('stays hidden outside 07:00-21:59 local time', () => {
    // 22:30 CEST and 06:30 CET.
    assert.equal(staleNoticeText('2026-07-15T12:00:00Z', new Date('2026-07-15T20:30:00Z'), TZ), '');
    assert.equal(staleNoticeText('2026-01-14T19:00:00Z', new Date('2026-01-15T05:30:00Z'), TZ), '');
  });

  it('does not flag the overnight gap until the window has been open three hours', () => {
    const lastEvening = '2026-01-14T20:30:00Z'; // 21:30 CET
    assert.equal(staleNoticeText(lastEvening, new Date('2026-01-15T07:30:00Z'), TZ), ''); // 08:30 CET
    assert.equal(staleNoticeText(lastEvening, new Date('2026-01-15T09:15:00Z'), TZ), 'Last updated 12 hours ago'); // 10:15 CET
  });

  it('ignores missing or invalid timestamps', () => {
    assert.equal(staleNoticeText(undefined, new Date('2026-07-15T12:30:00Z'), TZ), '');
    assert.equal(staleNoticeText('soon', new Date('2026-07-15T12:30:00Z'), TZ), '');
  });
});
