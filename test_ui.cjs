// 화면 스크립트 전체를 최소 DOM 위에서 실행해 동작을 확인한다(외부 패키지 없음).
// 실제 배치·포커스 이동은 브라우저에서 따로 본다.
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(__dirname+'/web_ui/index.html','utf8');
const script=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const flush=async()=>{for(let i=0;i<20;i++)await new Promise(setImmediate);};
const deferred=()=>{const d={};d.promise=new Promise((res,rej)=>{d.resolve=res;d.reject=rej;});return d;};

class Classes extends Set{
 contains(c){return this.has(c);} remove(c){this.delete(c);}
 toggle(c,on=!this.has(c)){on?this.add(c):this.delete(c);}
}
class El{
 constructor(doc,tag='div'){Object.assign(this,{doc,tagName:tag.toUpperCase(),children:[],style:{},dataset:{},
  classList:new Classes(),attrs:{},textContent:'',value:'',title:'',disabled:false,inert:false,tabIndex:0,isConnected:true});}
 set className(v){this.classList=new Classes(v.split(/\s+/).filter(Boolean));} get className(){return [...this.classList].join(' ');}
 set innerHTML(v){this.html=v;this.children=[];} get innerHTML(){return this.html||'';}
 append(...c){this.children.push(...c);} replaceChildren(...c){this.children=c;} appendChild(c){this.children.push(c);return c;}
 setAttribute(k,v){this.attrs[k]=v;} getAttribute(k){return this.attrs[k];}
 all(){return this.children.flatMap(c=>c instanceof El?[c,...c.all()]:[]);}
 querySelectorAll(sel){return this.all().filter(e=>sel.startsWith('.')?e.classList.has(sel.slice(1)):sel==='[data-act]'?e.dataset.act:e.tagName===sel.toUpperCase());}
 querySelector(sel){return this.querySelectorAll(sel)[0]||(this.ghost||(this.ghost={}))[sel]||(this.ghost[sel]=new El(this.doc));}
 contains(e){return e===this||this.all().includes(e);}
 getClientRects(){return [1];} scrollIntoView(){} addEventListener(){}
 focus(){this.doc.activeElement=this;} click(){return this.onclick&&this.onclick();}
}
/** 앱 화면을 띄운다. backend 는 바꿔 끼울 pywebview.api 함수들. */
async function open(backend={},init={}){
 const ids={},listeners={},calls=[];
 const document={title:'',getElementById:id=>ids[id]||(ids[id]=new El(document)),createElement:t=>new El(document,t),
  addEventListener:(n,f)=>(listeners[n]||(listeners[n]=[])).push(f),
  querySelector:sel=>sel==='.overlay.on'?Object.values(ids).find(e=>/^ov/.test(e.id||'')&&e.classList.has('on'))||null:sel==='.app'?app:null,
  querySelectorAll:sel=>sel==='.js-start'?[ids.pasteBtn,ids.mConfirm]:sel==='[data-act]'?ids.list.querySelectorAll(sel):[]};
 const app=new El(document);app.contains=()=>true;document.body=new El(document);document.activeElement=document.body;
 for(const id of ['pasteBtn','mConfirm','list','ovPaste','ovStop','ovExit','ovTos','ovSettings','ovUpdate','ovClear','ovPlaylist','ovSaveFail'])document.getElementById(id).id=id;
 const answers={get_init:async()=>({tos_accepted:true,ffmpeg_ok:true,save_dir:'C:\\v',quality:'1080p (FHD)',format:'MP4',formats:['MP4','MKV'],qualities:['1080p (FHD)'],smart_mode:!!init.smart,...init}),
  analyze:async url=>({ok:true,url,analysis_id:'a',title:'영상 '+url.at(-1),meta:'',thumbnail:'',qualities:['1080p (FHD)'],quality:'1080p (FHD)'}),
  start_download:async()=>({ok:true}),forget_item:async()=>({ok:true,finished:false}),read_clipboard:async()=>'https://e.com/1',accept_tos:async()=>({ok:true}),...backend};
 const api=new Proxy({},{get:(_,name)=>(...args)=>{calls.push([name,...args]);return answers[name]?answers[name](...args):Promise.resolve(null);}});
 const window={pywebview:{api},crypto:{randomUUID:()=>`0000-${calls.length}-${Math.random().toString(16).slice(2,10)}`},addEventListener(){},innerWidth:1120,innerHeight:740};
 const ctx=vm.createContext({window,document,URL,Uint8Array,console,setTimeout:()=>0,clearTimeout(){},
  localStorage:{getItem:()=>null,setItem(){}}});
 vm.runInContext(script+`;Object.assign(globalThis,{S,overlays,ERROR_GUIDE,isStarting:()=>starting})`,ctx);
 await flush();
 return {ctx,ids,calls,S:ctx.S,count:n=>calls.filter(c=>c[0]===n).length,
  open:id=>ctx.overlays.some(o=>o.id===id),
  paste:text=>listeners.paste.forEach(f=>f({target:document.body,clipboardData:{getData:()=>text}})),
  key:e=>listeners.keydown.forEach(f=>f({preventDefault(){},target:document.body,...e})),
  toast:()=>document.getElementById('toast').textContent,summary:()=>document.getElementById('stSummary').textContent,
  jobs:()=>Array.from(ctx.S.order,id=>ctx.S.jobs[id])};
}
/** 스마트 모드로 작업 n개를 시작해 id 를 시작한 순서대로 준다. */
async function startJobs(ui,n){for(let i=0;i<n;i++){ui.paste('https://e.com/'+i);await flush();}return [...ui.S.order].reverse();}

/** 그 줄에 보이는 버튼들 */
const acts=(ui,id)=>Array.from(ui.ids.list.querySelectorAll('[data-act]')).filter(b=>b.dataset.id===id&&b.tagName==='BUTTON').map(b=>b.dataset.act);

// ---------------- M5 분석 취소 ----------------
for(const [how,close] of [['닫기 버튼',ui=>ui.ctx.closePaste()],['Esc',ui=>ui.key({key:'Escape'})]])
 test(`closing the analysis (${how}) cancels it and drops the late answer`,async()=>{
  const answer=deferred();const ui=await open({analyze:()=>answer.promise});
  ui.paste('https://e.com/1');await flush();
  assert.ok(ui.open('ovPaste'));
  const request=ui.calls.find(c=>c[0]==='analyze')[2];assert.ok(request);
  close(ui);await flush();
  assert.deepEqual(ui.calls.filter(c=>c[0]==='cancel_analysis'),[['cancel_analysis',request]]);
  answer.resolve({ok:true,url:'https://e.com/1',title:'늦은 영상',qualities:['1080p (FHD)'],quality:'1080p (FHD)'});await flush();
  assert.equal(ui.open('ovPaste'),false);assert.equal(ui.S.analyze,null);assert.notEqual(ui.ids.mTitle?.textContent,'늦은 영상');
 });
