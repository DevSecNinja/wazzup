import { staleNoticeText } from './freshness.js';

const briefingEl = document.querySelector('#briefing');
const sourcesEl = document.querySelector('#sources');
const yesterdayEl = document.querySelector('#yesterday');
const heroHeadlineEl = document.querySelector('#heroHeadline');
const heroSummaryEl = document.querySelector('#heroSummary');
const heroMetaEl = document.querySelector('#heroMeta');
const refreshButton = document.querySelector('#refreshButton');
const notifyButton = document.querySelector('#notifyButton');
const commitLink = document.querySelector('#commitLink');
const starCountText = document.querySelector('#starCountText');
const staleNoticeEl = document.querySelector('#staleNotice');

const REPOSITORY = 'DevSecNinja/wazzup';
const FALLBACK_TIME_ZONE = 'Europe/Amsterdam';
const MAX_HEADLINE_LENGTH = 96;
const MAX_DESCRIPTION_LENGTH = 320;
const BACKGROUND_SYNC_TAG = 'wazzup-hourly-update';
const DEFAULT_RETENTION_DAYS = 35;
const SEEN_BRIEFING_ITEMS_STORAGE_KEY = 'wazzup:seenBriefingItems';
const HIDE_SEEN_STORAGE_KEY = 'wazzup:hideSeen';
const NOTIFICATIONS_DISABLED_STORAGE_KEY = 'wazzup:notificationsDisabled';
const REFRESHED_BUILD_STORAGE_KEY = 'wazzup:refreshedBuildId';
const SEEN_VIEWPORT_LINE_RATIO = 0.25;
const SCROLL_BOTTOM_EPSILON = 4;
const STALE_NOTICE_REFRESH_MS = 5 * 60 * 1000;

let seenPositionFrame = 0;
let seenPositionState = null;
let hideSeenEnabled = safeLocalStorageGet(HIDE_SEEN_STORAGE_KEY) === '1';
let activeBriefingFilter = null;
let pauseSeenScansUntilInput = false;

async function getJson(path) {
  const response = await fetch(path, { cache: 'no-store' });
  if (!response.ok) {
    throw new Error(`Failed to load ${path}: ${response.status}`);
  }
  return response.json();
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function formatDate(value) {
  const date = new Date(value);
  const options = {
    day: '2-digit',
    month: '2-digit',
    year: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    hour12: false,
  };
  try {
    return formatDateParts(date, options);
  } catch {
    return formatDateParts(date, { ...options, timeZone: FALLBACK_TIME_ZONE });
  }
}

function formatDateParts(date, options) {
  const parts = new Intl.DateTimeFormat('en-GB', options)
    .formatToParts(date)
    .reduce((acc, part) => ({ ...acc, [part.type]: part.value }), {});
  return `${parts.hour}:${parts.minute} - ${parts.day}/${parts.month}/${parts.year}`;
}

function citationMap(briefing) {
  return new Map((briefing.citations || []).map((citation) => [citation.itemId, citation]));
}

function mergeCitations(briefings) {
  const citations = new Map();
  briefings.forEach((briefing) => {
    (briefing.citations || []).forEach((citation) => {
      if (citation?.itemId && !citations.has(citation.itemId)) {
        citations.set(citation.itemId, citation);
      }
    });
  });
  return Array.from(citations.values());
}

function truncateText(value, maxLength) {
  const text = String(value || '').trim();
  if (text.length <= maxLength) return text;
  return `${text.slice(0, maxLength - 1).trim()}…`;
}

function stripLeadingTitle(text, title) {
  const cleanText = String(text || '').trim();
  const cleanTitle = String(title || '').trim();
  if (!cleanTitle) return cleanText;
  const lowerText = cleanText.toLowerCase();
  const lowerTitle = cleanTitle.toLowerCase();
  if (lowerText.startsWith(`${lowerTitle}:`)) return cleanText.slice(cleanTitle.length + 1).trim();
  if (lowerText.startsWith(`${lowerTitle} —`)) return cleanText.slice(cleanTitle.length + 2).trim();
  if (lowerText.startsWith(`${lowerTitle} -`)) return cleanText.slice(cleanTitle.length + 2).trim();
  return cleanText;
}

function stripInterestBoilerplate(text) {
  if (typeof text !== 'string') return text;
  // Strip trailing AI-generated interest-match boilerplate appended during scoring.
  // Handles: "… Relevant to your X interests.", "… It matches your X interests.",
  //          "… Why it matters: …"
  return text
    .replace(/ (?:It matches|Relevant to) your\b[^.]*\binterests\.?\s*$/, '')
    .replace(/ Why it matters:[\s\S]*$/, '')
    .trimEnd();
}

function normalizeTemperature(temperature) {
  const normalized = temperature || { level: 'cool', label: 'Background', icon: '📄' };
  if (temperatureClass(normalized) === 'cool' && (!normalized.icon || normalized.icon === '•')) {
    return { ...normalized, icon: '📄' };
  }
  return normalized;
}

function normalizeBullet(bullet, citations) {
  const citationRecords = (bullet.citations || []).map((itemId) => citations.get(itemId)).filter(Boolean);
  const firstCitation = citationRecords[0];
  const fullTitle = bullet.title || firstCitation?.title || 'Update';
  const title = truncateText(fullTitle, MAX_HEADLINE_LENGTH);
  const rawDescription = stripInterestBoilerplate(
    bullet.description || stripLeadingTitle(bullet.text, fullTitle) || bullet.text || '',
  );
  const sourceTag = firstCitation?.sourceTag || firstCitation?.sourceName || '';
  const tags = Array.from(new Set([sourceTag, ...citationRecords.flatMap((citation) => citation.tags || [])].filter(Boolean))).slice(0, 5);
  return {
    title,
    description: truncateText(rawDescription, MAX_DESCRIPTION_LENGTH),
    tags,
    sourceIds: Array.from(new Set(citationRecords.map((citation) => citation.sourceId).filter(Boolean))),
    primaryUrl: firstCitation?.url || '',
    temperature: normalizeTemperature(firstCitation?.temperature),
  };
}

function temperatureClass(temperature) {
  const level = String(temperature?.level || 'cool').toLowerCase();
  return ['hot', 'warm', 'cool'].includes(level) ? level : 'cool';
}

function resolveDataUrl(path) {
  const value = String(path || '');
  return value.startsWith('data/') ? value : `data/${value}`;
}

function briefingDayKey(briefing) {
  return localDateKey(briefing?.generatedAt || new Date().toISOString());
}

function hasSeenItemsForDay(seenState) {
  const prefix = `${seenState.dayKey}:`;
  return Array.from(seenState.seenKeys).some((storageKey) => storageKey.startsWith(prefix));
}

function safeLocalStorageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeLocalStorageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage failures so the PWA still renders offline data.
  }
}

