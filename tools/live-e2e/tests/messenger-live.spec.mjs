import fs from 'node:fs';
import path from 'node:path';
import { chromium, expect, test } from '@playwright/test';
import { candidateChallenge, expectedCandidateSha, publicMenuFragments } from '../candidate-evidence.mjs';
import { playbackConfig, newAudioAttachment, proveAudioPlayback } from '../playback-evidence.mjs';

import { replyEvidenceConfig, readMessageRows, proveReply, freshRows, normalized } from '../reply-evidence.mjs';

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
    replyEvidenceConfig(parsed[platform]);
    if (EXERCISE_AUDIO) playbackConfig(parsed[platform]);
  }
  return parsed;
}

const contexts = new WeakMap();
function assertRoute(page) {
  const state=contexts.get(page);
  if(!state || new URL(page.url()).href!==state.route)throw new Error('LIVE_CHAT_TARGET_MISMATCH');
  return state;
}
async function snapshot(page) {
  const state=assertRoute(page);
  const rows=await page.evaluate(readMessageRows,state.config);
  assertRoute(page);
  return rows;
}
async function composer(page) {
  const {config}=assertRoute(page);
  const input=page.locator(config.composer_selector).filter({visible:true});
  await input.first().waitFor({timeout:20_000});
  if(await input.count()!==1)throw new Error('LIVE_COMPOSER_NOT_UNIQUE');
  return input;
}
async function waitForNewFragment(page,before,expected,timeoutMs=45_000,action={}) {
  const deadline=Date.now()+timeoutMs;
  while(Date.now()<deadline){
    const current=await snapshot(page);
    const reply=proveReply(before,current,expected,action);
    if(reply){assertRoute(page).lastReply=reply;return reply;}
    await page.waitForTimeout(750);
  }
  throw new Error('LIVE_REPLY_TIMEOUT: expected fresh incoming message or selected-card edit');
}
async function sendText(page,text) {
  const input=await composer(page);
  assertRoute(page);
  await input.click();await input.fill('');await input.fill(text);await input.press('Enter');
  return {command:text};
}
async function selectedRow(page) {
  const state=assertRoute(page),accepted=state.lastReply;
  if(!accepted)return null;
  const row=(await snapshot(page)).find(r=>r.id===accepted.id&&r.direction==='in'&&r.text===accepted.text&&r.visible);
  if(!row)return null;
  const root=page.locator(state.config.chat_selector).filter({visible:true});
  if(await root.count()!==1)throw new Error('LIVE_REPLY_CHAT_ROOT_NOT_UNIQUE');
  const locator=root.locator(state.config.message_selector).nth(row.index);
  if(await locator.getAttribute(state.config.message_id_attribute)!==row.id)throw new Error('LIVE_REPLY_SELECTED_ROW_CHANGED');
  return {id:row.id,locator};
}
async function clickVisibleLabel(page,labels) {
  const selected=await selectedRow(page);
  if(!selected)return null;
  const controls=selected.locator.locator('button,[role="button"],[role="menuitem"]');
  for(const label of labels){
    const matches=[];
    for(const element of await controls.elementHandles()){
      if(!await element.isVisible())continue;
      const name=await element.evaluate(el=>({text:el.innerText,label:el.getAttribute('aria-label')}));
      if([name.text,name.label].some(value=>normalized(value)===normalized(label)))matches.push(element);
    }
    if(matches.length>1)throw new Error('LIVE_REPLY_CONTROL_AMBIGUOUS');
    if(matches.length===1){
      assertRoute(page);
      if(await selected.locator.getAttribute(assertRoute(page).config.message_id_attribute)!==selected.id)throw new Error('LIVE_REPLY_SELECTED_ROW_CHANGED');
      await matches[0].click();return {clickedId:selected.id};
    }
  }
  return null;
}
async function action(page,labels,fallbackCommand,expected) {
  const before=await snapshot(page);
  const performed=await clickVisibleLabel(page,labels)||await sendText(page,fallbackCommand);
  return await waitForNewFragment(page,before,expected,45_000,performed);
}
async function proveCandidateChat(page,expected) {
  const challenge=candidateChallenge(expected);
  const before=await snapshot(page);
  const performed=await sendText(page,challenge.request);
  await waitForNewFragment(page,before,{exact:challenge.reply},45_000,{...performed,allowEmptyBaseline:true});
}
async function resetToMenu(page) {
  const before=await snapshot(page);
  const performed=await sendText(page,'/start');
  await waitForNewFragment(page,before,[['Главное меню','Выберите маршрут'],['Добро пожаловать в Метротерапию','Выберите действие'],['Главное меню Метротерапии','Выберите действие']],45_000,performed);
}