test('a late answer never overwrites a newer analysis or another use of the dialog',async()=>{
 const answers=[deferred(),deferred()];let n=0;const ui=await open({analyze:()=>answers[n++].promise});
 ui.paste('https://e.com/1');await flush();ui.ctx.closePaste();ui.paste('https://e.com/2');await flush();
 const result=t=>({ok:true,url:'https://e.com/'+t,title:'영상 '+t,qualities:['1080p (FHD)'],quality:'1080p (FHD)'});
 answers[1].resolve(result(2));await flush();answers[0].resolve(result(1));await flush();
 assert.equal(ui.S.analyze.title,'영상 2');
 // 실패 안내로 창을 쓰는 동안에도 이전 분석은 무효다.
 const slow=deferred();const ui2=await open({analyze:()=>slow.promise});
 ui2.ctx.addJob('x','실패한 작업','','MP4','https://e.com/9');ui2.ctx.dlError('x','HTTP Error 429','rate_limit');
 ui2.paste('https://e.com/1');await flush();ui2.ctx.showJobError('x');
 slow.resolve(result(1));await flush();
 assert.equal(ui2.S.analyze,null);assert.match(ui2.ids.mErrTitle.textContent,/실패한 작업/);
});
test('the loading button says what it does',()=>{
 assert.match(html,/id="mLoadClose"[^>]*>창 닫기</);assert.doesNotMatch(html,/분석 취소/);
});
test('user-facing copy consistently says 영상',()=>{
 assert.match(html,/<h1>영상 다운로드<\/h1>/);
 assert.match(html,/id="pasteTitle">영상 다운로드</);
 assert.doesNotMatch(html,/비디오 다운로드|동영상 다운로드|동영상 링크|>동영상</);
});
test('the quality dialog starts at the top and uses an inner quality scroller',()=>{
 assert.match(html,/id="mContentScroll" class="mscroll"/);
 assert.match(html,/class="fmtrow" id="mFormats"/);
 assert.match(script,/\$\('mContentScroll'\)\.scrollTop = 0/);
 assert.match(html,/@media \(max-height:599px\)[\s\S]*#mPicker\{flex:1;min-height:0;overflow-y:auto/);
});

// ---------------- M6 중복 시작 · 확인 없는 삭제 ----------------
test('every start path shares one lock',async()=>{
 const clip=deferred();const ui=await open({read_clipboard:()=>clip.promise},{smart:true});
 ui.ctx.pasteAnalyze();ui.ctx.pasteAnalyze();ui.paste('https://e.com/2');
 assert.equal(ui.ids.pasteBtn.disabled,true);assert.match(ui.ctx.emptyHTML(),/js-start" disabled/);
 clip.resolve('https://e.com/1');await flush();
 assert.equal(ui.count('read_clipboard'),1);assert.equal(ui.count('analyze'),1);assert.equal(ui.count('start_download'),1);
 assert.equal(ui.ids.pasteBtn.disabled,false);
});
test('double click on 다운로드 starts one job',async()=>{
 const started=deferred();const ui=await open({start_download:()=>started.promise});
 ui.paste('https://e.com/1');await flush();
 ui.ctx.confirmDownload();ui.ctx.confirmDownload();await flush();
 assert.equal(ui.count('start_download'),1);assert.equal(ui.ids.mConfirm.disabled,true);
 started.resolve({ok:true});await flush();
 assert.equal(ui.open('ovPaste'),false);assert.equal(ui.S.order.length,1);assert.equal(ui.ids.mConfirm.disabled,false);
});
test('the lock is released after every kind of failure',async()=>{
 for(const backend of [{read_clipboard:async()=>{throw new Error('x');}},{analyze:async()=>{throw new Error('timed out');}},
   {analyze:async()=>null},{start_download:async()=>{throw new Error('x');}},{start_download:async()=>({ok:false,error:'만료',error_kind:'expired'})}]){
  const ui=await open(backend,{smart:true});await ui.ctx.pasteAnalyze();await flush();
  assert.equal(ui.ctx.isStarting(),false);assert.equal(ui.ids.pasteBtn.disabled,false);assert.equal(ui.S.order.length,0);
 }
});
test('a job that looks queued still asks before it is removed',async()=>{
 const ui=await open({},{smart:true});const [id]=await startJobs(ui,1);
 assert.equal(ui.S.jobs[id].status,'queued');
 ui.ctx.askStop(id);await flush();
 assert.ok(ui.open('ovStop'));assert.equal(ui.count('forget_item'),0);assert.equal(ui.S.order.length,1);
 ui.ctx.closeStop();assert.equal(ui.S.order.length,1);
 ui.ctx.askStop(id);await ui.ctx.confirmStop();
 assert.equal(ui.count('forget_item'),1);assert.equal(ui.S.order.length,0);
});
test('a job leaves the list only after the backend confirmed',async()=>{
 const answer=deferred();let reply=()=>answer.promise;const ui=await open({forget_item:()=>reply()},{smart:true});
 const [id]=await startJobs(ui,1);
 ui.ctx.askStop(id);const stopping=ui.ctx.confirmStop();await flush();
 assert.equal(ui.S.order.length,1);assert.equal(ui.ctx.metaFor(ui.S.jobs[id]).meta,'중단하는 중…');
 ui.ctx.askStop(id);assert.equal(ui.open('ovStop'),false);
 answer.resolve({ok:false,error:'x'});await stopping;
 assert.equal(ui.S.order.length,1);assert.match(ui.toast(),/중단하지 못했습니다/);
 reply=async()=>{throw new Error('bridge');};ui.ctx.askStop(id);await ui.ctx.confirmStop();assert.equal(ui.S.order.length,1);
 reply=async()=>({ok:true,finished:true});ui.ctx.askStop(id);await ui.ctx.confirmStop();
 assert.equal(ui.S.order.length,1);assert.match(ui.toast(),/저장이 끝났습니다/);
});
test('stopping during the start request waits for the start to land first',async()=>{
 const started=deferred();const ui=await open({start_download:()=>started.promise},{smart:true});
 ui.paste('https://e.com/1');await flush();const [id]=ui.S.order;
 ui.ctx.askStop(id);const stopping=ui.ctx.confirmStop();await flush();
 assert.equal(ui.count('forget_item'),0);
 started.resolve({ok:true});await stopping;
 assert.deepEqual(ui.calls.filter(c=>/start_download|forget_item/.test(c[0])).map(c=>c[0]),['start_download','forget_item']);
 assert.equal(ui.S.order.length,0);
});
test('a job that finished while the confirmation was open stays in the list',async()=>{
 const ui=await open({},{smart:true});const [id]=await startJobs(ui,1);
 ui.ctx.askStop(id);ui.ctx.dlDone(id,{file:'a.mp4'});await ui.ctx.confirmStop();
 assert.equal(ui.S.jobs[id].status,'done');assert.equal(ui.count('forget_item'),0);
});

// ---------------- M7 혼합 결과 ----------------
test('mixed results are counted separately and never reported as all complete',async()=>{
 const ui=await open({},{smart:true});const [a,b,c]=await startJobs(ui,3);
 ui.ctx.dlDone(a,{file:'a.mp4'});ui.ctx.dlError(b,'HTTP Error 429','rate_limit');
 assert.equal(ui.summary(),'1개 대기 중 · 완료 1 · 실패 1');
 ui.ctx.dlCancelled(c);
 assert.equal(ui.summary(),'완료 1 · 실패 1 · 취소 1');
 await ui.ctx.clearDone();
 assert.deepEqual(ui.jobs().map(j=>j.status).sort(),['cancelled','error']);
 assert.equal(ui.summary(),'실패 1 · 취소 1');
 await ui.ctx.clearDone();assert.equal(ui.S.order.length,2);
});
test('모든 다운로드 완료 appears only when nothing failed',async()=>{
 const ui=await open({},{smart:true});const ids=await startJobs(ui,2);
 for(const id of ids)ui.ctx.dlDone(id,{file:'a.mp4'});
 assert.equal(ui.summary(),'모든 다운로드 완료');
});
test('a failed MP4 conversion is shown on the finished row and in the toast',async()=>{
 const ui=await open({},{smart:true});const [a,b]=await startJobs(ui,2);
 ui.ctx.dlDone(a,{file:'a.mp4'});assert.match(ui.toast(),/^다운로드 완료/);
 ui.ctx.dlDone(b,{file:'b.mp4',compat_failed:true});assert.match(ui.toast(),/호환 MP4 변환에 실패/);
 const meta=id=>ui.ctx.metaFor(ui.S.jobs[id]).meta;
 assert.equal(meta(a),'완료');assert.match(meta(b),/호환 MP4 변환 실패/);
});
test('the backend kind decides the guidance, not the wording of the message',async()=>{
 const ui=await open();
 ui.ctx.addJob('x','작업','','MP4','https://e.com/1');
 ui.ctx.dlError('x','사이트가 자동 접속인지 확인하려고 요청을 잠시 막았습니다.','bot_check');
 ui.ctx.showJobError('x');
 const shown=Object.values(ui.ids).map(e=>e.textContent).join('\n');
 assert.match(shown,/로그인 문제가 아닙니다/);assert.doesNotMatch(shown,/쿠키 사용을 켠/);
 assert.equal(ui.ctx.explainError('login required','network').kind,'network');
});
/** 실패한 작업 a 의 재시도를 from 자리에서 시작한다. */
async function beginRetry(from,backend={}){
 const analysis=deferred();const ui=await open({analyze:()=>analysis.promise,...backend});
 ui.ctx.addJob('a','작업 a','','MP4','https://e.com/a','720p (HD)','MKV',true);
 ui.ctx.dlError('a','HTTP Error 429','rate_limit');
 let retrying;
 if(from==='detail'){
  ui.ctx.showJobError('a');
  retrying=ui.ids.mErrRetry.onclick();
 }else{
  retrying=ui.ids.list.querySelectorAll('[data-act]').find(b=>b.dataset.act==='retry'&&b.dataset.id==='a').click();
 }
 await flush();
 return {ui,analysis,retrying};
}
const retryResult={ok:true,url:'https://e.com/a',analysis_id:'ra',title:'작업 a',qualities:['720p (HD)'],quality:'720p (HD)',playlist_mixed:true};
for(const from of ['list','detail']){
 test(`retry from the ${from} keeps the old item until its replacement starts`,async()=>{
  const {ui,analysis,retrying}=await beginRetry(from);
  assert.equal(ui.ctx.isStarting(),true);assert.equal(ui.ids.pasteBtn.disabled,true);
  ui.ctx.pasteAnalyze();ui.paste('https://e.com/new');await flush();
  assert.equal(ui.count('analyze'),1);assert.equal(ui.count('forget_item'),0);
  assert.ok(ui.S.jobs.a);
  analysis.resolve(retryResult);await retrying;await flush();
  assert.equal(ui.ctx.isStarting(),false);assert.equal(ui.S.analyze.url,'https://e.com/a');
  assert.equal(ui.S.retryOf,'a');assert.equal(ui.S.modalPlaylist,true);
  assert.equal(ui.count('forget_item'),0);assert.ok(ui.S.jobs.a);
  await ui.ctx.confirmDownload();await flush();
  const sent=ui.calls.find(c=>c[0]==='start_download');
  assert.ok(sent);assert.equal(sent[2],'https://e.com/a');assert.equal(sent[3],'720p (HD)');
  assert.equal(sent[4],'MKV');assert.equal(sent[6],true);assert.equal(sent[7],false);
  assert.equal(ui.count('forget_item'),1);assert.equal(ui.S.jobs.a,undefined);
  assert.equal(ui.S.order.length,1);assert.notEqual(ui.S.order[0],'a');
 });
 test(`closing a retry analysis from the ${from} keeps the old item and releases the lock`,async()=>{
  const {ui,analysis,retrying}=await beginRetry(from);
  ui.ctx.closePaste();
  assert.equal(ui.count('cancel_analysis'),1);assert.equal(ui.count('forget_item'),0);
  analysis.resolve(retryResult);await retrying;await flush();
  assert.equal(ui.ctx.isStarting(),false);assert.equal(ui.open('ovPaste'),false);
  assert.equal(ui.S.analyze,null);assert.ok(ui.S.jobs.a);assert.equal(ui.count('forget_item'),0);
 });
}
test('a failed replacement start never deletes the old item',async()=>{
 const analysis=deferred();
 const ui=await open({analyze:()=>analysis.promise,start_download:async()=>({ok:false,error:'HTTP Error 429',error_kind:'rate_limit'})});
 ui.ctx.addJob('a','작업 a','','MP4','https://e.com/a');ui.ctx.dlError('a','HTTP Error 429','rate_limit');
 const retrying=ui.ctx.retryJob('a');await flush();
 analysis.resolve(retryResult);await retrying;await flush();
 await ui.ctx.confirmDownload();await flush();
 assert.equal(ui.count('forget_item'),0);assert.ok(ui.S.jobs.a);assert.equal(ui.S.jobs.a.status,'error');
 assert.equal(ui.S.order.length,1);
});
test('merging and retrying count as in progress, only a pure queue waits',async()=>{
 const ui=await open({},{smart:true});const [a,b]=await startJobs(ui,2);
 assert.equal(ui.summary(),'2개 대기 중');
 ui.ctx.dlMerging(a);assert.equal(ui.summary(),'2개 진행 중');
 ui.ctx.dlDone(b,{file:'b.mp4'});assert.equal(ui.summary(),'1개 진행 중 · 완료 1');
 ui.ctx.dlStatus(a,'다시 시도 중…');assert.equal(ui.summary(),'1개 진행 중 · 완료 1');
 ui.ctx.dlProgress(a,{pct:10,done:1,total:10,speed:2});assert.equal(ui.summary(),'2.0 MB/s · 1개 진행 중 · 완료 1');
});
test('the open tab, the selected row and the sent quality always agree',async()=>{
 const qualities=['최고화질 (자동)','1080p (FHD)','음성만 (MP3)'];
 const show=async quality=>{const ui=await open({analyze:async url=>({ok:true,url,analysis_id:'a',title:'t',qualities,quality})});
  ui.paste('https://e.com/1');await flush();return ui;};
 const selected=ui=>[...ui.ids.mPicker.innerHTML.matchAll(/class="qrow on" data-val="([^"]+)"/g)].map(m=>m[1]);
 const sent=async ui=>{await ui.ctx.confirmDownload();return ui.calls.find(c=>c[0]==='start_download')[3];};
 // 지난번에 음원을 받았으면 음원 탭으로 연다.
 let ui=await show('음성만 (MP3)');
 assert.ok(ui.ids.tabAudio.classList.has('on'));assert.deepEqual(selected(ui),['음성만 (MP3)']);assert.equal(await sent(ui),'음성만 (MP3)');
 // 거기서 동영상 탭으로 가면 동영상 화질이 선택된다.
 ui=await show('음성만 (MP3)');ui.ctx.pickTab('video');
 assert.equal(selected(ui).length,1);assert.doesNotMatch(selected(ui)[0],/음성만/);
 const [shown]=selected(ui);assert.equal(await sent(ui),shown);
 ui=await show('1080p (FHD)');
 assert.ok(ui.ids.tabVideo.classList.has('on'));assert.deepEqual(selected(ui),['1080p (FHD)']);assert.equal(await sent(ui),'1080p (FHD)');
});
test('error kinds are the same in main.py and the guidance table',async()=>{
 const py=fs.readFileSync(__dirname+'/main.py','utf8');
 const area=py.slice(py.indexOf('_ERROR_KIND_PATTERNS'),py.indexOf('def friendly_error'));
 const kinds=new Set([...area.matchAll(/^\s+\("(\w+)", r"/gm),...area.matchAll(/return "(\w+)"/g),...area.matchAll(/, "(unknown)"\)/g)].map(m=>m[1]));
 const ui=await open();
 assert.ok(kinds.size>=15);
 assert.deepEqual([...kinds].sort(),Array.from(ui.ctx.ERROR_GUIDE,g=>g[0]).sort());
});

// ---------------- M8 접근성 ----------------
test('every dialog has a name that exists',()=>{
 const dialogs=[...html.matchAll(/<div class="modal"[^>]*>/g)].map(m=>m[0]);
 assert.equal(dialogs.length,9);
 for(const tag of dialogs){
  assert.match(tag,/role="dialog" aria-modal="true"/);
  const id=/aria-labelledby="(\w+)"/.exec(tag)?.[1];
  assert.match(html,new RegExp(`id="${id}"[^>]*>[^<\\s]`),tag);
 }
 assert.doesNotMatch(script,/\$\('ov\w+'\)\.classList/);
});
test('an open dialog disables the page, traps Tab and gives focus back',async()=>{
 const ui=await open();const doc=ui.ctx.document,app=doc.querySelector('.app');
 const opener=ui.ids.setBtn=new El(doc);opener.focus();
 const [first,last]=[new El(doc),new El(doc)];ui.ids.ovSettings.querySelectorAll=()=>[first,last];
 ui.ctx.openSettings();assert.equal(app.inert,true);
 last.focus();ui.key({key:'Tab'});assert.equal(doc.activeElement,first);
 ui.key({key:'Tab',shiftKey:true});assert.equal(doc.activeElement,last);
 ui.ctx.updateAvailable('9.9.9','변경 내용','',false);
 assert.equal(ui.ids.ovSettings.inert,true);assert.equal(ui.ids.ovUpdate.inert,false);
 ui.ctx.closeUpdateModal();assert.equal(ui.ids.ovSettings.inert,false);assert.equal(app.inert,true);
 ui.ctx.closeSettings();assert.equal(app.inert,false);assert.equal(doc.activeElement,opener);
});
test('Esc cannot skip the notice',async()=>{
 const ui=await open({},{tos_accepted:false});assert.ok(ui.open('ovTos'));
 ui.key({key:'Escape'});assert.ok(ui.open('ovTos'));
 await ui.ctx.acceptTos();assert.ok(!ui.open('ovTos'));          // 동의 체크 없이 확인만으로 닫힌다
 assert.doesNotMatch(html,/동의해 주세요|동의합니다|>동의함</);
});
test('the notice stays open when accepting it cannot be saved',async()=>{
 const ui=await open({accept_tos:async()=>({ok:false,error:'저장 실패'})},{tos_accepted:false});
 await ui.ctx.acceptTos();
 assert.ok(ui.open('ovTos'));assert.match(ui.toast(),/저장 실패/);
});
test('text colours reach 4.5:1 on every background they are used on',()=>{
 const vars=Object.fromEntries([...html.slice(0,html.indexOf('</style>')).matchAll(/(--[\w-]+):\s*(#[0-9a-f]{3,6})\b/gi)].map(m=>[m[1],m[2]]));
 const hex=c=>{c=vars[c]||c;assert.match(c,/^#/,c);c=c.slice(1);if(c.length===3)c=[...c].map(x=>x+x).join('');return [0,2,4].map(i=>parseInt(c.slice(i,i+2),16)/255);};
 const lum=c=>{const [r,g,b]=hex(c).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4);return .2126*r+.7152*g+.0722*b;};
 const ratio=(a,b)=>{const [x,y]=[lum(a),lum(b)].sort((p,q)=>q-p);return (x+.05)/(y+.05);};
 assert.equal(ratio('#000','#fff').toFixed(1),'21.0');
 const surfaces=['--card','--paper','--area','--soft','--foot'];
 for(const ink of ['--ink','--muted','--warn','--danger','--success','--point-ink','#5A5960'])
  for(const surface of surfaces)assert.ok(ratio(ink,surface)>=4.5,`${ink} on ${surface}: ${ratio(ink,surface).toFixed(2)}`);
 for(const [ink,surface] of [['#fff','--point'],['#fff','--point-2'],['#fff','--ink'],['--point-ink','--point-soft'],['--success','--success-soft'],['--danger','#FBE4E2'],['#fff','#A91D1C']])
  assert.ok(ratio(ink,surface)>=4.5,`${ink} on ${surface}: ${ratio(ink,surface).toFixed(2)}`);
 // 초점 테두리와 입력 칸 테두리는 바탕과 3:1 이상.
 for(const surface of surfaces)assert.ok(ratio('--focus',surface)>=3,surface);
 assert.ok(ratio('--edge','--card')>=3);
 // 포인트 빨강은 글자색으로 쓰지 않는다(글자는 더 짙은 --point-ink).
 assert.doesNotMatch(html,/[;{"\s]color:\s*var\(--point\)/);
 assert.doesNotMatch(html,/(?<![-\w])color:\s*'?#(?:7C7C80|8A8A8E|9298A0|B0B0B4|A6A6AA|A8A8AC|9A9A9E|85898F|B7791F|1F9E55)/i);
});
test('toast sits above the banner and the status bar',()=>{
 const bottom=Number(/#toast\{[^}]*bottom:(\d+)px/.exec(html)[1]);
 const bar=Number(/\.adbar\{[^}]*height:(\d+)px/.exec(html)?.[1]??100);
 assert.ok(bottom>=bar+26+10,`${bottom} vs ${bar}`);
});
test('the page cannot choose the promo address',()=>{
 assert.match(script,/function openPromo\(\)\{ api\(\)\.open_promo\(\); \}/);assert.doesNotMatch(script,/promo_url/);
});

test('a damaged download says so instead of looking finished',async()=>{
 const ui=await open({},{smart:true});const [id]=await startJobs(ui,1);
 ui.ctx.dlDone(id,{size:'1 MB',file:'a.mp4',compat_failed:true,damaged:true});
 assert.match(ui.ctx.metaFor(ui.S.jobs[id]).meta,/손상됐을 수 있음/);assert.match(ui.toast(),/다시 받아/);
});
// ---------------- FFmpeg 준비 ----------------
test('a failed FFmpeg install shows why and can be retried without a restart',async()=>{
 const ui=await open({},{ffmpeg_ok:false,ffmpeg_status:['인터넷 연결이 끊겼습니다',false,true]});   // 화면보다 먼저 실패한 경우
 assert.equal(ui.ids.ffText.textContent,'인터넷 연결이 끊겼습니다');assert.ok(ui.ids.ffNote.classList.has('on'));assert.equal(ui.ids.stRetry.style.display,'');
 ui.ctx.retryFfmpeg();
 assert.equal(ui.count('retry_ffmpeg'),1);assert.equal(ui.ids.stRetry.style.display,'none');
 ui.ctx.ffmpegStatus('디스크 공간이 부족합니다',false,true);
 assert.equal(ui.ids.stRetry.style.display,'');assert.equal(ui.ids.ffText.title,'디스크 공간이 부족합니다');
 ui.ctx.ffmpegStatus('준비 완료',true,false);
 assert.equal(ui.ids.stRetry.style.display,'none');assert.ok(!ui.ids.ffNote.classList.has('on'));
});
test('the first FFmpeg preparation explains itself, shows progress, and disappears at the end',async()=>{
 assert.match(html,/id="ffTitle"[^>]*>처음 한 번만, 영상 받을 때 쓰는 도구를 준비하고 있어요/);
 assert.match(html,/id="ffHint"[^>]*>링크를 먼저 넣어도 돼요\. 화질을 고르면 준비가 끝난 뒤 받아요/);
 assert.match(html,/id="ffTrack"><i class="bar-fill" id="ffFill"/);
 const ui=await open({},{ffmpeg_ok:false,ffmpeg_status:['필요한 파일 받는 중… 52.9 / 169.7 MB',false,false,31.2]});
 assert.equal(ui.ids.ffTitle.style.display,'');
 assert.equal(ui.ids.ffFill.style.width,'31.2%');
 assert.equal(ui.ids.ffFill.classList.contains('wait'),false);
 ui.ctx.ffmpegStatus('설치 중…',false,false,null);
 assert.equal(ui.ids.ffFill.style.width,'40%');
 assert.equal(ui.ids.ffFill.classList.contains('wait'),true);
 ui.ctx.ffmpegStatus('준비 완료',true,false,100);
 assert.equal(ui.ids.ffNote.classList.has('on'),false);
});
test('the FFmpeg preparation hint follows smart mode',async()=>{
 const changes=[];
 const backend={set_smart_mode:async enabled=>{changes.push(enabled);return {ok:true,enabled};}};
 const init={ffmpeg_ok:false,ffmpeg_status:['필요한 파일 받는 중…',false,false,20]};
 const off='링크를 먼저 넣어도 돼요. 화질을 고르면 준비가 끝난 뒤 받아요';
 const on='지금 링크를 넣으면 도구 준비가 끝난 뒤 이어서 받습니다';
 const ui=await open(backend,{...init,smart_mode:false});
 assert.equal(ui.ids.ffHint.textContent,off);
 await ui.ctx.toggleSmart();await flush();
 assert.deepEqual(changes,[true]);assert.equal(ui.ids.ffHint.textContent,on);
 await ui.ctx.toggleSmart();await flush();
 assert.deepEqual(changes,[true,false]);assert.equal(ui.ids.ffHint.textContent,off);
 const smart=await open(backend,{...init,smart_mode:true});
 assert.equal(smart.ids.ffHint.textContent,on);
});
test('a failed FFmpeg preparation hides the first-run progress copy but keeps the reason and retry',async()=>{
 const ui=await open({},{ffmpeg_ok:false,ffmpeg_status:['필요한 파일 준비 중…',false,false,null]});
 ui.ctx.ffmpegStatus('인터넷 연결이 끊겼습니다',false,true,null);
 assert.equal(ui.ids.ffTitle.style.display,'none');
 assert.equal(ui.ids.ffTrack.style.display,'none');
 assert.equal(ui.ids.ffHint.style.display,'none');
 assert.equal(ui.ids.ffText.textContent,'인터넷 연결이 끊겼습니다');
 assert.equal(ui.ids.stRetry.style.display,'');
});
test('a video saved without FFmpeg says what is missing',async()=>{
 const ui=await open({},{smart:true});const [id]=await startJobs(ui,1);
 ui.ctx.dlDone(id,{size:'1 MB',file:'a.mp4',without_ffmpeg:true});
 assert.match(ui.ctx.metaFor(ui.S.jobs[id]).meta,/완료 · 표지·제목 정보 없이 저장/);
});
// ---------------- 다운로드 목록 복원·선택값 영속화 ----------------
test('restored history keeps interrupted and missing-file states with retry metadata',async()=>{
 const old={id:'old1',url:'https://e.com/old',title:'중단 영상',sub:'MP4 720p',quality:'720p (HD)',fmt:'MKV',downloadPlaylist:true,
  status:'interrupted',pct:35,fileExists:false};
 const missing={id:'old2',url:'https://e.com/missing',title:'없어진 영상',sub:'MP4 1080p',quality:'1080p (FHD)',fmt:'MP4',
  status:'done',file:'a.mp4',files:['a.mp4'],fileCount:1,size:'1.0 MB',fileExists:false};
 const ui=await open({analyze:async url=>({ok:true,url,analysis_id:'a',title:'중단 영상',qualities:['1080p (FHD)','720p (HD)'],quality:'1080p (FHD)',playlist_mixed:true})}, {history:[old,missing]});
 assert.deepEqual(Array.from(ui.S.order),['old1','old2']);
 assert.equal(ui.S.jobs.old1.status,'interrupted');
 assert.equal(ui.ctx.metaFor(ui.S.jobs.old1).meta,'중단됨 · 앱이 꺼져 끝까지 받지 못했습니다');assert.deepEqual(acts(ui,'old1'),['retry','remove']);
 assert.equal(ui.S.jobs.old2.fileMissing,true);
 assert.match(ui.ctx.metaFor(ui.S.jobs.old2).meta,/^파일 없음/);assert.deepEqual(acts(ui,'old2'),['retry','folder','remove']);
 ui.ctx.retryJob('old1');await flush();
 assert.equal(ui.calls.find(c=>c[0]==='analyze')[1],'https://e.com/old');
 assert.equal(ui.S.modalQuality,'720p (HD)');assert.equal(ui.S.modalFormat,'MKV');
 assert.equal(ui.S.modalPlaylist,true);assert.equal(ui.S.retryOf,'old1');
});
test('damage and FFmpeg warnings look the same after a restart',async()=>{
 const base={url:'https://e.com/1',title:'영상',status:'done',file:'a.mp4',files:['a.mp4'],fileCount:1,size:'1.0 MB',statusText:'완료',fileExists:true};
 const ui=await open({},{smart:true,history:[{...base,id:'d1',damaged:true},{...base,id:'d2',compat_failed:true},
  {...base,id:'d3',without_ffmpeg:true},{...base,id:'d4',damaged:true,fileExists:false},{...base,id:'d5',damaged:true,statusText:'3개 중 2개 저장, 1개 실패'},{...base,id:'d6'}]});
 const meta=id=>ui.ctx.metaFor(ui.S.jobs[id]).meta;
 assert.match(meta('d1'),/손상됐을 수 있음/);assert.match(meta('d2'),/호환 MP4 변환 실패/);
 assert.match(meta('d3'),/^완료 · 표지·제목 정보 없이 저장/);assert.match(meta('d4'),/^파일 없음/);
 assert.ok(acts(ui,'d1').includes('retry'));assert.ok(acts(ui,'d4').includes('retry'));assert.ok(!acts(ui,'d6').includes('retry'));
 assert.match(meta('d5'),/손상됐을 수 있음.*3개 중 2개 저장/);assert.equal(meta('d6'),'완료 · 1.0 MB');
 ui.paste('https://e.com/9');await flush();const id=ui.S.order[0];           // 방금 끝난 항목도 같은 문구
 ui.ctx.dlDone(id,{size:'1.0 MB',file:'a.mp4',damaged:true,summary:''});assert.equal(meta(id),meta('d1'));
});
test('smart mode comes from backend state rather than local storage',async()=>{
 const ui=await open({}, {smart_mode:true});
 assert.equal(ui.S.smart,true);
 const backend=[];const ui2=await open({set_smart_mode:async enabled=>{backend.push(enabled);return {ok:true,enabled};}},{smart_mode:false});
 assert.equal(ui2.S.smart,false);
 await ui2.ctx.toggleSmart();await flush();
 assert.deepEqual(backend,[true]);assert.equal(ui2.S.smart,true);assert.equal(ui2.S.init.smart_mode,true);
});
test('automatic quality fallback is not stored as the next default',async()=>{
 const ui=await open({analyze:async url=>({ok:true,url,analysis_id:'a',title:'낮은 영상',qualities:['720p (HD)'],quality:'720p (HD)'})});
 ui.paste('https://e.com/low');await flush();
 assert.equal(ui.S.modalQuality,'720p (HD)');
 await ui.ctx.confirmDownload();await flush();
 const sent=ui.calls.find(c=>c[0]==='start_download');
 assert.equal(sent[3],'720p (HD)');assert.equal(sent[7],false);
 assert.equal(ui.S.init.quality,'1080p (FHD)');
});
test('an explicit quality or format choice becomes the session and backend default',async()=>{
 const ui=await open({analyze:async url=>({ok:true,url,analysis_id:'a',title:'영상',qualities:['1080p (FHD)','720p (HD)'],quality:'1080p (FHD)'})});
 ui.paste('https://e.com/1');await flush();
 ui.ctx.pickQuality('720p (HD)');ui.ctx.pickFormat('MKV');
 await ui.ctx.confirmDownload();await flush();
 const sent=ui.calls.find(c=>c[0]==='start_download');
 assert.equal(sent[3],'720p (HD)');assert.equal(sent[4],'MKV');assert.equal(sent[7],true);
 assert.equal(ui.S.init.quality,'720p (HD)');assert.equal(ui.S.init.format,'MKV');
});
test('mixed watch playlist defaults to one video and requires an explicit playlist choice',async()=>{
 const result={ok:true,url:'https://e.com/watch?v=1&list=PL',analysis_id:'a',title:'섞인 영상',qualities:['1080p (FHD)'],quality:'1080p (FHD)',is_playlist:false,playlist_mixed:true};
 const ui=await open({analyze:async()=>result});
 ui.paste(result.url);await flush();
 assert.equal(ui.ids.mPlaylistRow.style.display,'');assert.equal(ui.ids.mPlaylistAll.checked,false);
 await ui.ctx.confirmDownload();await flush();
 assert.equal(ui.calls.find(c=>c[0]==='start_download')[6],false);

 const ui2=await open({analyze:async()=>result});
 ui2.paste(result.url);await flush();ui2.ctx.pickPlaylist(true);
 await ui2.ctx.confirmDownload();await flush();
 assert.equal(ui2.calls.find(c=>c[0]==='start_download')[6],true);
});
test('a pure playlist remains a playlist download',async()=>{
 const result={ok:true,url:'https://e.com/playlist?list=PL',analysis_id:'a',title:'목록',qualities:['1080p (FHD)'],quality:'1080p (FHD)',is_playlist:true,playlist_count:3};
 const ui=await open({analyze:async()=>result});
 ui.paste(result.url);await flush();
 assert.equal(ui.ids.mPlaylistAll.disabled,true);assert.equal(ui.ids.mPlaylistAll.checked,true);
 assert.match(ui.ids.mPlaylistText.textContent,/영상 3개/);
 await ui.ctx.confirmDownload();await flush();
 assert.equal(ui.calls.find(c=>c[0]==='start_download')[6],true);
});
// ---------------- 스마트 모드 재생목록 확인 ----------------
const LIST='https://e.com/playlist?list=PL';
const listResult=(more={})=>({ok:true,url:LIST,analysis_id:'a',title:'목록',qualities:['1080p (FHD)'],quality:'1080p (FHD)',is_playlist:true,playlist_count:37,...more});
const type=(ui,id,text)=>{ui.ctx.document.getElementById(id).value=text;};
for(const [how,box,start] of [
 ['the main button',null,ui=>ui.ctx.pasteAnalyze()],
 ['a typed address','linkInput',ui=>ui.ctx.pasteAnalyze()],
 ['the first-screen box','emptyInput',ui=>ui.ctx.emptyLinkAnalyze()],
 ['Ctrl+V',null,ui=>ui.paste(LIST)]])
 test(`smart mode asks once before a whole playlist (${how})`,async()=>{
  const ui=await open({analyze:async()=>listResult(),read_clipboard:async()=>LIST},{smart:true});
  if(box)type(ui,box,LIST);
  start(ui);await flush();
  assert.ok(ui.open('ovPlaylist'));assert.equal(ui.ctx.document.activeElement,ui.ids.plKeep);
  assert.equal(ui.ids.plTitle.textContent,'목록');assert.match(ui.ids.plText.textContent,/영상 37개를 모두/);
  assert.equal(ui.count('start_download'),0);assert.equal(ui.S.order.length,0);
  start(ui);await flush();assert.equal(ui.count('analyze'),1);             // 묻는 동안 다시 눌러도 시작하지 않는다
  ui.ctx.answerPlaylist(true);ui.ctx.answerPlaylist(true);await flush();
  assert.equal(ui.count('start_download'),1);assert.equal(ui.calls.find(c=>c[0]==='start_download')[6],true);
  assert.equal(ui.open('ovPlaylist'),false);assert.equal(ui.open('ovPaste'),false);assert.equal(ui.ctx.isStarting(),false);
 });
test('cancelling the playlist question starts nothing and leaves the address',async()=>{
 for(const cancel of [ui=>ui.ctx.answerPlaylist(false),ui=>ui.key({key:'Escape'})]){
  const ui=await open({analyze:async()=>listResult()},{smart:true,history:[{id:'h1',url:'https://e.com/h',title:'이전 영상',status:'done',file:'h.mp4'}]});
  type(ui,'linkInput',LIST);ui.ids.linkInput.focus();
  ui.ctx.pasteAnalyze();await flush();assert.ok(ui.open('ovPlaylist'));
  cancel(ui);await flush();
  assert.equal(ui.open('ovPlaylist'),false);assert.equal(ui.count('start_download'),0);assert.equal(ui.S.order.length,1);
  assert.equal(ui.ids.linkInput.value,LIST);assert.equal(ui.ids.pasteLbl.textContent,'영상 받기');
  assert.equal(ui.ctx.isStarting(),false);assert.equal(ui.ids.pasteBtn.disabled,false);
  assert.equal(ui.ctx.document.activeElement,ui.ids.linkInput);
  ui.ctx.pasteAnalyze();await flush();assert.ok(ui.open('ovPlaylist'));     // 다시 누르면 다시 묻는다
  ui.ctx.answerPlaylist(true);await flush();assert.equal(ui.count('start_download'),1);assert.equal(ui.ids.linkInput.value,'');
 }
 const first=await open({analyze:async()=>listResult()},{smart:true});type(first,'emptyInput',LIST);
 first.ctx.emptyLinkAnalyze();await flush();first.ctx.answerPlaylist(false);await flush();
 assert.equal(first.ids.emptyInput.value,LIST);assert.equal(first.count('start_download'),0);
});
test('an unknown or zero playlist count is said plainly',async()=>{
 for(const playlist_count of [0,null,undefined,-1,'많음']){
  const ui=await open({analyze:async()=>listResult({playlist_count})},{smart:true});
  ui.paste(LIST);await flush();
  assert.ok(ui.open('ovPlaylist'));assert.match(ui.ids.plText.textContent,/^영상이 몇 개인지 확인하지 못했습니다/);
  assert.doesNotMatch(ui.ids.plText.textContent,/\d|null|undefined|NaN/);
 }
});
test('one video of a mixed address starts without the playlist question',async()=>{
 const url='https://e.com/watch?v=1&list=PL';
 const ui=await open({analyze:async()=>listResult({url,is_playlist:false,playlist_count:0,playlist_mixed:true})},{smart:true});
 ui.paste(url);await flush();
 assert.equal(ui.open('ovPlaylist'),false);assert.equal(ui.calls.find(c=>c[0]==='start_download')[6],false);
});
test('a late smart analysis never starts or asks after the address changed',async()=>{
 for(const result of [listResult(),listResult({is_playlist:false})]){
  const slow=deferred();const ui=await open({analyze:()=>slow.promise},{smart:true});
  type(ui,'emptyInput',LIST);ui.ctx.emptyLinkAnalyze();await flush();
  type(ui,'emptyInput','https://e.com/next');
  slow.resolve(result);await flush();
  assert.equal(ui.open('ovPlaylist'),false);assert.equal(ui.count('start_download'),0);assert.match(ui.toast(),/링크가 바뀌어/);
  assert.equal(ui.ids.emptyInput.value,'https://e.com/next');assert.equal(ui.ctx.isStarting(),false);
 }
});
test('the quality dialog is the only question for a playlist outside smart mode',async()=>{
 const ui=await open({analyze:async()=>listResult()});
 ui.paste(LIST);await flush();assert.ok(ui.open('ovPaste'));assert.equal(ui.open('ovPlaylist'),false);
 assert.match(ui.ids.mPlaylistText.textContent,/재생목록 전체.*37개/);assert.equal(ui.count('start_download'),0);
 await ui.ctx.confirmDownload();await flush();
 assert.equal(ui.open('ovPlaylist'),false);assert.equal(ui.count('start_download'),1);
});
test('update auto-check setting uses backend value and persists user choice',async()=>{
 const seen=[];const ui=await open({set_update_auto_check:async enabled=>{seen.push(enabled);return {ok:true,enabled};}},{update_auto_check:false});
 ui.ctx.openSettings();assert.equal(ui.ids.setUpdateAuto.checked,false);
 ui.ids.setUpdateAuto.checked=true;await ui.ctx.setUpdateAutoCheck();await flush();
 assert.deepEqual(seen,[true]);assert.equal(ui.S.init.update_auto_check,true);
});
test('update primary action uses only fixed backend actions and never receives a URL',async()=>{
 assert.doesNotMatch(script,/updUrl/);
 assert.match(script,/api\(\)\.open_update_page\(\)/);
 const ui=await open();
 ui.ctx.updateAvailable('1.12.1','변경 내용',false,false);
 assert.equal(ui.ids.updGo.textContent,'다운로드 페이지 열기');
 await ui.ids.updGo.click();await flush();
 assert.deepEqual(ui.calls.filter(c=>c[0]==='open_update_page'),[['open_update_page']]);
 assert.equal(ui.count('open_url'),0);

 const app=await open();
 app.ctx.updateAvailable('1.12.1','변경 내용',true,false);
 assert.equal(app.ids.updGo.textContent,'지금 업데이트');
 await app.ids.updGo.click();await flush();
 assert.deepEqual(app.calls.filter(c=>c[0]==='start_app_update'),[['start_app_update']]);
 assert.equal(app.count('open_update_page'),0);
});

test('a retryable update error keeps the in-app retry button',async()=>{
 const ui=await open();
 ui.ctx.updateAvailable('1.12.1','변경 내용','',false);
 ui.ctx.appUpdate('error',0,'저장하지 못해 업데이트를 시작하지 않았어요.',true);
 assert.equal(ui.ids.updModalGo.textContent,'다시 시도');
 assert.equal(ui.ids.updGo.textContent,'다시 시도');
 assert.match(ui.ids.updModalErr.textContent,/저장하지 못해/);
});
// ---------------- 새 화면 (2026-12-16) ----------------
test('clearing finished items asks first and keeps everything else',async()=>{
 const ui=await open({},{smart:true});
 ui.ctx.askClear();assert.equal(ui.open('ovClear'),false);assert.match(ui.toast(),/지울 완료 항목이 없습니다/);
 const [a,b]=await startJobs(ui,2);ui.ctx.dlDone(a,{file:'a.mp4'});ui.ctx.dlError(b,'HTTP Error 429','rate_limit');
 ui.ctx.askClear();assert.ok(ui.open('ovClear'));assert.match(ui.ids.clearText.textContent,/1개/);
 assert.equal(ui.count('forget_item'),0);ui.key({key:'Escape'});await flush();
 assert.equal(ui.open('ovClear'),false);assert.equal(ui.S.order.length,2);
 ui.ctx.askClear();await ui.ctx.confirmClear();assert.deepEqual(Array.from(ui.S.order),[b]);
});
test('a typed link starts without reading the clipboard; an empty box uses the clipboard',async()=>{
 const ui=await open();ui.ctx.document.getElementById('linkInput').value=' https://e.com/7 ';ui.ctx.renderPasteLabel();
 assert.equal(ui.ids.pasteLbl.textContent,'영상 받기');
 await ui.ctx.pasteAnalyze();await flush();
 assert.equal(ui.count('read_clipboard'),0);assert.equal(ui.calls.find(c=>c[0]==='analyze')[1],'https://e.com/7');
 assert.equal(ui.ids.linkInput.value,'');ui.ctx.closePaste();
 await ui.ctx.pasteAnalyze();await flush();assert.equal(ui.count('read_clipboard'),1);
 const bad=await open();bad.ctx.document.getElementById('linkInput').value='e.com';await bad.ctx.pasteAnalyze();
 assert.equal(bad.count('analyze'),0);assert.equal(bad.ids.linkInput.value,'e.com');assert.match(bad.toast(),/http/);   // 고칠 수 있게 남긴다
});
test('the first screen has a visible direct input path',async()=>{
 const ui=await open({}, {smart:true});
 assert.match(ui.ctx.emptyHTML(),/id="emptyInput"/);assert.match(ui.ctx.emptyHTML(),/직접 입력/);
 assert.match(ui.ctx.emptyHTML(),/class="main js-start"[^>]*>영상 받기<\/button>/);
 ui.ctx.document.getElementById('emptyInput').value=' https://e.com/direct ';
 await ui.ctx.emptyLinkAnalyze();await flush();
 assert.equal(ui.count('read_clipboard'),0);assert.equal(ui.calls.find(c=>c[0]==='analyze')[1],'https://e.com/direct');
 assert.equal(ui.ids.emptyInput.value,'');
 const bad=await open();bad.ctx.document.getElementById('emptyInput').value='e.com';await bad.ctx.emptyLinkAnalyze();
 assert.equal(bad.count('analyze'),0);assert.equal(bad.ids.emptyInput.value,'e.com');assert.match(bad.toast(),/http/);
});
test('the big area folds from the fourth item or in a small window',async()=>{
 const ui=await open({},{smart:true});const has=c=>ui.ctx.document.body.classList.has(c);
 assert.ok(has('is-empty'));assert.ok(!has('compact'));
 await startJobs(ui,3);assert.ok(!has('is-empty'));assert.ok(!has('compact'));
 ui.paste('https://e.com/4');await flush();assert.ok(has('compact'));assert.ok(!has('narrow'));
 const small=await open({},{smart:true});await startJobs(small,1);small.ctx.window.innerWidth=720;small.ctx.layout();
 const body=small.ctx.document.body.classList;assert.ok(body.has('compact'));assert.ok(body.has('narrow'));
});
test('the maximize button follows the real window state',async()=>{
 const ui=await open();ui.ctx.windowState(true);
 assert.equal(ui.ids.capMax.attrs['aria-label'],'이전 크기로');assert.ok(ui.ctx.document.body.classList.has('maxed'));
 ui.ctx.windowState(false);assert.equal(ui.ids.capMax.attrs['aria-label'],'최대화');
});
test('nothing is loaded from outside and no emoji stands in for an icon',()=>{
 const urls=[...html.matchAll(/(?:src|href)="([^"]+)"|(?<!\w)url\((assets[^)]*|http[^)]*|\/\/[^)]*)\)/g)].map(m=>m[1]||m[2]);
 assert.ok(urls.length>10);for(const u of urls)assert.match(u,/^(assets\/[\w.-]+|banner\.png|#i-[\w-]+|#i-\$\{name\})$/,u);
 for(const u of new Set(urls.filter(u=>u.startsWith('assets/'))))assert.ok(fs.existsSync(`${__dirname}/web_ui/${u}`),u);
 for(const [,name] of html.matchAll(/#i-([a-z]+)"/g))assert.ok(html.includes(`id="i-${name}"`),name);
 assert.doesNotMatch(html,/\p{Extended_Pictographic}/u);
});

// ---------------- 저장하지 못한 영상 · 저장이 막힌 목록 · 다른 형식으로 저장 ----------------
const KEPT='C:\\out\\.ssakssak-tmp\\dl-x';
test('a video that could not be saved offers saving again instead of downloading again',async()=>{
 let answer={ok:true};const ui=await open({save_recovered:async()=>answer});
 ui.ctx.addJob('x','영상','','MP4 · 1080p','https://e.com/9');ui.ctx.dlError('x','완성 파일을 옮기지 못했습니다','output',KEPT);
 assert.deepEqual(acts(ui,'x'),['save','recovery','remove']);
 assert.match(ui.ctx.metaFor(ui.S.jobs.x).meta,/저장하지 못함.*보관/);
 ui.ctx.showJobError('x');assert.ok(ui.ids.mErrFix.textContent.includes(KEPT));assert.equal(ui.ids.mErrRetryLbl.textContent,'다시 저장');
 await ui.ids.mErrRetry.onclick();
 assert.equal(ui.open('ovPaste'),false);assert.equal(ui.count('save_recovered'),1);assert.equal(ui.count('analyze'),0);
 assert.equal(ui.S.jobs.x.status,'retry');await ui.ctx.saveAgain('x');assert.equal(ui.count('save_recovered'),1);
 ui.ctx.dlError('x','또 실패','output');assert.deepEqual(acts(ui,'x'),['save','recovery','remove']);      // 보관한 곳을 잊지 않는다
 answer={ok:false,error:'잠깐 실패'};await ui.ctx.saveAgain('x');assert.equal(ui.S.jobs.x.status,'error');assert.equal(ui.toast(),'잠깐 실패');
 answer={ok:false,missing:true,error:'없음'};await ui.ctx.saveAgain('x');assert.deepEqual(acts(ui,'x'),['retry','remove']);
 ui.ctx.dlError('x','실패','output',KEPT);ui.ctx.dlDone('x',{file:'a.mp4',files:['a.mp4'],fileCount:1});
 assert.equal(ui.S.jobs.x.recovery,'');
 // 일반 실패 안내는 그대로다.
 ui.ctx.dlError('x','429','rate_limit');ui.ctx.showJobError('x');assert.equal(ui.ids.mErrRetryLbl.textContent,'다시 시도');
});
test('a restored row still offers saving again, and removing it says where the file is',async()=>{
 const ui=await open({forget_item:async()=>({ok:true,finished:false,kept:KEPT})},{history:[{id:'x',title:'영상',status:'interrupted',recovery:KEPT}]});
 assert.deepEqual(acts(ui,'x'),['save','recovery','remove']);
 await ui.ctx.removeJob('x');assert.equal(ui.S.order.length,0);assert.ok(ui.toast().includes(KEPT));
});
test('rows stay when the list cannot be saved, and clearing stops at the first failure',async()=>{
 const ui=await open({forget_item:async()=>({ok:false,unsaved:true,error:'저장하지 못해 지우지 못했습니다'})},
  {history:['a','b'].map(id=>({id,title:id,status:'done',file:'a.mp4',files:['a.mp4']}))});
 await ui.ctx.clearDone();
 assert.equal(ui.S.order.length,2);assert.equal(ui.count('forget_item'),1);assert.equal(ui.toast(),'저장하지 못해 지우지 못했습니다');
});
test('the notice about an unsaved list stays until a retry succeeds',async()=>{
 let ok=false;const ui=await open({save_history:async()=>({ok})},{history_unsaved:true}),on=()=>ui.ids.saveNote.classList.has('on');
 assert.ok(on());await ui.ctx.retrySaveHistory();assert.ok(on());assert.match(ui.toast(),/아직 저장하지 못했습니다/);
 ok=true;await ui.ctx.retrySaveHistory();assert.equal(on(),false);
 ui.ctx.historyUnsaved(true);assert.ok(on());
 assert.equal((await open()).ids.saveNote?.classList.has('on')??false,false);
});
test('a file saved in another format is named by its real format',async()=>{
 const ui=await open();ui.ctx.addJob('x','demo','','MP4 · 1080p','https://e.com/9');
 ui.ctx.dlDone('x',{file:'demo.webm',files:['demo.webm'],fileCount:1,compat_failed:true,sub:'WEBM · 1080p'});
 assert.match(ui.toast(),/MP4로 바꾸지 못해 WEBM 파일로 저장했습니다/);
 assert.match(ui.ctx.metaFor(ui.S.jobs.x).meta,/원본 형식\(WEBM\)으로 저장/);assert.equal(ui.S.jobs.x.sub,'WEBM 1080p');
});

// ---------------- 번들 엔진 전용 화면 ----------------
test('settings explain the bundled engine and expose no manual refresh or restore controls',()=>{
 assert.match(html,/받기 엔진은 앱에 함께 들어 있습니다/);
 assert.match(html,/엔진만 따로 바꾸는 기능은 없습니다/);
 assert.doesNotMatch(html,/engine_refresh|engine_restore_builtin|engineRefresh|engineRestore|mErrEngine|updates\/engine\.json/);
});
test('site-forbidden failures lead with the site; YouTube keeps update guidance prominent',async()=>{
 const ui=await open({check_updates:async()=>({ok:true,kind:'uptodate',version:'1.11.9'})});
 ui.ctx.addJob('x','작업','','MP4','https://e.com/1');
 ui.ctx.dlError('x','HTTP Error 403: Forbidden','forbidden');
 ui.ctx.showJobError('x');
 assert.equal(ui.ids.mErrCause.textContent,'이 사이트가 다운로드를 막았어요.');
 assert.match(ui.ids.mErrFix.textContent,/다른 영상을 받거나 나중에 다시 시도/);
 assert.doesNotMatch(ui.ids.mErrFix.textContent,/앱 업데이트/);
 assert.notEqual(ui.ids.mErrUpdate.style.display,'none');
 assert.equal(ui.ids.mErrUpdate.className,'bare muted');
 ui.ctx.addJob('y','유튜브 작업','','MP4','https://www.youtube.com/watch?v=abc');
 ui.ctx.dlError('y','HTTP Error 403: Forbidden','forbidden');
 ui.ctx.showJobError('y');
 assert.match(ui.ids.mErrFix.textContent,/앱 업데이트/);
 assert.equal(ui.ids.mErrUpdate.className,'mid');
 ui.ctx.checkUpdatesFromError();await flush();
 assert.equal(ui.count('check_updates'),1);
 assert.equal(ui.open('ovPaste'),false);
 assert.ok(ui.open('ovSettings'));
 assert.equal(ui.count('engine_refresh'),0);
 ui.ctx.dlError('x','저장 폴더에 파일을 쓸 수 없습니다','output');
 ui.ctx.showJobError('x');
 assert.equal(ui.ids.mErrUpdate.style.display,'none');
});
// ---------------- 종료 저장 실패 · 저장 폴더 안내 · 종료 확인 문구 ----------------
test('exit confirmation says clearly what happens to unfinished downloads',async()=>{
 const ui=await open({}, {history:[{id:'d1',title:'받는 영상',status:'downloading',sub:'MP4 1080p'}]});
 ui.ctx.showExit();
 assert.ok(ui.open('ovExit'));
 assert.match(ui.ids.exitSub.textContent,/1개/);
 assert.match(html,/id="exitDetail"[^>]*>[^<]*중단[^<]*다시 받기/);
});
test('a failed save at exit asks to retry or exit anyway',async()=>{
 const answers=[{ok:false,reason:'history',error:'목록을 저장하지 못했어요'},{ok:true}];
 const ui=await open({exit_confirmed:async()=>answers.shift()||{ok:true}});
 await ui.ctx.closeExit();await flush();
 assert.ok(ui.open('ovSaveFail'));
 assert.match(ui.ids.saveFailText.textContent,/저장하지 못했/);
 await ui.ctx.retryExitSave();await flush();
 assert.equal(ui.open('ovSaveFail'),false);
 assert.deepEqual(ui.calls.filter(c=>c[0]==='exit_confirmed'),[['exit_confirmed'],['exit_confirmed']]);
 const ui2=await open({exit_confirmed:async()=>({ok:false,reason:'history'})});
 await ui2.ctx.closeExit();await flush();
 assert.ok(ui2.open('ovSaveFail'));
 await ui2.ctx.forceExit();await flush();
 assert.deepEqual(ui2.calls.filter(c=>c[0]==='exit_confirmed'),[['exit_confirmed'],['exit_confirmed',true]]);
});
test('a save failure stays on top of the first-run notice and the update notice and takes the keyboard',async()=>{
 for(const init of [{tos_accepted:false},{}]){
  const ui=await open({exit_confirmed:async()=>({ok:false,reason:'history'})},init);
  if(init.tos_accepted===false)assert.ok(ui.open('ovTos'));
  else ui.ctx.updateAvailable('9.9.9','변경 내용','',false);
  await ui.ctx.closeExit();await flush();
  assert.ok(ui.open('ovSaveFail'));
  assert.equal(ui.ctx.overlays.at(-1).id,'ovSaveFail');
  assert.equal(ui.ids.ovTos.inert,init.tos_accepted===false);
  assert.equal(ui.ids.ovUpdate.inert,init.tos_accepted!==false);
  assert.equal(ui.ids.ovSaveFail.inert,false);
  const doc=ui.ctx.document;
  assert.equal(doc.activeElement,ui.ids.saveFailRetry);
  const [force,retry]=[ui.ctx.document.getElementById('saveFailForce'),ui.ids.saveFailRetry];
  ui.ids.ovSaveFail.querySelectorAll=()=>[force,retry];
  retry.focus();ui.key({key:'Tab'});
  assert.equal(doc.activeElement,force);
  ui.key({key:'Tab',shiftKey:true});
  assert.equal(doc.activeElement,retry);
 }
 const zi=id=>Number(new RegExp(`id="${id}"[^>]*style="z-index:(\\d+)"`).exec(html)?.[1]||60);
 assert.ok(zi('ovSaveFail')>zi('ovTos')&&zi('ovSaveFail')>zi('ovUpdate'));
 assert.ok(zi('ovExit')>zi('ovTos')&&zi('ovExit')>zi('ovUpdate'));
 const ui3=await open({},{tos_accepted:false,history:[{id:'d1',title:'받는 영상',status:'downloading',sub:'MP4 1080p'}]});
 ui3.ctx.showExit();
 assert.equal(ui3.ctx.overlays.at(-1).id,'ovExit');
 assert.equal(ui3.ids.ovTos.inert,true);
 assert.equal(ui3.ctx.document.activeElement,ui3.ids.exitStay);
});
test('the save folder is shown as text, not an editable input',async()=>{
 assert.doesNotMatch(html,/<input id="setPath"/);
 const ui=await open();
 ui.ctx.openSettings();
 assert.equal(ui.ids.setPath.textContent,ui.S.saveDir);
});
test('changing the save folder explains failure, cancel and success',async()=>{
 let answer={ok:false,error:'저장 폴더를 바꾸지 못했어요. 디스크 여유 공간을 확인해 주세요'};
 const ui=await open({pick_folder:async()=>answer});
 const before=ui.S.saveDir;
 await ui.ctx.pickFolder();await flush();
 assert.equal(ui.S.saveDir,before);assert.match(ui.toast(),/바꾸지 못했어요/);
 answer={ok:false,cancelled:true};
 await ui.ctx.pickFolder();await flush();
 assert.equal(ui.S.saveDir,before);assert.match(ui.toast(),/그대로/);
 answer={ok:true,path:'D:\\새폴더'};
 await ui.ctx.pickFolder();await flush();
 assert.equal(ui.S.saveDir,'D:\\새폴더');
 assert.equal(ui.ids.setPath.textContent,'D:\\새폴더');
});
test('no impossible legacy smart-mode localStorage migration is attempted',()=>{
 // v1.11.9는 ssk_smart를 썼지만 pywebview의 private_mode=True 기본값 때문에 실행 사이에 보존되지 않는다.
 assert.doesNotMatch(script,/ssk_smart|migrate_legacy_smart_mode/);
});

// ---------------- 문제 보내기 ----------------
test('report button sends the error kind, and says what to do when the browser fails',async()=>{
 const ui=await open({report_problem:async()=>({ok:true})},{smart:true});
 ui.ctx.addJob('x','실패한 작업','','MP4','https://e.com/9');ui.ctx.dlError('x','HTTP Error 429','rate_limit');ui.ctx.showJobError('x');
 await ui.ids.mErrReport.click();
 assert.deepEqual(ui.calls.filter(c=>c[0]==='report_problem'),[['report_problem','rate_limit','HTTP Error 429']]);
 assert.equal(ui.toast(),'');
 await ui.ctx.reportProblem();
 assert.deepEqual(ui.calls.filter(c=>c[0]==='report_problem')[1],['report_problem','','']);
 const broken=await open({report_problem:async()=>({ok:false,copy:'x'})});
 await broken.ctx.reportProblem();
 assert.match(broken.toast(),/열지 못했습니다/);
 assert.equal((html.match(/>문제 보내기</g)||[]).length,2);
});
// ---------------- 스마트 모드: 기본값과 취소 ----------------
test('smart mode keeps the MP3 default',async()=>{
 const q='음성만 (MP3)';
 const ui=await open({analyze:async url=>({ok:true,url,title:'곡',qualities:['1080p (FHD)',q],quality:q})},{smart:true,quality:q});
 ui.paste('https://e.com/1');await flush();
 assert.equal(ui.calls.find(c=>c[0]==='start_download')[3],q);
});
test('smart mode can be cancelled while it analyses',async()=>{
 const answer=deferred();const ui=await open({analyze:()=>answer.promise},{smart:true});
 ui.paste('https://e.com/1');await flush();
 assert.equal(ui.ids.smartStop.style.display,'');
 const request=ui.calls.find(c=>c[0]==='analyze')[2];assert.ok(request);
 vm.runInContext("stopSmart()",ui.ctx);await flush();
 assert.deepEqual(ui.calls.filter(c=>c[0]==='cancel_analysis'),[['cancel_analysis',request]]);
 assert.equal(ui.ctx.isStarting(),false);assert.equal(ui.ids.smartStop.style.display,'none');
 answer.resolve({ok:true,url:'https://e.com/1',title:'늦은 영상',qualities:['1080p (FHD)'],quality:'1080p (FHD)'});await flush();
 assert.equal(ui.count('start_download'),0);
});
test('a refused format offers the app update',async()=>{
 const ui=await open({analyze:async()=>({ok:false,error:'Requested format is not available',error_kind:'quality'})});
 ui.paste('https://e.com/1');await flush();
 assert.notEqual(ui.ids.mErrUpdate.style.display,'none');
});
