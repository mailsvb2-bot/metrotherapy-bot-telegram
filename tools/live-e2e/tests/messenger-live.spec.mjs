import fs from 'node:fs';
import path from 'node:path';
import { chromium, expect, test } from '@playwright/test';
import { candidateChallenge, expectedCandidateSha, publicMenuFragments } from '../candidate-evidence.mjs';
import { playbackConfig, newAudioAttachment, proveAudioPlayback } from '../playback-evidence.mjs';

const LIVE_HOME = process.env.METRO_LIVE_HOME || 'C:\\metrotherapy-e2e';
const TARGETS_FILE = process.env.METRO_LIVE_TARGETS || path.join(LIVE_HOME, 'live-targets.json');
const PROFILE_ROOT = process.env.METRO_LIVE_PROFILE_ROOT || path.join(LIVE_HOME, 'profiles');
const BROWSER_CHANNEL = process.env.METRO_LIVE_BROWSER_CHANNEL || 'msedge';
const EXERCISE_AUDIO = process.env.METRO_LIVE_EXERCISE_AUDIO === '1';

function readTargets() {
  if (!fs.existsSync(TARGETS_FILE)) {
    throw new Error('LIVE_E2E_NOT_BOOTSTRAPPED: live-targets.json is missing');
  }
  const parsed = JSON.parse(fs.readFileSync(TARGETS_FILE, 'utf8'));
  for (const platform of ['telegram', 'vk', 'max']) {
    if (!parsed?.[platform]?.url) {
      throw new Error('LIVE_E2E_NOT_BOOTSTRAPPED: missing target URL for ' + platform);
    }
    if (EXERCISE_AUDIO) playbackConfig(parsed[platform]);
  }
  return parsed;
}

async function firstVisible(page, selectors, timeoutMs = 20_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    for (const selector of selectors) {
      const locator = page.locator(selector);
      const count = await locator.count().catch(() => 0);
      for (let i = count - 1; i >= 0; i -= 1) {
        const item = locator.nth(i);
        if (await item.isVisible().catch(() => false)) return item;
      }
    }
    await page.waitForTimeout(500);
  }
  return null;
}

const COMPOSERS = [
  '.input-message-input[contenteditable="true"]',
  '[contenteditable="true"][role="textbox"]',
  'textarea',
  '[contenteditable="true"]',
  '[contenteditable="plaintext-only"]',
  '[role="textbox"][contenteditable]',
];

async function composer(page) {
  const found = await firstVisible(page, COMPOSERS);
  if (!found) throw new Error('AUTH_REQUIRED_OR_UI_CHANGED: message composer not found');
  return found;
}

function occurrences(haystack, needle) {
  if (!needle) return 0;
  const h = String(haystack || '').toLocaleLowerCase('ru-RU');
  const n = String(needle).toLocaleLowerCase('ru-RU');
  let count = 0;
  let at = 0;
  while ((at = h.indexOf(n, at)) !== -1) {
    count += 1;
    at += n.length;
  }
  return count;
}

async function bodyText(page) {
  return await page.locator('body').innerText().catch(() => '');
}

async function waitForNewFragment(page, before, fragments, timeoutMs = 45_000) {
  const baseline = new Map(fragments.map((f) => [f, occurrences(before, f)]));
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const current = await bodyText(page);
    for (const fragment of fragments) {
      if (occurrences(current, fragment) > (baseline.get(fragment) || 0)) return fragment;
    }
    await page.waitForTimeout(750);
  }
  throw new Error('LIVE_REPLY_TIMEOUT: expected one of ' + fragments.join(' | '));
}

async function sendText(page, text) {
  const input = await composer(page);
  await input.click();
  await input.fill('');
  await input.fill(text);
  await input.press('Enter');
}

async function clickVisibleLabel(page, labels) {
  for (const label of labels) {
    const candidates = [
      page.getByRole('button', { name: label, exact: true }),
      page.locator('[role="button"]').filter({ hasText: label }),
      page.locator('button').filter({ hasText: label }),
    ];
    for (const candidate of candidates) {
      const count = await candidate.count().catch(() => 0);
      for (let i = count - 1; i >= 0; i -= 1) {
        const item = candidate.nth(i);
        if (await item.isVisible().catch(() => false)) {
          await item.click();
          return true;
        }
      }
    }
  }
  return false;
}

