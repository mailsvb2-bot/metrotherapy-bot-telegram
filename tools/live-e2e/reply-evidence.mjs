// Evidence is scoped to the authenticated target chat and actual message rows.
// No message IDs or message bodies are emitted in the report.
const fields=['chat_selector','message_selector','message_id_attribute','message_text_selector','incoming_selector','outgoing_selector','composer_selector'];
export function replyEvidenceConfig(target) {
  const config=target?.reply_evidence;
  if(!config || fields.some(k=>typeof config[k]!=='string'||!config[k].trim()))
    throw new Error('LIVE_REPLY_EVIDENCE_CONFIG_REQUIRED');
  for(const k of [...fields.filter(k=>k!=='message_id_attribute'),'message_item_selector']) {
    if(config[k]!==undefined && (typeof config[k]!=='string'||!config[k].trim()||/xpath=|\/\/|>>/i.test(config[k]))) throw new Error('LIVE_REPLY_CSS_SELECTOR_REQUIRED');
  }
  for(const k of ['message_id_attribute','chat_peer_attribute']) {
    if(config[k]!==undefined && !/^data-[a-z0-9-]+$/.test(config[k])) throw new Error('LIVE_REPLY_ID_ATTRIBUTE_INVALID');
  }
  return {...config};
}
export function normalized(value) {return String(value??'').replace(/\s+/gu,' ').trim();}
export function readMessageRows(config) {
  // Runs inside the browser, independent of Node globals.
  const norm=value=>String(value??'').replace(/\s+/gu,' ').trim();
  const shown=el=>el.getClientRects().length>0 && getComputedStyle(el).visibility!=='hidden';
  const roots=[...document.querySelectorAll(config.chat_selector)].filter(shown);
  if(roots.length!==1)throw new Error('LIVE_REPLY_CHAT_ROOT_NOT_UNIQUE');
  const seen=new Set(), peers=new Set(), rows=[];
  const elements=[...roots[0].querySelectorAll(config.message_selector)];
  for(let index=0;index<elements.length;index++){
    const row=elements[index],id=row.getAttribute(config.message_id_attribute);
    if(!id||seen.has(id)||id.length>512)throw new Error('LIVE_REPLY_MESSAGE_ID_NOT_UNIQUE');
    seen.add(id);
    if(config.chat_peer_attribute) {
      const peer=row.getAttribute(config.chat_peer_attribute);
      if(!peer)throw new Error('LIVE_REPLY_CHAT_PEER_MISSING');
      peers.add(peer);
    }
    const items=config.message_item_selector?[...row.querySelectorAll(config.message_item_selector)]:[row];
    if(items.length!==1)throw new Error('LIVE_REPLY_MESSAGE_ITEM_NOT_UNIQUE');
    const item=items[0],incoming=item.matches(config.incoming_selector),outgoing=item.matches(config.outgoing_selector);
    if(incoming===outgoing)throw new Error('LIVE_REPLY_DIRECTION_AMBIGUOUS');
    const bodies=[...item.querySelectorAll(config.message_text_selector)];
    if(bodies.length>1)throw new Error('LIVE_REPLY_BODY_AMBIGUOUS');
    const body=bodies[0],interactive='button,[role="button"],[role="menuitem"]';
    if(body&&(body.matches(interactive)||body.querySelector(interactive)))throw new Error('LIVE_REPLY_BODY_INCLUDES_CONTROL');
    rows.push({id,index,direction:incoming?'in':'out',text:body?norm(body.innerText):'',visible:shown(item)});
  }
  if(peers.size>1)throw new Error('LIVE_REPLY_CHAT_PEER_AMBIGUOUS');
  return rows;
}
function checked(rows) {
  const map=new Map();
  for(const row of rows){
    if(!row.id||map.has(row.id)||!['in','out'].includes(row.direction))throw new Error('LIVE_REPLY_INVALID_SNAPSHOT');
    map.set(row.id,row);
  }
  return map;
}
export function expectedText(text,expectation) {
  const actual=normalized(text).toLocaleLowerCase('ru-RU');
  if(expectation.exact!==undefined)return normalized(text)===normalized(expectation.exact);
  return expectation.some(group=>(Array.isArray(group)?group:[group]).every(token=>actual.includes(normalized(token).toLocaleLowerCase('ru-RU'))));
}
export function freshRows(before,after,{command,allowEmptyBaseline=false}={}){
  const old=checked(before),current=checked(after);
  for(const [id,row] of old)if(current.has(id)&&current.get(id).direction!==row.direction)throw new Error('LIVE_REPLY_DIRECTION_CHANGED');
  const anchor=before.at(-1);
  if(!anchor&&!allowEmptyBaseline)return [];
  const anchorIndex=anchor?after.findIndex(row=>row.id===anchor.id):-1;
  if(anchor&&anchorIndex===-1)return [];
  const tail=after.slice(anchorIndex+1).filter(row=>!old.has(row.id));
  const commandIndex=command===undefined?-1:tail.findIndex(row=>row.direction==='out'&&normalized(row.text)===normalized(command));
  if(command!==undefined&&commandIndex===-1)return [];
  return tail.slice(commandIndex+1).filter(row=>row.direction==='in'&&row.visible);
}
export function proveReply(before,after,expectation,action={}){
  const fresh=freshRows(before,after,action).filter(row=>expectedText(row.text,expectation));
  if(fresh.length)return fresh.at(-1);
  if(action.clickedId&&action.command===undefined){
    const old=before.find(row=>row.id===action.clickedId),now=after.find(row=>row.id===action.clickedId);
    // Telegram callbacks can edit the very selected incoming card. An old card,
    // a button/control change, or a previously matching body is not evidence.
    if(old?.direction==='in'&&now?.direction==='in'&&now.visible&&old.text!==now.text&&!expectedText(old.text,expectation)&&expectedText(now.text,expectation))return now;
  }
  return null;
}
