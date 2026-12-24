import test from 'node:test';
import assert from 'node:assert/strict';
import {replyEvidenceConfig, readMessageRows, proveReply, freshRows, expectedText} from './reply-evidence.mjs';
function row(id,direction,text,visible=true){return {id,direction,text,visible};}
const menu=['Главное меню','Выберите маршрут'],weather=[['Погода','геолокацию']];
const start=row('42','out','/start'),oldMenu=row('43','in','Главное меню. Выберите маршрут');
test('Telegram callback can edit only the exact selected incoming message',()=>{
 const after=[start,row('43','in','Погода. Вы можете отправить геолокацию')];
 assert.equal(proveReply([start,oldMenu],after,weather,{clickedId:'43'}).id,'43');
 assert.equal(proveReply([start,oldMenu],after,weather,{clickedId:'41'}),null);
 assert.equal(proveReply(after,after,weather,{clickedId:'43'}),null);
});
test('VK/MAX virtualized row list can preserve count while fresh outgoing/incoming follow the anchor',()=>{
 const before=[row('40','in','Главное меню. Выберите маршрут'),row('41','in','старое'),oldMenu];
 const after=[oldMenu,row('44','out','/start'),row('45','in','Главное меню. Выберите маршрут')];
 assert.equal(proveReply(before,after,[menu],{command:'/start'}).id,'45');
});
test('old history or an edited unrelated card cannot establish reply',()=>{
 const before=[oldMenu];
 assert.equal(proveReply(before,[row('42','in','Погода геолокацию'),oldMenu],weather,{}),null);
 assert.equal(proveReply(before,[row('44','in','Погода геолокацию')],weather,{}),null);
 assert.equal(proveReply(before,[oldMenu,row('44','out','Погода геолокацию')],weather,{}),null);
 assert.equal(proveReply(before,[oldMenu,row('44','out','other'),row('45','in','Погода геолокацию')],weather,{command:'/start'}),null);
});
test('new inbound after wrong order or hidden row not proof',()=>{
 assert.equal(proveReply([oldMenu],[oldMenu,row('44','in','Погода геолокацию'),row('45','out','weather')],weather,{command:'weather'}),null);
 assert.equal(proveReply([oldMenu],[oldMenu,row('44','out','weather'),row('45','in','Погода геолокацию',false)],weather,{command:'weather'}),null);
});
test('candidate requires exact nonce in incoming body and exact new outgoing challenge',()=>{
 const expectation={exact:'METRO_CANDIDATE_PROOF nonce sha'};
 const request=row('44','out','/start release_probe_nonce'),reply=row('45','in',expectation.exact);
 assert.equal(proveReply([oldMenu],[oldMenu,request,reply],expectation,{command:request.text}).id,'45');
 assert.equal(proveReply([oldMenu],[oldMenu,request,row('45','in','prefix '+expectation.exact)],expectation,{command:request.text}),null);
 assert.equal(proveReply([], [request,reply],expectation,{command:request.text}),null);
 assert.equal(proveReply([], [request,reply],expectation,{command:request.text,allowEmptyBaseline:true}).id,'45');
});
test('duplicate identities and direction change fail closed',()=>{
 assert.throws(()=>freshRows([oldMenu],[oldMenu,oldMenu]),/INVALID_SNAPSHOT/);
 assert.throws(()=>freshRows([oldMenu],[row('43','out','foo')]),/DIRECTION_CHANGED/);
});
test('audio row must be fresh incoming after exact score, not a resurfaced attachment',()=>{
 const rows=[oldMenu,row('44','out','0'),row('45','in',''),row('46','in','Прослушал')];
 assert.deepEqual(freshRows([oldMenu],rows,{command:'0'}).map(x=>x.id),['45','46']);
 assert.deepEqual(freshRows([oldMenu],rows,{command:'10'}),[]);
});
const config={chat_selector:'.chat',message_selector:'.row',message_id_attribute:'data-key',message_text_selector:'.body',incoming_selector:'.in',outgoing_selector:'.out',composer_selector:'.composer',message_item_selector:'.message'};
test('configuration explicit, no generic body or XPath',()=>{
 assert.throws(()=>replyEvidenceConfig({}),/CONFIG_REQUIRED/);
 assert.throws(()=>replyEvidenceConfig({reply_evidence:{...config,message_selector:'xpath=foo'}}),/CSS_SELECTOR/);
 assert.deepEqual(replyEvidenceConfig({reply_evidence:config}),config);
});
function fixture({duplicate=false,multi=false,interactive=false,ambiguous=false}={}){
 const element=(extra={})=>({getClientRects:()=>[1],matches:()=>false,querySelector:()=>null,querySelectorAll:()=>[],...extra});
 const body=element({innerText:'Погода геолокацию',querySelector:()=>interactive?{}:null});
 const item=element({matches:s=>s==='.in'||(ambiguous&&s==='.out'),querySelectorAll:()=>[body]});
 const message=element({getAttribute:()=> 'stable-key',querySelectorAll:()=>multi?[item,item]:[item]});
 const root=element({querySelectorAll:()=>duplicate?[message,message]:[message]});
 globalThis.document={querySelectorAll:()=>[root]};
 globalThis.getComputedStyle=()=>({visibility:'visible'});
 try{return readMessageRows(config);}finally{delete globalThis.document;delete globalThis.getComputedStyle;}
}
test('realistic MAX message group fixture requires one item per stable key',()=>{
 assert.equal(fixture()[0].text,'Погода геолокацию');
 assert.throws(()=>fixture({multi:true}),/ITEM_NOT_UNIQUE/);
 assert.throws(()=>fixture({duplicate:true}),/ID_NOT_UNIQUE/);
 assert.throws(()=>fixture({interactive:true}),/BODY_INCLUDES_CONTROL/);
 assert.throws(()=>fixture({ambiguous:true}),/DIRECTION_AMBIGUOUS/);
});
test('multi-token weather proof rejects menu label-only text',()=>{
 assert.equal(expectedText('Погода',weather),false);
 assert.equal(expectedText('Погода. Вы можете отправить геолокацию',weather),true);
});