async function action(page, labels, fallbackCommand, expected) {
  const before = await bodyText(page);
  const clicked = await clickVisibleLabel(page, labels);
  if (!clicked) await sendText(page, fallbackCommand);
  return await waitForNewFragment(page, before, expected);
}

async function proveCandidateChat(page, expected) {
  const challenge = candidateChallenge(expected);
  const before = await bodyText(page);
  await sendText(page, challenge.request);
  await waitForNewFragment(page, before, [challenge.reply], 45_000);
}

async function resetToMenu(page) {
  const before = await bodyText(page);
  await sendText(page, '/start');
  await waitForNewFragment(page, before, ['Главное меню', 'Метротерап', 'бесплатная практика']);
}

async function runSafePublicJourney(page, platform) {
  await resetToMenu(page);

  await action(page, ['🧠 Настройки', 'Настройки'], 'settings', publicMenuFragments(platform, 'settings'));
  await resetToMenu(page);

  await action(page, ['📣 Посоветовать', 'Посоветовать'], 'share', ['Поделиться', 'Куда хотите', 'Посоветовать']);
  await resetToMenu(page);

  await action(page, ['📈 Мой прогресс', 'Мой прогресс'], 'progress', publicMenuFragments(platform, 'progress'));
  await resetToMenu(page);

  await action(page, ['🌤 Погода', 'Погода'], 'weather', ['Погода']);
  await resetToMenu(page);

  await action(page, ['💳 Тарифы', 'Тарифы'], 'pay', publicMenuFragments(platform, 'pay'));
  await resetToMenu(page);

  await action(page, ['🎁 Подарить', 'Подарить'], 'gift', publicMenuFragments(platform, 'gift'));
  await resetToMenu(page);

  await action(page, ['🔐 Полный маршрут', 'Полный маршрут'], 'full', ['Полный маршрут']);
  await resetToMenu(page);
}

function lastTimezoneName(text) {
  const matches = [...String(text || '').matchAll(/Часовой пояс:\s*([A-Za-z_+-]+\/[A-Za-z_+-]+)/g)];
  return matches.length ? matches[matches.length - 1][1] : 'Europe/Moscow';
}

function hhmmInZone(zone, plusMinutes) {
  const target = new Date(Date.now() + plusMinutes * 60_000);
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: zone,
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(target);
  const hour = parts.find((part) => part.type === 'hour')?.value;
  const minute = parts.find((part) => part.type === 'minute')?.value;
  if (!hour || !minute) throw new Error('LIVE_TIMEZONE_FORMAT_FAILED');
  return hour + ':' + minute;
}

async function chooseScore(page, platform, value) {
  if (platform === 'telegram') {
    const clicked = await clickVisibleLabel(page, [String(value)]);
    if (!clicked) throw new Error('TELEGRAM_SCORE_BUTTON_MISSING');
    return;
  }
  await sendText(page, String(value));
}

async function confirmDone(page, platform) {
  const clicked = await clickVisibleLabel(page, ['✅ Прослушал', 'Прослушал']);
  if (clicked) return;
  if (platform === 'telegram') throw new Error('TELEGRAM_DONE_BUTTON_MISSING');
  await sendText(page, 'done');
}

