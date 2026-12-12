// Staleness indicator for the PWA (#373). Briefings are generated about every
// two hours from 07:00 to 21:59 in the site time zone and not overnight, so the
// overnight gap only counts once the active window has run for a while.
export const STALE_AFTER_HOURS = 3;
export const ACTIVE_START_HOUR = 7;
export const ACTIVE_END_HOUR = 22;

const MINUTE_MS = 60 * 1000;

function localClock(date, timeZone) {
  const parts = new Intl.DateTimeFormat('en-GB', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    .formatToParts(date)
    .reduce((acc, part) => ({ ...acc, [part.type]: part.value }), {});
  return { hour: Number(parts.hour), minute: Number(parts.minute) };
}

// Returns the age in whole hours when the data should be flagged as stale, or
// null when it is fresh, outside the active window, or unparseable. Data counts
// as stale when it is older than the threshold and the active window has been
// open at least that long, so the expected overnight gap is not flagged at 07:00.
export function staleAgeHours(generatedAt, now, timeZone, staleAfterHours = STALE_AFTER_HOURS) {
  const generatedMs = new Date(generatedAt).getTime();
  const nowMs = now.getTime();
  if (!generatedAt || Number.isNaN(generatedMs) || Number.isNaN(nowMs)) return null;
  const { hour, minute } = localClock(now, timeZone);
  if (hour < ACTIVE_START_HOUR || hour >= ACTIVE_END_HOUR) return null;
  const ageMinutes = (nowMs - generatedMs) / MINUTE_MS;
  const windowOpenMinutes = (hour - ACTIVE_START_HOUR) * 60 + minute;
  const thresholdMinutes = staleAfterHours * 60;
  if (ageMinutes < thresholdMinutes || windowOpenMinutes < thresholdMinutes) return null;
  return Math.floor(ageMinutes / 60);
}

export function staleNoticeText(generatedAt, now, timeZone) {
  const hours = staleAgeHours(generatedAt, now, timeZone);
  return hours === null ? '' : `Last updated ${hours} hours ago`;
}
