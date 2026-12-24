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
  const mode = target.audio_playback_mode || 'state_selectors';
  const clockMode = target.audio_clock_mode || 'elapsed';
  if (!['state_selectors','toggle_clock'].includes(mode) || !['elapsed','duration_then_elapsed','duration_then_elapsed_total'].includes(clockMode)) {
    throw new Error('LIVE_AUDIO_CLOCK_MODE_INVALID');
  }
  if (mode === 'toggle_clock') {
    if (clockMode !== 'duration_then_elapsed' || selectors[0] !== selectors[1] || selectors[0] === selectors[2]) throw new Error('LIVE_AUDIO_TOGGLE_CLOCK_CONFIG_INVALID');
  } else if (new Set(selectors).size !== 3) throw new Error('LIVE_AUDIO_DISTINCT_PLAYBACK_LOCATORS_REQUIRED');
  const attr = target.audio_elapsed_attribute;
  if (!ATTRS.has(attr)) throw new Error('LIVE_AUDIO_ELAPSED_ATTRIBUTE_REQUIRED');
  return { play: selectors[0], pause: selectors[1], elapsed: selectors[2], attr, mode, clockMode };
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

function elapsedValue(raw, clockMode, duration) {
  if (clockMode !== 'duration_then_elapsed_total') return positionSeconds(raw);
  const fields = typeof raw === 'string' ? raw.split('/') : [];
  if (fields.length !== 2 || positionSeconds(fields[1].trim()) !== duration) return null;
  return positionSeconds(fields[0].trim());
}

async function runClock(attachment, config, read, timing, {duration, baseline=0, resume=false, requiresPause=false}) {
  const {now,sleep,timeout} = timing;
  const started=now();let last=baseline, advances=0, first=false;
  while(now()-started<timeout){
    if(!requiresPause || await uniqueChild(attachment,config.pause)){
      const current=elapsedValue(await read(),config.clockMode,duration);
      if(current!==null){
        if(!first){
          // A stopped duration display may remain during provider buffering;
          // only a fresh zero/near-zero elapsed read (or a real resume) starts proof.
          if(current<baseline-1 || current>baseline+2){if(config.clockMode==='elapsed'||(resume&&current<baseline))throw new Error('LIVE_AUDIO_ELAPSED_CLOCK_INVALID');await sleep(500);continue;}
          first=true;
          last=Math.max(baseline,current);
        }
        if(current<last || current-baseline>(now()-started)/1000+2)throw new Error('LIVE_AUDIO_ELAPSED_CLOCK_INVALID');
        if(current>last){last=current;advances++;}
        if(current-baseline>=(resume?2:3)&&advances>=2&&now()-started>=(resume?2000:2500))return current;
      }
    }
    await sleep(500);
  }
  throw new Error('LIVE_AUDIO_PLAYBACK_PROGRESS_NOT_PROVEN');
}

async function proveToggleClock(attachment, config, read, timing, start, duration) {
  const {now,sleep}=timing;
  let playing=false;
  const toggle=async()=>{
    const el=await uniqueChild(attachment,config.play);
    if(!el)throw new Error('LIVE_AUDIO_TOGGLE_MISSING');
    await el.click();playing=!playing;
  };
  const stable=async(last)=>{
    const end=now()+3000;let previous=null;
    await sleep(500); // allow a final clock tick before the stopped state settles
    while(now()<end){
      const current=elapsedValue(await read(),config.clockMode,duration);
      if(current===null || Math.abs(current-last)>1 || (previous!==null&&current!==previous))throw new Error('LIVE_AUDIO_PLAYER_STOP_NOT_PROVEN');
      previous=current;await sleep(500);
    }
    if(previous===null || now()<end)throw new Error('LIVE_AUDIO_PLAYER_STOP_NOT_PROVEN');
    return previous;
  };
  // The actual VK/MAX controls use a single toggle and no separate pause
  // locator. Require two genuine progress periods separated by a stable
  // stopped clock; this is stronger than treating a duration as progress.
  const before=positionSeconds(await read());await sleep(1000);
  if(before!==duration || positionSeconds(await read())!==duration)throw new Error('LIVE_AUDIO_FRESH_STOPPED_PLAYER_NOT_PROVEN');
  try{
    await start.click();playing=true;
    const first=await runClock(attachment,config,read,timing,{duration});
    await toggle();const paused=await stable(first);
    await toggle();const resumed=await runClock(attachment,config,read,timing,{duration,baseline:paused,resume:true});
    await toggle();await stable(resumed);
  }finally{
    if(playing)try{await toggle();}catch{/* preserve original failure */}
  }
}

export async function proveAudioPlayback(attachment, target, { now = Date.now, sleep, timeout = 25_000 }) {
  const config = playbackConfig(target);
  const read = async () => {
    const element = await uniqueChild(attachment, config.elapsed);
    if (!element) return null;
    return config.attr === 'textContent' ? await element.textContent() : await element.getAttribute(config.attr);
  };
  const start = await uniqueChild(attachment, config.play);
  const initial=positionSeconds(await read());
  const duration=config.clockMode==='elapsed'?null:initial;
  if(!start||initial===null||(duration===null?initial>2:duration<10))throw new Error('LIVE_AUDIO_FRESH_STOPPED_PLAYER_NOT_PROVEN');
  if(config.mode==='toggle_clock')return proveToggleClock(attachment,config,read,{now,sleep,timeout},start,duration);
  if(await uniqueChild(attachment,config.pause))throw new Error('LIVE_AUDIO_FRESH_STOPPED_PLAYER_NOT_PROVEN');
  await start.click();
  try {
    await runClock(attachment,config,read,{now,sleep,timeout},{duration,baseline:duration===null?initial:0,requiresPause:true});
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
