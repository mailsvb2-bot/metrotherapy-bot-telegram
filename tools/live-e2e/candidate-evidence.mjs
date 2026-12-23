import { randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';

// Native Telegram callback screens and VK/MAX text screens intentionally use
// distinct copy. Desktop and native-phone acceptance share the exact headings.
const menuExpectations=JSON.parse(readFileSync(new URL('./public-menu-expectations.json', import.meta.url), 'utf8'));

export function publicMenuFragments(platform, action) {
  const fragments=menuExpectations[platform]?.[action];
  if (!Array.isArray(fragments) || !fragments.length || fragments.some(x=>typeof x!=='string'||!x.trim())) throw new Error('PUBLIC_MENU_PROOF_MISSING');
  return [...fragments];
}

export function expectedCandidateSha(config, env = process.env) {
  const expected = env.METRO_LIVE_EXPECTED_SHA;
  if (!expected) return null;
  if (!/^[0-9a-f]{40}$/.test(expected) || /^0+$/.test(expected)) throw new Error('INVALID_CANDIDATE_SHA');
  if (config.environment !== 'isolated-candidate' || config.release_sha !== expected ||
      !env.METRO_LIVE_TARGETS || !env.METRO_LIVE_PROFILE_ROOT || env.METRO_LIVE_EXERCISE_AUDIO !== '1' ||
      (env.GITHUB_SHA && env.GITHUB_SHA !== expected)) {
    throw new Error('CANDIDATE_CONFIG_MISMATCH: use separate stage chats/profiles and full audio');
  }
  return expected;
}

export function candidateChallenge(expected, nonce = randomBytes(12).toString('hex')) {
  if (!/^[0-9a-f]{40}$/.test(expected) || /^0+$/.test(expected) || !/^[0-9a-f]{24}$/.test(nonce)) {
    throw new Error('INVALID_CANDIDATE_CHALLENGE');
  }
  return { request: '/start release_probe_' + nonce, reply: 'METRO_CANDIDATE_PROOF ' + nonce + ' ' + expected };
}

export function candidateSeedPlan(env = process.env) {
  const sha = env.METRO_LIVE_EXPECTED_SHA;
  if (!sha) return null;
  const config = { environment: 'isolated-candidate', release_sha: sha };
  // Explicit separate stage destinations are mandatory. Never use seed's
  // default live bot URLs or the legacy profile location for stage proof.
  expectedCandidateSha(config, env);
  return {
    config,
    urls: {
      telegram: 'https://web.telegram.org/k/',
      vk: 'https://vk.com/im',
      max: 'https://web.max.ru',
    },
  };
}
