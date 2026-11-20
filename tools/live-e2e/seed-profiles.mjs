import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline/promises';
import { stdin as input, stdout as output } from 'node:process';
import { chromium } from '@playwright/test';

const liveHome = process.env.METRO_LIVE_HOME || 'C:\\metrotherapy-e2e';
const profileRoot = process.env.METRO_LIVE_PROFILE_ROOT || path.join(liveHome, 'profiles');
const targetsFile = process.env.METRO_LIVE_TARGETS || path.join(liveHome, 'live-targets.json');
const channel = process.env.METRO_LIVE_BROWSER_CHANNEL || 'msedge';

const initialTargets = {
  telegram: 'https://web.telegram.org/k/#@metrotherapybot',
  vk: 'https://vk.com/im?sel=-238191212',
  max: 'https://max.ru/id525819954686_bot',
};

const composerSelectors = [
  '.input-message-input[contenteditable="true"]',
  '[contenteditable="true"][role="textbox"]',
  'textarea',
  '[contenteditable="true"]',
];

async function pageWithComposer(context) {
  for (const page of [...context.pages()].reverse()) {
    for (const selector of composerSelectors) {
      const locator = page.locator(selector);
      const count = await locator.count().catch(() => 0);
      for (let i = count - 1; i >= 0; i -= 1) {
        if (await locator.nth(i).isVisible().catch(() => false)) return page;
      }
    }
  }
  return null;
}

async function seedOne(platform, rl) {
  const profileDir = path.join(profileRoot, platform);
  fs.mkdirSync(profileDir, { recursive: true });
  const context = await chromium.launchPersistentContext(profileDir, {
    channel,
    headless: false,
    viewport: null,
    locale: 'ru-RU',
  });
  try {
    const page = context.pages()[0] || await context.newPage();
    await page.goto(initialTargets[platform], { waitUntil: 'domcontentloaded', timeout: 60_000 });
    output.write('\n[' + platform + '] Войдите в тестовый аккаунт, откройте чат Метротерапии и убедитесь, что видно поле ввода.\n');
    output.write('Коды подтверждения и пароли вводите только в самом мессенджере, не в консоль.\n');
    await rl.question('Когда чат Метротерапии открыт, нажмите Enter здесь: ');
    const active = await pageWithComposer(context);
    if (!active) throw new Error('AUTH_SEED_FAILED: composer not found for ' + platform);
    return active.url();
  } finally {
    await context.close();
  }
}

fs.mkdirSync(liveHome, { recursive: true });
fs.mkdirSync(profileRoot, { recursive: true });
const rl = readline.createInterface({ input, output });
const targets = {};
try {
  for (const platform of ['telegram', 'vk', 'max']) {
    targets[platform] = {
      url: await seedOne(platform, rl),
      // Override per messenger if its native audio bubble uses another selector.
      // The live gate checks for a *new attachment*, not text claiming audio sent.
      audio_selector: 'audio, [data-testid*="audio"], [class*="audio-message"]',
    };
    output.write('[' + platform + '] session saved.\n');
  }
} finally {
  rl.close();
}
fs.writeFileSync(targetsFile, JSON.stringify(targets, null, 2) + '\n', { encoding: 'utf8' });
output.write('LIVE_E2E_AUTH_SEEDED targets=' + targetsFile + '\n');