function safeSessionStorageGet(key) {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeSessionStorageSet(key, value) {
  try {
    sessionStorage.setItem(key, value);
  } catch {
    // Ignore storage failures; a manual refresh button is still shown.
  }
}

function retentionDaysFromManifest(manifest) {
  const value = Number(manifest?.retentionDays);
  return Number.isFinite(value) && value > 0 ? Math.floor(value) : DEFAULT_RETENTION_DAYS;
}

function hasOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

function seenItemStorageKey(dayKey, itemId) {
  return `${dayKey}:${String(itemId || '').trim()}`;
}

function retentionCutoffDayKey(dayKey, retentionDays) {
  const [year, month, day] = String(dayKey || '').split('-').map(Number);
  if (!year || !month || !day) return null;
  const cutoff = new Date(Date.UTC(year, month - 1, day));
  cutoff.setUTCDate(cutoff.getUTCDate() - Math.max(retentionDays - 1, 0));
  return cutoff.toISOString().slice(0, 10);
}

function pruneSeenBriefingItems(entries, dayKey, retentionDays) {
  const cutoffDayKey = retentionCutoffDayKey(dayKey, retentionDays);
  return Object.fromEntries(
    Object.entries(entries || {}).filter(([storageKey]) => {
      const [entryDayKey] = storageKey.split(':');
      return !cutoffDayKey || entryDayKey >= cutoffDayKey;
    }),
  );
}

function createSeenBriefingState(briefing, manifest) {
  const dayKey = briefingDayKey(briefing);
  const retentionDays = retentionDaysFromManifest(manifest);
  let parsedEntries = {};
  try {
    parsedEntries = JSON.parse(safeLocalStorageGet(SEEN_BRIEFING_ITEMS_STORAGE_KEY) || '{}');
  } catch {
    parsedEntries = {};
  }
  if (!parsedEntries || Array.isArray(parsedEntries) || typeof parsedEntries !== 'object') {
    parsedEntries = {};
  }
  const entries = pruneSeenBriefingItems(parsedEntries, dayKey, retentionDays);
  if (JSON.stringify(entries) !== JSON.stringify(parsedEntries)) {
    safeLocalStorageSet(SEEN_BRIEFING_ITEMS_STORAGE_KEY, JSON.stringify(entries));
  }
  return { dayKey, entries, seenKeys: new Set(Object.keys(entries)) };
}

function bulletItemIds(briefing, bullet, sectionIndex, bulletIndex) {
  const itemIds = Array.from(new Set((bullet.citations || []).filter(Boolean).map((itemId) => String(itemId))));
  const fallbackBriefingId = briefing.id || briefing.generatedAt || 'briefing';
  return itemIds.length ? itemIds : [`${fallbackBriefingId}:${sectionIndex}:${bulletIndex}`];
}

function bulletRecordKey(record) {
  return record.itemIds.length ? record.itemIds.slice().sort().join('|') : record.fallbackKey;
}

function extractBulletRecords(briefing) {
  return (briefing.sections || []).flatMap((section, sectionIndex) =>
    (section.bullets || []).map((bullet, bulletIndex) => {
      const itemIds = bulletItemIds(briefing, bullet, sectionIndex, bulletIndex);
      return {
        bullet,
        itemIds,
        fallbackKey: `${briefing.id || briefing.generatedAt}:${sectionIndex}:${bulletIndex}`,
        generatedAt: briefing.generatedAt,
      };
    }),
  );
}

function uniqueBulletRecords(records, usedItemIds = new Set(), usedFallbackKeys = new Set()) {
  const uniqueRecords = [];
  records.forEach((record) => {
    const key = bulletRecordKey(record);
    if (record.itemIds.some((itemId) => usedItemIds.has(itemId)) || usedFallbackKeys.has(key)) return;
    record.itemIds.forEach((itemId) => usedItemIds.add(itemId));
    usedFallbackKeys.add(key);
    uniqueRecords.push(record);
  });
  return uniqueRecords;
}

function dayPartLabel(value) {
  const hour = new Date(value).getHours();
  if (hour < 12) return 'Earlier this morning';
  if (hour < 18) return 'Earlier this afternoon';
  return 'Earlier this evening';
}

function recordTimestamp(record) {
  const timestamp = new Date(record.generatedAt).getTime();
  return Number.isFinite(timestamp) ? timestamp : 0;
}

function todayBriefingView(currentBriefing, earlierBriefings, seenState, labels = {}) {
  const combinedTitle = labels.combinedTitle || 'Today so far';
  const latestTitle = labels.latestTitle || 'Latest update';
  const allBriefings = [currentBriefing, ...earlierBriefings];
  const usedItemIds = new Set();
  const usedFallbackKeys = new Set();
  const currentRecords = uniqueBulletRecords(extractBulletRecords(currentBriefing), usedItemIds, usedFallbackKeys);
  const remainingCurrentRecords = currentRecords.slice(1);
  const earlierRecords = uniqueBulletRecords(earlierBriefings.flatMap(extractBulletRecords), usedItemIds, usedFallbackKeys);
  const sections = [];

  if (!hasSeenItemsForDay(seenState)) {
    const bullets = [...remainingCurrentRecords, ...earlierRecords].map((record) => record.bullet);
    if (bullets.length) sections.push({ title: combinedTitle, bullets });
  } else {
    const latestBullets = remainingCurrentRecords.map((record) => record.bullet);
    if (latestBullets.length) sections.push({ title: latestTitle, bullets: latestBullets });
    const recordsByDayPart = new Map();
    earlierRecords.forEach((record) => {
      const label = dayPartLabel(record.generatedAt);
      recordsByDayPart.set(label, [...(recordsByDayPart.get(label) || []), record]);
    });
    Array.from(recordsByDayPart.entries())
      .map(([title, records]) => ({
        title,
        records,
        latestTimestamp: Math.max(...records.map(recordTimestamp)),
      }))
      .sort((left, right) => right.latestTimestamp - left.latestTimestamp)
      .forEach(({ title, records }) => {
        sections.push({ title, bullets: records.map((record) => record.bullet) });
      });
  }

  return { ...currentBriefing, citations: mergeCitations(allBriefings), sections };
}

function isSeenBriefingItem(seenState, itemIds) {
  return itemIds.every((itemId) => seenState.seenKeys.has(seenItemStorageKey(seenState.dayKey, itemId)));
}

function setBulletSeenState(bulletEl, seen) {
  if (!bulletEl) return;
  if (bulletEl.dataset.seenState === (seen ? 'seen' : 'new')) return;
  const statusEl = bulletEl.querySelector('.bullet__status');
  bulletEl.dataset.seenState = seen ? 'seen' : 'new';
  bulletEl.classList.toggle('bullet--seen', seen);
  if (!seen || !hideSeenEnabled) {
    bulletEl.classList.toggle('bullet--hidden', false);
  }
  if (!statusEl) return;
  statusEl.textContent = seen ? 'Seen' : 'New';
  statusEl.classList.toggle('bullet__status--seen', seen);
  statusEl.classList.toggle('bullet__status--new', !seen);
  updateUnreadCount();
}

function visibleUnreadBullets() {
  return Array.from(briefingEl.querySelectorAll('.bullet[data-seen-state="new"]')).filter(
    (bulletEl) => !bulletEl.classList.contains('bullet--filtered'),
  );
}

function hideSeenIfVisibleSetComplete() {
  if (!hideSeenEnabled || visibleUnreadBullets().length > 0) return;
  pauseSeenScansUntilInput = true;
  applyHideSeenFilter();
}

function applyHideSeenFilter() {
  const bullets = Array.from(briefingEl.querySelectorAll('[data-seen-state]'));
  bullets.forEach((bulletEl) => {
    bulletEl.classList.toggle('bullet--hidden', hideSeenEnabled && bulletEl.dataset.seenState === 'seen');
  });
  const button = briefingEl.querySelector('#hideSeenButton');
  if (!button) return;
  button.textContent = hideSeenEnabled ? 'Show seen' : 'Hide seen';
  button.setAttribute('aria-pressed', hideSeenEnabled ? 'true' : 'false');
  updateUnreadCount();
}

function bindHideSeenButton(seenState) {
  const button = briefingEl.querySelector('#hideSeenButton');
  if (!button) return;
  button.addEventListener('click', () => {
    hideSeenEnabled = !hideSeenEnabled;
    safeLocalStorageSet(HIDE_SEEN_STORAGE_KEY, hideSeenEnabled ? '1' : '0');
    applyHideSeenFilter();
    pauseSeenScansUntilInput = false;
    observeBriefingItems(seenState);
  });
  applyHideSeenFilter();
}

function unreadCountLabel(count) {
  if (count === 1) return '1 unread';
  return `${count} unread`;
}

function updateUnreadCount() {
  const unreadEl = briefingEl.querySelector('#unreadCount');
  if (!unreadEl) return;
  const unreadCount = visibleUnreadBullets().length;
  unreadEl.textContent = unreadCountLabel(unreadCount);
}

function setBriefingFilter(type, value, label) {
  if (activeBriefingFilter?.type === type && activeBriefingFilter?.value === value) {
    activeBriefingFilter = null;
  } else {
    activeBriefingFilter = { type, value, label };
  }
  applyBriefingFilter();
}

function bulletMatchesFilter(bulletEl) {
  if (!activeBriefingFilter) return true;
  if (activeBriefingFilter.type === 'category') {
    return String(bulletEl.dataset.filterCategories || '').split(',').includes(activeBriefingFilter.value);
  }
  if (activeBriefingFilter.type === 'source') {
    return String(bulletEl.dataset.filterSourceIds || '').split(',').includes(activeBriefingFilter.value);
  }
  return true;
}

function applyBriefingFilter() {
  const bullets = Array.from(briefingEl.querySelectorAll('.bullet'));
  bullets.forEach((bulletEl) => {
    bulletEl.classList.toggle('bullet--filtered', !bulletMatchesFilter(bulletEl));
  });
  Array.from(briefingEl.querySelectorAll('.section')).forEach((sectionEl) => {
    const visibleBullets = Array.from(sectionEl.querySelectorAll('.bullet')).some(
      (bulletEl) => !bulletEl.classList.contains('bullet--filtered'),
    );
    sectionEl.classList.toggle('section--filtered-empty', !visibleBullets);
  });
  const activeFilterEl = briefingEl.querySelector('#activeFilter');
  const clearFilterButton = briefingEl.querySelector('#clearFilterButton');
  const emptyFilterEl = briefingEl.querySelector('#filterEmptyState');
  const visibleBulletCount = bullets.filter((bulletEl) => !bulletEl.classList.contains('bullet--filtered')).length;
  if (activeFilterEl) activeFilterEl.textContent = activeBriefingFilter ? `Filtered by ${activeBriefingFilter.label}` : '';
  if (clearFilterButton) clearFilterButton.hidden = !activeBriefingFilter;
  if (emptyFilterEl) emptyFilterEl.hidden = !activeBriefingFilter || visibleBulletCount > 0;
  Array.from(document.querySelectorAll('[data-filter-type]')).forEach((button) => {
    const pressed = activeBriefingFilter?.type === button.dataset.filterType && activeBriefingFilter?.value === button.dataset.filterValue;
    button.setAttribute('aria-pressed', pressed ? 'true' : 'false');
  });
  updateUnreadCount();
}

function bindBriefingFilters() {
  document.querySelectorAll('[data-filter-type]').forEach((button) => {
    if (button.dataset.filterBound === 'true') return;
    button.dataset.filterBound = 'true';
    button.addEventListener('click', (event) => {
      event.preventDefault();
      setBriefingFilter(button.dataset.filterType, button.dataset.filterValue, button.dataset.filterLabel || button.textContent.trim());
    });
  });
  const clearFilterButton = briefingEl.querySelector('#clearFilterButton');
  if (clearFilterButton && clearFilterButton.dataset.filterBound !== 'true') {
    clearFilterButton.dataset.filterBound = 'true';
    clearFilterButton.addEventListener('click', () => {
      activeBriefingFilter = null;
      applyBriefingFilter();
    });
  }
  applyBriefingFilter();
}

function isInteractiveTarget(target) {
  return Boolean(target?.closest('a, button'));
}

function supportsNativeShare() {
  return typeof navigator.share === 'function';
}

async function shareBriefingBullet(event) {
  const button = event?.currentTarget;
  if (!(button instanceof HTMLElement)) return;
  const url = button.dataset.shareUrl || '';
  if (!url || !supportsNativeShare()) return;
  const title = button.dataset.shareTitle || 'Article';
  const description = button.dataset.shareDescription || '';
  try {
    await navigator.share({
      title,
      text: description,
      url,
    });
  } catch (error) {
    if (error?.name !== 'AbortError') {
      console.error('Failed to share article', error);
    }
  }
}

function openPrimaryBulletUrl(bulletEl) {
  const url = bulletEl?.dataset?.primaryUrl;
  if (!url) return;
  const opened = window.open(url, '_blank', 'noopener,noreferrer');
  if (opened) opened.opener = null;
}

function bindBriefingBulletLinks() {
  const bullets = Array.from(briefingEl.querySelectorAll('.bullet[data-primary-url]'));
  bullets.forEach((bulletEl) => {
    bulletEl.addEventListener('click', (event) => {
      if (isInteractiveTarget(event.target)) return;
      openPrimaryBulletUrl(bulletEl);
    });
    bulletEl.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (isInteractiveTarget(event.target)) return;
      event.preventDefault();
      openPrimaryBulletUrl(bulletEl);
    });
  });
  const shareButtons = Array.from(briefingEl.querySelectorAll('.citation--button[data-share-url]'));
  shareButtons.forEach((button) => {
    button.addEventListener('click', shareBriefingBullet);
  });
}

