import { test } from 'node:test';
import assert from 'node:assert/strict';
import { playbackConfig, positionSeconds, newAudioAttachment, proveAudioPlayback } from './playback-evidence.mjs';
const config = {audio_play_selector: '.play',audio_pause_selector: '.pause',audio_elapsed_selector: '.time',audio_elapsed_attribute: 'textContent'};
function fixture(mode='good') {
  let time=0, started=null, playing=false;
  const clicks=[];
  const timing={now:()=>time,sleep:async ms=>{time+=ms},timeout:5000};
  const element=kind=>({isVisible:async()=>true, kind,
    click:async()=>{clicks.push(kind);if(kind==='play'){playing=true;started=time;}else if(mode!=='unpausable'){playing=false;}},
    textContent:async()=>mode==='static'?'12:36':started===null?'0:00':mode==='stall'?'0:00':mode==='jump'?'0:40':`0:${String(Math.floor((time-started)/1000)).padStart(2,'0')}`,
  });
  const attachment={$$:async selector=>selector==='.play'&&!playing?[element('play')]:selector==='.pause'&&playing&&mode!=='noPause'?[element('pause')]:selector==='.time'?[element('time'),...(mode==='duplicate'?[element('time')]:[])]:[],
    evaluate:async (_fn, child)=>mode!=='escaped'||child.kind!=='play'};
  return {timing,attachment,clicks,playing:()=>playing};
}

test('new attachment is identity scoped, not the previously visible player', async()=>{
  const old={isVisible:async()=>true,evaluate:async(_,x)=>x===old};
  const fresh={isVisible:async()=>true,evaluate:async(_,x)=>x===fresh};
  const timing={now:()=>0,sleep:async()=>{throw Error('unexpected sleep')}};
  assert.equal(await newAudioAttachment({elementHandles:async()=>[old,fresh]},[old],timing),fresh);
  await assert.rejects(newAudioAttachment({elementHandles:async()=>[old,fresh]},[],timing),/AMBIGUOUS/);
});
test('play clicks the received attachment, requires elapsed progress, then pauses', async()=>{
  const f=fixture();await proveAudioPlayback(f.attachment,config,f.timing);
  assert.deepEqual(f.clicks,['play','pause']);assert.equal(f.playing(),false);assert.ok(f.timing.now()>=3000);
});
for(const [mode,pattern] of [['stall',/PROGRESS_NOT_PROVEN/],['jump',/CLOCK_INVALID/],['static',/FRESH_STOPPED_PLAYER_NOT_PROVEN/],['noPause',/PROGRESS_NOT_PROVEN/],['duplicate',/AMBIGUOUS/],['escaped',/FRESH_STOPPED_PLAYER_NOT_PROVEN/],['unpausable',/STOP_NOT_PROVEN/]]) {
  test('refuses false or incomplete playback evidence: '+mode,async()=>{
    const f=fixture(mode);await assert.rejects(proveAudioPlayback(f.attachment,config,f.timing),pattern);
  });
}
test('configuration rejects missing or escaped selectors, duration is not elapsed',()=>{
  assert.throws(()=>playbackConfig({...config,audio_play_selector:'xpath=//old'}),/RELATIVE_SELECTOR_REQUIRED/);
  assert.equal(positionSeconds('0:05 / 12:00'),null);assert.equal(positionSeconds('0:05'),5);
});
