// A real click and an advancing elapsed-clock on the newly received attachment.
// This proves client playback progression, not speaker audibility or server SHA.
const ATTRS = new Set(['textContent', 'aria-label', 'aria-valuetext', 'title', 'value']);
const FIELDS = ['audio_play_selector', 'audio_pause_selector', 'audio_elapsed_selector'];

export function playbackConfig(target) {
  const selectors = FIELDS.map(key => {
    const value = target?.[key];
    // CSS selectors scoped by the *attachment element*; no arbitrary script,
    // XPath ancestor escape or Playwright locators that can leave that element.
    if (typeof value !== 'string' || !value.trim() || /xpath=|\/\/|>>|:scope\s*[+~]/i.test(value)) {
      throw new Error('LIVE_AUDIO_RELATIVE_SELECTOR_REQUIRED: ' + key);
    }
    return value.trim();
  });
  if (new Set(selectors).size !== 3) throw new Error('LIVE_AUDIO_DISTINCT_PLAYBACK_LOCATORS_REQUIRED');
  const attr = target.audio_elapsed_attribute;
  if (!ATTRS.has(attr)) throw new Error('LIVE_AUDIO_ELAPSED_ATTRIBUTE_REQUIRED');
  return { play: selectors[0], pause: selectors[1], elapsed: selectors[2], attr };
}

export function positionSeconds(value) {
  if (typeof value !== 'string' || !/^(?:[0-9]{1,3}:)?[0-9]{1,3}:[0-5][0-9]$/.test(value.trim())) return null;
  const parts = value.trim().split(':').map(Number);
  if (parts.length === 3 && parts[1] >= 60) return null;
  return parts.reduce((total, part) => total * 60 + part, 0);
}

async function uniqueChild(attachment, selector) {
  const elements = await attachment.$$(selector);
  const visible = [];
  for (const element of elements) {
    // Explicit DOM containment even if a selector engine returns a parent or
    // sibling. A detached/replaced message cannot become the proof target.
    const contained = await attachment.evaluate((root, child) => root.isConnected && root !== child && root.contains(child), element);
    if (contained && await element.isVisible()) visible.push(element);
  }
  if (visible.length > 1) throw new Error('LIVE_AUDIO_PLAYBACK_LOCATOR_AMBIGUOUS');
  return visible[0] || null;
}

export async function newAudioAttachment(locator, previous, { now = Date.now, sleep, timeout = 90_000 }) {
  const deadline = now() + timeout;
  while (now() < deadline) {
    const current = await locator.elementHandles();
    if (current.length > previous.length) {
      const fresh = [];
      for (const item of current) {
        if (!await item.isVisible()) continue;
        let existed = false;
        for (const old of previous) {
          if (await item.evaluate((element, other) => element === other, old)) { existed = true; break; }
        }
        if (!existed) fresh.push(item);
      }
      if (fresh.length > 1) throw new Error('LIVE_AUDIO_NEW_ATTACHMENT_AMBIGUOUS');
      if (fresh.length === 1) return fresh[0];
    }
    await sleep(500);
  }
  throw new Error('LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED');
}

export async function proveAudioPlayback(attachment, target, { now = Date.now, sleep, timeout = 25_000 }) {
  const config = playbackConfig(target);
  const position = async () => {
    const element = await uniqueChild(attachment, config.elapsed);
    if (!element) return null;
    return positionSeconds(config.attr === 'textContent' ? await element.textContent() : await element.getAttribute(config.attr));
  };
  const start = await uniqueChild(attachment, config.play);
  const baseline = await position();
  if (!start || baseline === null || baseline > 2 || await uniqueChild(attachment, config.pause)) {
    throw new Error('LIVE_AUDIO_FRESH_STOPPED_PLAYER_NOT_PROVEN');
  }
  await start.click();
  const started = now();
  let last = baseline;
  let advances = 0;
  let proven = false;
  try {
    while (now() - started < timeout) {
      const elapsedMs = now() - started;
      if (await uniqueChild(attachment, config.pause)) {
        const current = await position();
        if (current !== null) {
          if (current < last || current - baseline > elapsedMs / 1000 + 2) throw new Error('LIVE_AUDIO_ELAPSED_CLOCK_INVALID');
          if (current > last) { last = current; advances++; }
          if (current - baseline >= 3 && advances >= 2 && elapsedMs >= 2500) { proven = true; break; }
        }
      }
      await sleep(500);
    }
    if (!proven) throw new Error('LIVE_AUDIO_PLAYBACK_PROGRESS_NOT_PROVEN');
  } finally {
    try {
      const pause = await uniqueChild(attachment, config.pause);
      if (pause) await pause.click();
    } catch { /* Do not hide original failure; successful playback still must prove stop. */ }
  }
  const deadline = now() + 5000;
  while (now() < deadline) {
    if (!await uniqueChild(attachment, config.pause) && await uniqueChild(attachment, config.play)) return;
    await sleep(500);
  }
  throw new Error('LIVE_AUDIO_PLAYER_STOP_NOT_PROVEN');
}