function markSeenBriefingItems(seenState, itemIds) {
  let changed = false;
  itemIds.forEach((itemId) => {
    const storageKey = seenItemStorageKey(seenState.dayKey, itemId);
    if (seenState.seenKeys.has(storageKey)) return;
    seenState.entries[storageKey] = new Date().toISOString();
    seenState.seenKeys.add(storageKey);
    changed = true;
  });
  if (changed) {
    safeLocalStorageSet(SEEN_BRIEFING_ITEMS_STORAGE_KEY, JSON.stringify(seenState.entries));
  }
  return changed;
}

function markBriefingBulletSeen(bulletEl, seenState) {
  const itemIds = String(bulletEl?.dataset?.seenItemIds || '')
    .split(',')
    .map((itemId) => itemId.trim())
    .filter(Boolean);
  if (!itemIds.length) return;
  markSeenBriefingItems(seenState, itemIds);
  setBulletSeenState(bulletEl, true);
  if (hideSeenEnabled) {
    hideSeenIfVisibleSetComplete();
  }
}

function isScrolledToBottom() {
  const scrollTop = window.scrollY || document.documentElement.scrollTop || 0;
  const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
  const scrollHeight = Math.max(document.body.scrollHeight || 0, document.documentElement.scrollHeight || 0);
  return scrollTop + viewportHeight >= scrollHeight - SCROLL_BOTTOM_EPSILON;
}