async function runAudioJourney(page, platform, target) {
  // Evidence of an actual newly received audio attachment is mandatory.
  // A text response saying "audio sent" is not enough.
  const audioSelector = target?.audio_selector;
  if (typeof audioSelector !== 'string' || !audioSelector.trim()) {
    throw new Error('LIVE_AUDIO_SELECTOR_MISSING: ' + platform + ' in live-targets.json');
  }
  await resetToMenu(page);
  await action(
    page,
    ['🌿 Попробовать бесплатно', '🟢 Сначала бесплатная практика', 'Попробовать бесплатно'],
    'demo',
    ['Бесплатная практика'],
  );

  if (platform === 'telegram') {
    await action(
      page,
      ['🚗 Практика на утро / дорогу', 'Практика на утро / дорогу'],
      'demo_work',
      ['Укажите местное время'],
    );
    const zone = lastTimezoneName(await bodyText(page));
    const sendAt = hhmmInZone(zone, 2);
    let before = await bodyText(page);
    await sendText(page, sendAt);
    await waitForNewFragment(page, before, ['пришлю шкалу состояния', 'пришлю демо-транс', 'напомню']);
    before = await bodyText(page);
    await waitForNewFragment(
      page,
      before,
      ['оцените своё состояние', 'Перед прослушиванием', 'оцените состояние'],
      240_000,
    );
  } else {
    await action(
      page,
      ['🚗 Практика на утро / дорогу', 'Практика на утро / дорогу'],
      'demo_work',
      ['оцените состояние', 'Перед'],
    );
  }

  const audioLocator = page.locator(audioSelector);
  const previousAudio = await audioLocator.elementHandles();
  let before = await bodyText(page);
  await chooseScore(page, platform, 0);
  await waitForNewFragment(page, before, ['аудио', 'аудиотранс', 'Прослушал'], 90_000);
  const timing = { sleep: ms => page.waitForTimeout(ms) };
  const attachment = await newAudioAttachment(audioLocator, previousAudio, timing);
  await proveAudioPlayback(attachment, target, timing);

  before = await bodyText(page);
  await confirmDone(page, platform);
  await waitForNewFragment(page, before, ['ПОСЛЕ', 'после прослушивания'], 60_000);

  before = await bodyText(page);
  await chooseScore(page, platform, 0);
  await waitForNewFragment(page, before, ['сохранил', 'изменение состояния', 'Главное меню'], 60_000);
}

for (const platform of ['telegram', 'vk', 'max']) {
  test('live ' + platform + ': real client public journey', async () => {
    const targets = readTargets();
    const candidate = expectedCandidateSha(targets);
    const profileDir = path.join(PROFILE_ROOT, platform);
    fs.mkdirSync(profileDir, { recursive: true });

    const context = await chromium.launchPersistentContext(profileDir, {
      channel: BROWSER_CHANNEL,
      headless: true,
      viewport: { width: 1440, height: 1000 },
      locale: 'ru-RU',
    });
    try {
      const pages = context.pages();
      const page = pages[0] || await context.newPage();
      await page.goto(targets[platform].url, { waitUntil: 'domcontentloaded', timeout: 60_000 });
      if (platform === 'max') {
        // MAX may initially redirect a persisted numeric chat URL to the
        // chat list. Select the configured exact visible title only, then
        // require the original chat path before sending the candidate nonce.
        const expected = new URL(targets[platform].url);
        await page.waitForTimeout(3000);
        if (new URL(page.url()).origin !== expected.origin) throw new Error('LIVE_CHAT_ORIGIN_MISMATCH');
        if (new URL(page.url()).pathname !== expected.pathname) {
          const title = targets[platform].chat_title;
          if (typeof title !== 'string' || !title.trim()) throw new Error('MAX_CHAT_TITLE_REQUIRED');
          const chat = page.getByText(title, { exact: true });
          await chat.waitFor({ timeout: 15_000 });
          if (await chat.count() !== 1) throw new Error('MAX_CHAT_TITLE_AMBIGUOUS');
          await chat.click();
          await page.waitForURL(url => url.origin === expected.origin && url.pathname === expected.pathname, { timeout: 15_000 });
        }
      }
      await composer(page);
      if (candidate) await proveCandidateChat(page, candidate);
      await runSafePublicJourney(page, platform);
      if (EXERCISE_AUDIO) await runAudioJourney(page, platform, targets[platform]);
      if (candidate) {
        await proveCandidateChat(page, candidate);
        console.log('LIVE_CANDIDATE_CHAT_PROOF platform=' + platform + ' sha=' + candidate);
      }
      await expect(page.locator('body')).toBeVisible();
      console.log('LIVE_MESSENGER_OK platform=' + platform + ' audio=' + Number(EXERCISE_AUDIO));
    } finally {
      await context.close();
    }
  });
}
