import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { candidateChallenge, expectedCandidateSha, candidateSeedPlan, publicMenuFragments } from './candidate-evidence.mjs';
const sha = 'a'.repeat(40);
const fixture = {environment:'isolated-candidate',release_sha:sha};
const env = {METRO_LIVE_EXPECTED_SHA:sha,METRO_LIVE_TARGETS:'stage.json',METRO_LIVE_PROFILE_ROOT:'stage-profiles',METRO_LIVE_EXERCISE_AUDIO:'1'};
test('historical device run is not candidate evidence',()=>assert.equal(expectedCandidateSha({},{}),null));
test('candidate requires explicit isolated stage chats, profiles, audio and exact SHA',()=>{
  assert.equal(expectedCandidateSha(fixture,env),sha);
  for(const [cfg,extra] of [[{},{}],[{...fixture,release_sha:'b'.repeat(40)},{}],[fixture,{METRO_LIVE_PROFILE_ROOT:''}],[fixture,{METRO_LIVE_TARGETS:''}],[fixture,{METRO_LIVE_EXERCISE_AUDIO:'0'}],[fixture,{GITHUB_SHA:'b'.repeat(40)}],[fixture,{METRO_LIVE_EXPECTED_SHA:'0'.repeat(40)}]]){
    assert.throws(()=>expectedCandidateSha(cfg,{...env,...extra}));
  }
});
test('each proof uses a fresh nonce and sent message cannot equal expected reply',()=>{
  const a=candidateChallenge(sha),b=candidateChallenge(sha);
  assert.notEqual(a.request,b.request);assert.notEqual(a.reply,b.reply);
  assert.ok(!a.request.includes(sha));assert.ok(!a.request.includes('METRO_CANDIDATE_PROOF'));
  assert.match(a.reply,/^METRO_CANDIDATE_PROOF [0-9a-f]{24} [a-f0-9]{40}$/);
  assert.throws(()=>candidateChallenge(sha,'old nonce'));
});

test('candidate seeding cannot default to production bot links and records exact candidate',()=>{
  const plan = candidateSeedPlan(env);
  assert.deepEqual(plan.config, fixture);
  for (const url of Object.values(plan.urls)) {
    assert.ok(!url.includes('metrotherapybot') && !url.includes('238191212') && !url.includes('525819954686'));
  }
  assert.equal(candidateSeedPlan({}), null);
  assert.throws(()=>candidateSeedPlan({...env, METRO_LIVE_TARGETS:''}));
});

test('native Telegram and text-channel public menu proof require their actual specific headings',()=>{
  assert.deepEqual(publicMenuFragments('telegram','settings'),['Мои настройки Метротерапии']);
  assert.deepEqual(publicMenuFragments('telegram','progress'),['Анализ моего состояния']);
  assert.ok(publicMenuFragments('telegram','pay').includes('Выберите пакет практик'));
  assert.deepEqual(publicMenuFragments('telegram','gift'),['Подарить подписку — пакет практик']);
  for(const platform of ['vk','max']){
    assert.deepEqual(publicMenuFragments(platform,'settings'),['Настройки канала']);
    assert.deepEqual(publicMenuFragments(platform,'progress'),['Мой прогресс и анализ состояния']);
    assert.deepEqual(publicMenuFragments(platform,'pay'),['Тарифы Метротерапии']);
    assert.deepEqual(publicMenuFragments(platform,'gift'),['Подарить Метротерапию']);
  }
  assert.throws(()=>publicMenuFragments('unknown','settings'));
  assert.throws(()=>publicMenuFragments('telegram','unknown'));
});