function hasBulletPassedSeenLine(bulletEl) {
  const rect = bulletEl.getBoundingClientRect();
  const bulletMidpoint = rect.top + rect.height / 2;
  const viewportLine = (window.innerHeight || document.documentElement.clientHeight || 0) * SEEN_VIEWPORT_LINE_RATIO;
  return bulletMidpoint <= viewportLine;
}

function markSeenByScrollPosition() {
  if (!seenPositionState || pauseSeenScansUntilInput) return;
  const atBottom = isScrolledToBottom();
  const bullets = Array.from(briefingEl.querySelectorAll('[data-seen-item-ids]'));
  let seenLineMatchFound = false;
  bullets.forEach((bulletEl) => {
    if (bulletEl.dataset.seenState === 'seen') return;
    if (!atBottom && !hasBulletPassedSeenLine(bulletEl)) return;
    if (seenLineMatchFound) return;
    markBriefingBulletSeen(bulletEl, seenPositionState);
    if (hideSeenEnabled || !atBottom) {
      seenLineMatchFound = true;
    }
  });
}

function scheduleSeenPositionCheck() {
  if (pauseSeenScansUntilInput) return;
  if (seenPositionFrame) return;
  seenPositionFrame = window.requestAnimationFrame(() => {
    seenPositionFrame = 0;
    markSeenByScrollPosition();
  });
}

function resumeSeenPositionChecksAfterInput() {
  if (!pauseSeenScansUntilInput) return;
  pauseSeenScansUntilInput = false;
  scheduleSeenPositionCheck();
}

function observeBriefingItems(seenState) {
  seenPositionState = seenState;
  if (seenPositionFrame) {
    window.cancelAnimationFrame(seenPositionFrame);
    seenPositionFrame = 0;
  }
  const bullets = Array.from(briefingEl.querySelectorAll('[data-seen-item-ids]'));
  if (!bullets.length) return;
  pauseSeenScansUntilInput = false;
  scheduleSeenPositionCheck();
}