async function runSafePublicJourney(page, platform) {
  await resetToMenu(page);

  await action(page, ['🧠 Настройки', 'Настройки'], 'settings', publicMenuFragments(platform, 'settings'));
  await resetToMenu(page);

  await action(page, ['📣 Посоветовать', 'Посоветовать'], 'share', platform === 'telegram' ? [['Куда хотите','Метротерапию']] : [['Поделиться Метротерапией','Текст для пересылки']]);
  await resetToMenu(page);

  await action(page, ['📈 Мой прогресс', 'Мой прогресс'], 'progress', publicMenuFragments(platform, 'progress'));
  await resetToMenu(page);

  await action(page, ['🌤 Погода', 'Погода'], 'weather', platform === 'telegram' ? [['Погода','геолокацию']] : [['Погода','указать город']]);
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
    return clicked;
  }
  return await sendText(page, String(value));
}

async function confirmDone(page, platform) {
  const clicked = await clickVisibleLabel(page, ['✅ Прослушал', 'Прослушал']);
  if (clicked) return clicked;
  if (platform === 'telegram') throw new Error('TELEGRAM_DONE_BUTTON_MISSING');
  return await sendText(page, 'done');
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
    const zone = lastTimezoneName(assertRoute(page).lastReply.text);
    const sendAt = hhmmInZone(zone, 2);
    let before = await snapshot(page);
    const performed=await sendText(page, sendAt);
    await waitForNewFragment(page, before, ['пришлю шкалу состояния', 'пришлю демо-транс', 'напомню'],45_000,performed);
    before = await snapshot(page);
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

  const audioLocator = page.locator(assertRoute(page).config.chat_selector).filter({visible:true}).locator(audioSelector);
  const previousAudio = await audioLocator.elementHandles();
  let before = await snapshot(page);
  let performed=await chooseScore(page, platform, 0);
  await waitForNewFragment(page, before, ['аудио', 'аудиотранс', 'Прослушал'], 90_000,performed);
  const timing = { sleep: ms => page.waitForTimeout(ms) };
  const attachment = await newAudioAttachment(audioLocator, previousAudio, timing);
  const config=assertRoute(page).config;
  const attachmentId=await attachment.evaluate((el,c)=>el.closest(c.message_selector)?.getAttribute(c.message_id_attribute),config);
  if(!freshRows(before,await snapshot(page),performed).some(row=>row.id===attachmentId))throw new Error('LIVE_AUDIO_FRESH_INCOMING_MESSAGE_NOT_PROVEN');
  await proveAudioPlayback(attachment, target, timing);

  before = await snapshot(page);
  performed=await confirmDone(page, platform);
  await waitForNewFragment(page, before, ['ПОСЛЕ', 'после прослушивания'], 60_000,performed);

  before = await snapshot(page);
  performed=await chooseScore(page, platform, 0);
  await waitForNewFragment(page, before, ['сохранил', 'изменение состояния', 'Главное меню'], 60_000,performed);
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
      const target=targets[platform];
      await page.waitForURL(new URL(target.url).href,{timeout:20_000});
      contexts.set(page,{route:new URL(target.url).href,config:replyEvidenceConfig(target)});
      await composer(page);
      await snapshot(page);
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
