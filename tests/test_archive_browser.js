'use strict';
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const code=fs.readFileSync('static/transfer-dialog.js','utf8');
const id='a'.repeat(32);
let saved=JSON.stringify({id,asset:'bnb',wid:12}),sent=0,mode='offline';
const el={};
const ctx={
 $:key=>el[key]||=( {addEventListener(){},showModal(){this.open=true;},close(){this.open=false;}}),
 appDialogBusy:false,setTimeout:()=>1,clearTimeout(){},date:String,
 localStorage:{getItem:()=>saved,removeItem(){saved=null;}},
 api:async(path,method)=>{
  if(method!=='GET')sent++;
  if(mode==='offline')throw Error('Failed to fetch');
  return {id,state:mode,attempted:true,legs:2,source:'a',middle:'b',destination:'c'};
 }
};
vm.createContext(ctx);
vm.runInContext(code,ctx);
(async()=>{
 el['transfer-reopen'].onclick();
 await new Promise(resolve=>setImmediate(resolve));
 assert(el['transfer-status'].textContent.includes('неизвестен'));
 assert(el['transfer-next'].hidden);
 mode='pending2';
 await vm.runInContext('pollTransfer(transferSession)',ctx);
 assert(el['transfer-status'].textContent.includes('2/2'));
 mode='done';
 await vm.runInContext('pollTransfer(transferSession)',ctx);
 assert.equal(saved,null);
 assert.equal(sent,0);
 console.log('Offline recovery OK');
})().catch(err=>{console.error(err);process.exitCode=1;});