function renderBriefing(briefing, seenState) {
  const citations = citationMap(briefing);
  const hasMultipleSections = (briefing.sections || []).length > 1;
  const sections = (briefing.sections || [])
    .map((section, sectionIndex) => {
      const bullets = (section.bullets || [])
        .map((bullet, bulletIndex) => {
          const normalized = normalizeBullet(bullet, citations);
          const temperature = normalized.temperature;
          const temperatureLevel = temperatureClass(temperature);
          const itemIds = bulletItemIds(briefing, bullet, sectionIndex, bulletIndex);
          const seen = isSeenBriefingItem(seenState, itemIds);
          const filterCategories = normalized.tags.map(escapeHtml).join(',');
          const filterSourceIds = normalized.sourceIds.map(escapeHtml).join(',');
          const primaryUrlAttrs = normalized.primaryUrl
            ? ` data-primary-url="${escapeHtml(normalized.primaryUrl)}" role="link" tabindex="0" aria-label="Open ${escapeHtml(normalized.title)}"`
            : '';
          const links = (bullet.citations || [])
            .map((itemId) => citations.get(itemId))
            .filter(Boolean)
            .map(
              (citation) =>
                `<a class="citation" href="${escapeHtml(citation.url)}" target="_blank" rel="noopener noreferrer">${citation.publishedAt ? `${escapeHtml(formatDate(citation.publishedAt))} · ` : ''}${escapeHtml(citation.sourceName)}</a>`,
            )
            .join('');
          const shareButton =
            supportsNativeShare() && normalized.primaryUrl
              ? `<button class="citation citation--button" type="button" data-share-title="${escapeHtml(normalized.title)}" data-share-description="${escapeHtml(normalized.description)}" data-share-url="${escapeHtml(normalized.primaryUrl)}" aria-label="Share ${escapeHtml(normalized.title)}">Share</button>`
              : '';
          const tags = normalized.tags
            .map((tag) => `<button class="tag tag--button" type="button" data-filter-type="category" data-filter-value="${escapeHtml(tag)}" data-filter-label="${escapeHtml(tag)}" aria-pressed="false">${escapeHtml(tag)}</button>`)
            .join('');
          return `<li class="bullet bullet--${temperatureLevel}${seen ? ' bullet--seen' : ''}" data-seen-item-ids="${escapeHtml(itemIds.join(','))}" data-seen-state="${seen ? 'seen' : 'new'}" data-filter-categories="${filterCategories}" data-filter-source-ids="${filterSourceIds}"${primaryUrlAttrs}><div class="bullet__heading"><span class="temperature temperature--${temperatureLevel}" title="${escapeHtml(temperature.label || 'Importance')}">${escapeHtml(temperature.icon || '📄')}</span><h4>${escapeHtml(normalized.title)}</h4><span class="bullet__status bullet__status--${seen ? 'seen' : 'new'}">${seen ? 'Seen' : 'New'}</span></div><p>${escapeHtml(normalized.description)}</p>${tags ? `<div class="tag-list">${tags}</div>` : ''}<div class="citations">${shareButton}${links}</div></li>`;
        })
        .join('');
      return `<section class="section">${hasMultipleSections ? `<h3>${escapeHtml(section.title)}</h3>` : ''}<ul class="bullet-list">${bullets}</ul></section>`;
    })
    .join('');

  briefingEl.innerHTML = `
    <div class="briefing-header">
      <p class="meta briefing-meta"><span id="unreadCount">0 unread</span><span class="briefing-meta__generated">Generated ${formatDate(briefing.generatedAt)}</span></p>
      <div class="briefing-controls"><span id="activeFilter" class="active-filter"></span><button id="clearFilterButton" class="button button--compact" type="button" hidden>Clear filter</button><button id="hideSeenButton" class="button button--compact" type="button" aria-pressed="${hideSeenEnabled ? 'true' : 'false'}">${hideSeenEnabled ? 'Show seen' : 'Hide seen'}</button></div>
    </div>
    <p id="filterEmptyState" class="filter-empty" hidden>No articles match this filter.</p>
    ${sections}
    ${briefing.provider?.type === 'fake' ? '<p class="provider-note">Deterministic fallback summary. Add a Copilot token secret for AI-written briefings.</p>' : ''}
  `;
  bindHideSeenButton(seenState);
  bindBriefingBulletLinks();
  bindBriefingFilters();
}

function renderHero(briefing) {
  const citations = citationMap(briefing);
  const topBullet = briefing.sections?.[0]?.bullets?.[0];
  const normalized = topBullet ? normalizeBullet(topBullet, citations) : null;
  const topBulletCitation = (topBullet?.citations || []).map((itemId) => citations.get(itemId)).find(Boolean);
  const heroTitle = topBullet?.title || topBulletCitation?.title || briefing.headline;
  const heroDescription = stripInterestBoilerplate(
    topBullet?.description || stripLeadingTitle(topBullet?.text, heroTitle) || topBullet?.text || '',
  );
  const heroTitleText = normalized?.title || truncateText(briefing.headline, MAX_HEADLINE_LENGTH);
  const heroUrl = normalized?.primaryUrl;
  if (heroUrl) {
    const link = document.createElement('a');
    link.href = heroUrl;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = heroTitleText;
    heroHeadlineEl.replaceChildren(link);
  } else {
    heroHeadlineEl.textContent = heroTitleText;
  }
  heroSummaryEl.textContent = heroDescription || 'No notable updates were found in today’s rolling briefing.';
  if (heroMetaEl) {
    if (!topBullet || !normalized) {
      heroMetaEl.textContent = '';
    } else {
      const links = (topBullet.citations || [])
        .map((itemId) => citations.get(itemId))
        .filter(Boolean)
        .map(
          (citation) =>
            `<a class="citation" href="${escapeHtml(citation.url)}" target="_blank" rel="noopener noreferrer">${citation.publishedAt ? `${escapeHtml(formatDate(citation.publishedAt))} · ` : ''}${escapeHtml(citation.sourceName)}</a>`,
        )
        .join('');
      const tags = normalized.tags
        .map((tag) => `<button class="tag tag--button" type="button" data-filter-type="category" data-filter-value="${escapeHtml(tag)}" data-filter-label="${escapeHtml(tag)}" aria-pressed="false">${escapeHtml(tag)}</button>`)
        .join('');
      heroMetaEl.innerHTML = `${tags ? `<div class="tag-list">${tags}</div>` : ''}${links ? `<div class="citations">${links}</div>` : ''}`;
    }
  }
}

