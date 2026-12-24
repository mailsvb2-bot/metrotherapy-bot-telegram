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

const toggleConfig={audio_play_selector:'.toggle',audio_pause_selector:'.toggle',audio_elapsed_selector:'.time',audio_elapsed_attribute:'textContent',audio_playback_mode:'toggle_clock',audio_clock_mode:'duration_then_elapsed'};
function toggleFixture(mode='good', totalClock=false){
  let time=0,playing=false,position=0,lastStart=null,clicked=0;
  const timing={now:()=>time,sleep:async ms=>{time+=ms},timeout:6000};
  const elapsed=()=>Math.floor((playing?position+(time-lastStart)/1000:position));
  const clock=()=>{const p=mode==='static'?0:elapsed();return clicked===0?'1:13':totalClock?`0:${String(p).padStart(2,'0')} / 1:13`:`0:${String(p).padStart(2,'0')}`};
  const toggle={kind:'toggle',isVisible:async()=>true,click:async()=>{
    clicked++;
    if(playing){if(mode==='unpausable')return;position=elapsed();playing=false;}
    else{if(mode==='reset_resume'&&clicked>1)position=0;lastStart=time;playing=true;}
  }};
  const timer={kind:'clock',isVisible:async()=>true,textContent:async()=>clock()};
  const attachment={$$:async sel=>sel==='.toggle'?[toggle]:sel==='.play'&&!playing?[toggle]:sel==='.pause'&&playing?[toggle]:sel==='.time'?[timer]:[],evaluate:async(_fn,child)=>mode!=='escaped'||child.kind!=='toggle'};
  return {timing,attachment,clicks:()=>clicked,playing:()=>playing};
}
test('VK/MAX duration initially, toggle stop and resume both proved on one attachment',async()=>{
  const f=toggleFixture();await proveAudioPlayback(f.attachment,toggleConfig,f.timing);
  assert.equal(f.clicks(),4);assert.equal(f.playing(),false);assert.ok(f.timing.now()>=10000);
});
test('Telegram total and elapsed/total clock are distinct with explicit player state',async()=>{
  const f=toggleFixture('good',true);await proveAudioPlayback(f.attachment,{...config,audio_clock_mode:'duration_then_elapsed_total'},f.timing);assert.equal(f.clicks(),2);
});
for(const [mode,pattern] of [['static',/PROGRESS_NOT_PROVEN/],['unpausable',/STOP_NOT_PROVEN/],['reset_resume',/CLOCK_INVALID/],['escaped',/FRESH_STOPPED_PLAYER_NOT_PROVEN/]]){
  test('toggle proof rejects '+mode,async()=>{const f=toggleFixture(mode);await assert.rejects(proveAudioPlayback(f.attachment,toggleConfig,f.timing),pattern)});
}
test('shared toggle must be explicit, not disguised legacy selector',()=>{
  assert.throws(()=>playbackConfig({...toggleConfig,audio_playback_mode:'state_selectors'}),/DISTINCT_PLAYBACK/);
  assert.throws(()=>playbackConfig({...toggleConfig,audio_clock_mode:'elapsed'}),/TOGGLE_CLOCK_CONFIG_INVALID/);
});
