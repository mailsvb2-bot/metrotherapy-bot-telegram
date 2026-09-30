import fs from 'node:fs';
import path from 'node:path';
import { chromium, expect, test } from '@playwright/test';

const LIVE_HOME = process.env.METRO_LIVE_HOME || 'C:\\metrotherapy-e2e';
const TARGETS_FILE = process.env.METRO_LIVE_TARGETS || path.join(LIVE_HOME, 'live-targets.json');
const PROFILE_ROOT = process.env.METRO_LIVE_PROFILE_ROOT || path.join(LIVE_HOME, 'profiles');
const BROWSER_CHANNEL = process.env.METRO_LIVE_BROWSER_CHANNEL || 'msedge';

function readTargets() {
  if (!fs.existsSync(TARGETS_FILE)) {
    throw new Error('LIVE_E2E_NOT_BOOTSTRAPPED: live-targets.json is missing');
  }
  const parsed = JSON.parse(fs.readFileSync(TARGETS_FILE, 'utf8'));
  for (const platform of ['telegram', 'vk', 'max']) {
    if (!parsed?.[platform]?.url) {
      throw new Error(`LIVE_E2E_NOT_BOOTSTRAPPED: missing target URL for ${platform}`);
    }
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
  throw new Error(`LIVE_REPLY_TIMEOUT: expected one of ${fragments.join(' | ')}`);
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

async function resetToMenu(page) {
  const before = await bodyText(page);
  await sendText(page, '/start');
  await waitForNewFragment(page, before, ['Главное меню', 'Метротерап', 'бесплатная практика']);
}

async function runPublicJourney(page) {
  await resetToMenu(page);

  await action(page, ['🧠 Настройки', 'Настройки'], 'settings', ['Настройки канала']);
  await resetToMenu(page);

  await action(page, ['📣 Посоветовать', 'Посоветовать'], 'share', ['Поделиться', 'Куда хотите', 'Посоветовать']);
  await resetToMenu(page);

  await action(page, ['📈 Мой прогресс', 'Мой прогресс'], 'progress', ['прогресс', 'Прогресс']);
  await resetToMenu(page);

  await action(page, ['🌤 Погода', 'Погода'], 'weather', ['Погода']);
  await resetToMenu(page);

  await action(page, ['💳 Тарифы', 'Тарифы'], 'pay', ['Тарифы Метротерапии']);
  await resetToMenu(page);

  await action(page, ['🎁 Подарить', 'Подарить'], 'gift', ['Подарить Метротерапию', 'кому']);
  await resetToMenu(page);

  await action(page, ['🔐 Полный маршрут', 'Полный маршрут'], 'full', ['Полный маршрут']);
  await resetToMenu(page);

  await action(
    page,
    ['🌿 Попробовать бесплатно', '🟢 Сначала бесплатная практика', 'Попробовать бесплатно'],
    'demo',
    ['Бесплатная практика'],
  );
  await action(
    page,
    ['🚗 Практика на утро / дорогу', 'Практика на утро / дорогу'],
    'demo_work',
    ['оцените состояние', 'Перед'],
  );

  let before = await bodyText(page);
  await sendText(page, '0');
  await waitForNewFragment(page, before, ['аудио', 'аудиотранс', 'Прослушал'], 60_000);

  before = await bodyText(page);
  const clickedDone = await clickVisibleLabel(page, ['✅ Прослушал', 'Прослушал']);
  if (!clickedDone) await sendText(page, 'done');
  await waitForNewFragment(page, before, ['ПОСЛЕ', 'после прослушивания']);

  before = await bodyText(page);
  await sendText(page, '0');
  await waitForNewFragment(page, before, ['сохранил', 'изменение состояния', 'Главное меню']);
}

for (const platform of ['telegram', 'vk', 'max']) {
  test(`live ${platform}: real client public journey`, async () => {
    const targets = readTargets();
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
      await composer(page);
      await runPublicJourney(page);
      await expect(page.locator('body')).toBeVisible();
      console.log(`LIVE_MESSENGER_OK platform=${platform}`);
    } finally {
      await context.close();
    }
  });
}
