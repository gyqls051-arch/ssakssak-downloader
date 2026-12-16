const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(__dirname+'/web_ui/index.html','utf8');
test('one inline promo; no launch/exit advertisements',()=>{
 assert.equal((html.match(/class="adbar"/g)||[]).length,1);
 assert.doesNotMatch(html,/id="ovStart"|class="exit-ad"/);
});
test('idle exit is immediate; downloads retain confirmation',()=>{
 const code=html.slice(html.indexOf('function showExit()'),html.indexOf('function openPromo()'));
 for(const active of [0,2]){
  let closed=0,shown=false;const elements={};
  const ctx={tally:()=>({active}),api:()=>({exit_confirmed:()=>closed++}),openOverlay:id=>{shown=id==='ovExit';},$:id=>elements[id]||(elements[id]={textContent:'',style:{}})};
  vm.createContext(ctx);vm.runInContext(code,ctx);ctx.showExit();
  assert.equal(closed,active===0?1:0);assert.equal(shown,active>0);
 }
});
test('startup update modal says a new version is out and installs only on request',()=>{
 assert.match(html,/id="ovUpdate"/);
 assert.match(html,/id="updHead">새 버전이 나왔어요</);assert.match(html,/id="updModalGo"[^>]*>지금 업데이트</);
 assert.match(html,/설치는 '지금 업데이트'를 눌렀을 때만 시작/);
 const code=html.slice(html.indexOf('let updUrl ='),html.indexOf('/* ── 키보드:'));
 const elements={};
 const makeEl=()=>({textContent:'',title:'',disabled:false,style:{},onclick:null,
  classes:new Set(),classList:{add(c){this.s.add(c);},remove(c){this.s.delete(c);}}});
 const opened=[];
 const ctx={S:{init:{version:'1.11.1'}},openOverlay:id=>opened.push(id),closeOverlay(){},toast(){},api:()=>({start_app_update:async()=>({ok:true}),open_url:()=>{}}),
  $:id=>{if(!elements[id]){const e=makeEl();e.classList.s=e.classes;elements[id]=e;}return elements[id];}};
 vm.createContext(ctx);vm.runInContext(code,ctx);
 ctx.updateAvailable('1.11.2','https://github.com/gyqls051-arch/ssakssak-downloader/releases/tag/v1.11.2','',false);
 assert.deepEqual(opened,['ovUpdate']);
 assert.equal(elements.updModalVer.textContent,'v1.11.2');
});
test('safeImageUrl allows validated image data URIs and https thumbnails only',()=>{
 const code=html.slice(html.indexOf('function safeImageUrl('),html.indexOf('function newJobId()'));
 const ctx={URL};
 vm.createContext(ctx);vm.runInContext(code,ctx);
 assert.equal(ctx.safeImageUrl('data:image/jpeg;base64,/9j/4AAQ=='),'data:image/jpeg;base64,/9j/4AAQ==');
 assert.equal(ctx.safeImageUrl('data:image/png;base64,iVBORw0KGgo='),'data:image/png;base64,iVBORw0KGgo=');
 assert.equal(ctx.safeImageUrl('data:image/webp;base64,UklGRg=='),'data:image/webp;base64,UklGRg==');
 assert.equal(ctx.safeImageUrl('https://cdn.example.com/thumb.jpg'),'https://cdn.example.com/thumb.jpg');
 assert.equal(ctx.safeImageUrl('data:image/svg+xml;base64,PHN2Zz4='),'');
 assert.equal(ctx.safeImageUrl('javascript:alert(1)'),'');
 assert.equal(ctx.safeImageUrl('http://cdn.example.com/thumb.jpg'),'');
});
test('every failure explains cause and next step; stop asks first',()=>{
 const code=html.slice(html.indexOf('const ERROR_GUIDE'),html.indexOf('async function analyzeUrl'));
 const ctx={};vm.createContext(ctx);vm.runInContext(code+';this.explain=explainError',ctx);
 const cause=raw=>ctx.explain(raw).cause;
 for(const raw of ['로그인이 필요한 영상입니다.','HTTP Error 429: Too Many Requests','timed out','Unsupported URL: x','???','',undefined]){
  assert.ok(ctx.explain(raw).cause);assert.ok(ctx.explain(raw).fix);
 }
 assert.match(cause('Sign in to confirm your age'),/로그인/);
 assert.match(cause('Sign in to confirm you are not a bot'),/막았습니다/);
 assert.match(cause('private or non-global network destination blocked'),/주소/);
 assert.match(cause('Unable to download webpage: timed out'),/인터넷/);
 assert.match(html,/if\(action === 'remove'\) button\.onclick = \(\) => askStop\(id\)/);
});
test('innerHTML receives only fixed markup or escaped values',()=>{
 const uses=[...html.matchAll(/(\w+)\.innerHTML = ([^;]+);/g)].map(m=>m[2]).sort();
 assert.deepEqual(uses,["''",'PLAY','PLAY','emptyHTML()','html','svg','svg','svg']);
 // svg 는 코드에 이름이 적힌 아이콘뿐이다.
 assert.match(html,/function icon\(name\)\{ return `<svg class="ico\$\{name === 'play' \|\| name === 'stop' \? ' fill' : ''\}"><use href="#i-\$\{name\}"\/><\/svg>`; \}/);
 for(const m of html.matchAll(/(?<![\w.])icon\(([^)]*)\)/g))assert.match(m[1],/^('[a-z]+'|name|look)$/,m[0]);
 const picker=html.slice(html.indexOf('function renderPicker()'),html.indexOf('function pickFormat'));
 const holes=[...picker.matchAll(/\$\{([^}]+)\}/g)].map(m=>m[1]);
 for(const hole of holes)assert.match(hole,/^(escapeHtml\(\w+\)|short|on\?' on':''|sel\?' on':'')$/);
 assert.doesNotMatch(html,/insertAdjacentHTML|outerHTML|document\.write|\beval\(/);
});
test('offline banner fallback has fixed OFFCUT image, AD marking and accessible alt text',()=>{
 const start=html.indexOf('<div class="adbar"');
 const end=html.indexOf('</div>\n\n<!-- 다운로드',start);
 const banner=html.slice(start,end);
 assert.match(banner,/src="banner\.png"/);
 assert.match(banner,/alt="OFFCUT STUDIO 광고 배너"/);
 assert.match(banner,/aria-label="광고: OFFCUT STUDIO 알아보기"/);
 assert.match(banner,/<span class="adtag">AD<\/span>/);
 assert.match(banner,/추천 도구 · AD/);
 assert.doesNotMatch(banner,/제휴|자매|우리 (?:제품|서비스)|계열사/);
 assert.match(banner,/onclick="openPromo\(\)"/);
 assert.match(html,/\.ad-img\{[^}]*object-fit:contain/);
 const py=fs.readFileSync(__dirname+'/main.py','utf8');
 assert.match(py,/PROMO_URL\s*=\s*"https:\/\/www\.offcut\.dev\/"/);
});