function renderStaleNotice(generatedAt, timeZone) {
  if (!staleNoticeEl) return;
  let text;
  try {
    text = staleNoticeText(generatedAt, new Date(), timeZone || FALLBACK_TIME_ZONE);
  } catch {
    text = staleNoticeText(generatedAt, new Date(), FALLBACK_TIME_ZONE);
  }
  staleNoticeEl.textContent = text;
  staleNoticeEl.hidden = !text;
}

function renderSources(status) {
  const sources = (status.sources || [])
    .slice()
    .sort((sourceA, sourceB) => sourceA.sourceId.localeCompare(sourceB.sourceId));
  const items = sources
    .map(
      (source) => `<li class="source-item">
        <div class="source-heading">
          <button class="source-filter source-title" type="button" data-filter-type="source" data-filter-value="${escapeHtml(source.sourceId)}" data-filter-label="${escapeHtml(source.sourceId)}" aria-pressed="false">${escapeHtml(source.sourceId)}</button>
          <span class="status ${source.ok ? '' : 'status--bad'}">${source.ok ? 'OK' : 'Failed'}</span>
        </div>
        <p class="source-meta">${escapeHtml(source.itemCount)} items · latest ${source.lastArticleAt ? escapeHtml(formatDate(source.lastArticleAt)) : 'n/a'} · ${escapeHtml(source.message)}</p>
      </li>`,
    )
    .join('');
  sourcesEl.innerHTML = `
    <p class="eyebrow">Source health</p>
    <h2>${sources.filter((source) => source.ok).length}/${sources.length} sources healthy</h2>
    <ul class="source-list">${items}</ul>
  `;
  bindBriefingFilters();
}

function localDateKey(value) {
  const date = new Date(value);
  const options = { year: 'numeric', month: '2-digit', day: '2-digit' };
  try {
    return localDateKeyParts(date, options);
  } catch {
    return localDateKeyParts(date, { ...options, timeZone: FALLBACK_TIME_ZONE });
  }
}

function localDateKeyParts(date, options) {
  const parts = new Intl.DateTimeFormat('en-GB', options)
    .formatToParts(date)
    .reduce((acc, part) => ({ ...acc, [part.type]: part.value }), {});
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function normalizeManifestPath(path) {
  return String(path || '').replace(/^data\//, '');
}

function articlePathDayKey(path) {
  const match = normalizeManifestPath(path).match(/articles\/(\d{4})\/(\d{2})\/(\d{2})\.json$/);
  return match ? `${match[1]}-${match[2]}-${match[3]}` : null;
}

function briefingPathDayKey(path) {
  const match = normalizeManifestPath(path).match(/briefings\/(\d{4})\/(\d{2})\/(\d{2})\//);
  return match ? `${match[1]}-${match[2]}-${match[3]}` : null;
}

function availableArticleDays(manifest) {
  return Array.from(new Set((manifest.articles || []).map(articlePathDayKey).filter(Boolean))).sort().reverse();
}

function retainedDateRange(availableDays) {
  if (!availableDays.length) return [];
  const newest = new Date(`${availableDays[0]}T00:00:00Z`);
  const oldest = new Date(`${availableDays[availableDays.length - 1]}T00:00:00Z`);
  const days = [];
  for (const date = new Date(newest); date >= oldest; date.setUTCDate(date.getUTCDate() - 1)) {
    days.push(date.toISOString().slice(0, 10));
  }
  return days;
}

function formatDatePickerLabel(dayKey) {
  const date = new Date(`${dayKey}T12:00:00Z`);
  try {
    return new Intl.DateTimeFormat('en-GB', { day: '2-digit', month: 'short' }).format(date);
  } catch {
    return dayKey;
  }
}

function renderArchivePicker(manifest, selectedDayKey, onSelect) {
  const availableDays = availableArticleDays(manifest);
  const availableSet = new Set(availableDays);
  if (!availableDays.length) {
    yesterdayEl.hidden = true;
    yesterdayEl.innerHTML = '';
    return;
  }
  yesterdayEl.hidden = false;

  const days = retainedDateRange(availableDays)
    .map((dayKey) => {
      const isAvailable = availableSet.has(dayKey);
      const isSelected = dayKey === selectedDayKey;
      return `<button class="date-picker__day${isSelected ? ' date-picker__day--selected' : ''}" type="button" data-briefing-day="${escapeHtml(dayKey)}" aria-pressed="${isSelected ? 'true' : 'false'}" ${isAvailable ? '' : 'disabled'}><span>${escapeHtml(formatDatePickerLabel(dayKey))}</span></button>`;
    })
    .join('');
  yesterdayEl.innerHTML = `
    <p class="eyebrow">Archive</p>
    <h2>Browse by date</h2>
    <div class="date-picker" aria-label="Briefing date picker">${days}</div>
    <p id="archiveStatus" class="meta">Choose a retained day to load its articles.</p>
  `;
  yesterdayEl.querySelectorAll('[data-briefing-day]').forEach((button) => {
    button.addEventListener('click', () => onSelect(button.dataset.briefingDay));
  });
}

function setArchiveStatus(message, isError = false) {
  const statusEl = yesterdayEl.querySelector('#archiveStatus');
  if (!statusEl) return;
  statusEl.textContent = message;
  statusEl.classList.toggle('status--bad', isError);
}

async function loadBriefingSetForDay(manifest, latest, currentBriefing, dayKey) {
  const latestPath = normalizeManifestPath(latest.latestBriefingUrl);
  const candidates = (manifest.briefings || [])
    .filter((path) => briefingPathDayKey(path) === dayKey)
    .slice()
    .sort()
    .reverse();
  const briefings = [];
  for (const path of candidates) {
    try {
      const briefing =
        normalizeManifestPath(path) === latestPath
          ? currentBriefing
          : await getJson(resolveDataUrl(path));
      if (briefingPathDayKey(path) === dayKey) briefings.push(briefing);
    } catch {
      // Ignore retained manifest entries whose JSON file is unavailable.
    }
  }
  return briefings.sort((left, right) => new Date(right.generatedAt) - new Date(left.generatedAt));
}

function renderBriefingForDay(appState, briefings, dayKey) {
  const latestForDay = briefings[0];
  const earlierBriefings = briefings.slice(1);
  const seenState = createSeenBriefingState(latestForDay, appState.manifest);
  const isCurrentDay = dayKey === appState.currentDayKey;
  const dayBriefing = todayBriefingView(latestForDay, earlierBriefings, seenState, {
    combinedTitle: isCurrentDay ? 'Today so far' : `${formatDatePickerLabel(dayKey)} updates`,
    latestTitle: isCurrentDay ? 'Latest update' : 'Latest retained update',
  });
  renderBriefing(dayBriefing, seenState);
  observeBriefingItems(seenState);
}

async function selectBriefingDay(appState, dayKey) {
  if (!availableArticleDays(appState.manifest).includes(dayKey)) return;
  setArchiveStatus(`Loading ${formatDatePickerLabel(dayKey)}…`);
  try {
    const briefings = await loadBriefingSetForDay(appState.manifest, appState.latest, appState.currentBriefing, dayKey);
    if (!briefings.length) {
      throw new Error('No briefing was retained for this day.');
    }
    activeBriefingFilter = null;
    renderBriefingForDay(appState, briefings, dayKey);
    renderArchivePicker(appState.manifest, dayKey, (selectedDayKey) => selectBriefingDay(appState, selectedDayKey));
  } catch (error) {
    setArchiveStatus(error.message || 'Could not load that day.', true);
  }
}

async function loadBuildInfo() {
  try {
    return await getJson('build-info.json');
  } catch {
    return {
      buildId: 'dev',
      shortSha: 'dev',
      commitUrl: 'https://github.com/DevSecNinja/wazzup',
      repositoryUrl: 'https://github.com/DevSecNinja/wazzup',
    };
  }
}

async function renderFooter(buildInfo) {
  commitLink.textContent = buildInfo.shortSha || 'dev';
  commitLink.href = buildInfo.commitUrl || buildInfo.repositoryUrl || 'https://github.com/DevSecNinja/wazzup';
  try {
    const repo = await getJson(`https://api.github.com/repos/${REPOSITORY}`);
    const stars = repo.stargazers_count ?? 0;
    starCountText.textContent = `${stars} ${stars === 1 ? 'star' : 'stars'}`;
  } catch {
    starCountText.textContent = 'Star on GitHub';
  }
}

function serviceWorkerVersion(buildInfo) {
  return String(buildInfo?.commitSha || buildInfo?.shortSha || buildInfo?.buildId || 'dev');
}

function serviceWorkerScriptVersion(worker) {
  try {
    return new URL(worker.scriptURL).searchParams.get('v') || '';
  } catch {
    return '';
  }
}

function setupAppUpdateRefresh(registration, buildInfo) {
  if (!refreshButton) return;
  const buildId = serviceWorkerVersion(buildInfo);
  const wasControlled = Boolean(navigator.serviceWorker.controller);
  let refreshing = false;
  const isCurrentBuildWorker = (worker) => serviceWorkerScriptVersion(worker) === buildId;
  const hasRefreshedBuild = () => safeSessionStorageGet(REFRESHED_BUILD_STORAGE_KEY) === buildId;
  const showRefreshButton = (worker) => {
    if (!isCurrentBuildWorker(worker) || hasRefreshedBuild()) return;
    refreshButton.hidden = false;
    refreshButton.textContent = 'Refresh available';
  };
  const refreshPage = () => {
    if (refreshing) return;
    refreshing = true;
    refreshButton.hidden = false;
    refreshButton.textContent = 'Refreshing…';
    window.location.reload();
  };
  refreshButton.addEventListener('click', refreshPage);
  if (registration.waiting) showRefreshButton(registration.waiting);
  registration.addEventListener('updatefound', () => {
    const newWorker = registration.installing;
    if (!newWorker) return;
    newWorker.addEventListener('statechange', () => {
      if (newWorker.state === 'installed' && navigator.serviceWorker.controller) showRefreshButton(newWorker);
    });
  });
  navigator.serviceWorker.addEventListener('controllerchange', () => {
    if (!wasControlled) return;
    if (!isCurrentBuildWorker(navigator.serviceWorker.controller) || hasRefreshedBuild()) return;
    safeSessionStorageSet(REFRESHED_BUILD_STORAGE_KEY, buildId);
    refreshPage();
  });
}

async function registerBackgroundNotifications(registration) {
  if (!registration) return;
  if ('periodicSync' in registration) {
    let status = null;
    try {
      if ('permissions' in navigator && navigator.permissions?.query) {
        status = await navigator.permissions.query({ name: 'periodic-background-sync' });
      }
    } catch {
      status = null;
    }
    try {
      if (status?.state !== 'denied') {
        await registration.periodicSync.register(BACKGROUND_SYNC_TAG, { minInterval: 60 * 60 * 1000 });
        return;
      }
    } catch {
      // Ignore unsupported periodic background sync checks and fall back to open-app notifications.
    }
  }
  if ('sync' in registration) {
    try {
      await registration.sync.register(BACKGROUND_SYNC_TAG);
    } catch {
      // Ignore unsupported one-off background sync registration.
    }
  }
}

function syncLatestBriefing(registration, briefing, latest) {
  const worker = registration?.active || registration?.waiting || registration?.installing;
  if (!worker?.postMessage) return;
  worker.postMessage({
    type: 'sync-latest-briefing',
    latestBriefingUrl: latest.latestBriefingUrl,
    headline: briefing.headline,
  });
}

function supportsBackgroundNotifications(registration) {
  return Boolean(registration && ('periodicSync' in registration || 'sync' in registration));
}

function showUnsupportedNotificationState() {
  notifyButton.hidden = false;
  notifyButton.disabled = true;
  notifyButton.textContent = 'Notifications unavailable';
}

function notificationsDisabledByUser() {
  return safeLocalStorageGet(NOTIFICATIONS_DISABLED_STORAGE_KEY) === '1';
}

function setNotificationsDisabled(disabled) {
  safeLocalStorageSet(NOTIFICATIONS_DISABLED_STORAGE_KEY, disabled ? '1' : '0');
}

async function unregisterBackgroundNotifications(registration) {
  if (!registration || !('periodicSync' in registration) || !registration.periodicSync?.unregister) return;
  try {
    await registration.periodicSync.unregister(BACKGROUND_SYNC_TAG);
  } catch {
    // Ignore browsers that expose periodicSync but do not allow unregistering here.
  }
}

function notificationButtonText(permission, hasBackgroundNotifications, isDisabled) {
  void hasBackgroundNotifications;
  if (permission === 'granted') {
    return isDisabled ? 'Enable notifications' : 'Disable notifications';
  }
  if (permission === 'denied') return 'Notifications unavailable';
  return 'Enable notifications';
}

function updateNotificationButton(permission, hasBackgroundNotifications) {
  notifyButton.hidden = false;
  notifyButton.disabled = permission === 'denied';
  notifyButton.textContent = notificationButtonText(permission, hasBackgroundNotifications, notificationsDisabledByUser());
}

async function enableNotifications(registration, briefing, latest) {
  if (!('Notification' in window) || !registration?.showNotification) {
    showUnsupportedNotificationState();
    return;
  }
  const hasBackgroundNotifications = supportsBackgroundNotifications(registration);
  updateNotificationButton(Notification.permission, hasBackgroundNotifications);
  if (Notification.permission === 'granted' && !notificationsDisabledByUser() && hasBackgroundNotifications) {
    await registerBackgroundNotifications(registration);
  }
  notifyButton.addEventListener('click', async () => {
    if (Notification.permission === 'granted') {
      const disabled = !notificationsDisabledByUser();
      setNotificationsDisabled(disabled);
      if (disabled) {
        await unregisterBackgroundNotifications(registration);
      } else if (hasBackgroundNotifications) {
        await registerBackgroundNotifications(registration);
      }
      updateNotificationButton(Notification.permission, hasBackgroundNotifications);
      if (!disabled) syncLatestBriefing(registration, briefing, latest);
      return;
    }

    const permission = await Notification.requestPermission();
    if (permission === 'granted') setNotificationsDisabled(false);
    updateNotificationButton(permission, hasBackgroundNotifications);
    if (permission === 'granted' && hasBackgroundNotifications) {
      await registerBackgroundNotifications(registration);
    }
    if (permission === 'granted') {
      syncLatestBriefing(registration, briefing, latest);
    }
  });

  const storageKey = 'wazzup:lastBriefingUrl';
  const previous = localStorage.getItem(storageKey);
  if (previous && previous !== latest.latestBriefingUrl && Notification.permission === 'granted' && !notificationsDisabledByUser()) {
    registration.showNotification('Wazzup news update', {
      body: briefing.headline,
      icon: 'icons/icon-192.png',
      badge: 'icons/icon-192.png',
      tag: 'wazzup-hourly-update',
    });
  }
  localStorage.setItem(storageKey, latest.latestBriefingUrl);
  if (Notification.permission === 'granted' && !notificationsDisabledByUser()) {
    syncLatestBriefing(registration, briefing, latest);
  }
}

async function main() {
  try {
    const [latest, buildInfo] = await Promise.all([getJson('data/latest.json'), loadBuildInfo()]);
    const [briefing, status, manifest] = await Promise.all([
      getJson(resolveDataUrl(latest.latestBriefingUrl)),
      getJson('data/sources/status.json'),
      getJson('data/manifest.json'),
    ]);
    const currentDayKey = articlePathDayKey(latest.latestArticlesUrl) || localDateKey(briefing.generatedAt);
    const appState = { latest, manifest, currentBriefing: briefing, currentDayKey };
    const currentDayBriefings = await loadBriefingSetForDay(manifest, latest, briefing, currentDayKey);
    renderHero(briefing);
    renderStaleNotice(latest.generatedAt, briefing.timezone);
    window.setInterval(() => renderStaleNotice(latest.generatedAt, briefing.timezone), STALE_NOTICE_REFRESH_MS);
    renderBriefingForDay(appState, currentDayBriefings.length ? currentDayBriefings : [briefing], currentDayKey);
    renderArchivePicker(manifest, currentDayKey, (selectedDayKey) => selectBriefingDay(appState, selectedDayKey));
    window.addEventListener('scroll', scheduleSeenPositionCheck, { passive: true });
    window.addEventListener('resize', scheduleSeenPositionCheck);
    window.addEventListener('wheel', resumeSeenPositionChecksAfterInput, { passive: true });
    window.addEventListener('touchmove', resumeSeenPositionChecksAfterInput, { passive: true });
    window.addEventListener('keydown', resumeSeenPositionChecksAfterInput);
    renderSources(status);
    await renderFooter(buildInfo);
    if ('serviceWorker' in navigator) {
      const registration = await navigator.serviceWorker.register(`sw.js?v=${encodeURIComponent(serviceWorkerVersion(buildInfo))}`, { updateViaCache: 'none' });
      setupAppUpdateRefresh(registration, buildInfo);
      await registration.update();
      await enableNotifications(registration, briefing, latest);
    }
  } catch (error) {
    heroHeadlineEl.textContent = 'Briefing unavailable';
    heroSummaryEl.textContent = 'The latest briefing could not be loaded. Try again after the next scheduled run.';
    if (heroMetaEl) heroMetaEl.textContent = '';
    briefingEl.innerHTML = `<p class="eyebrow">Error</p><h2>Could not load briefing</h2><p class="meta">${escapeHtml(error.message)}</p>`;
    sourcesEl.innerHTML = '<p class="eyebrow">Source health</p><h2>Unavailable</h2>';
    yesterdayEl.innerHTML = '<p class="eyebrow">Yesterday</p><h2>Unavailable</h2>';
  }
}

main();
