// Reads and drives the running app's own window through the WebView2 debugging port.
// Usage: node ui_drive.cjs <port> state | download <url> <video|audio> <quality text>
'use strict';
const [port, action, ...args] = process.argv.slice(2);
const wait = ms => new Promise(r => setTimeout(r, ms));

async function main(){
  const pages = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
  const page = pages.find(p => p.type === 'page' && /index\.html/.test(p.url)) || pages.find(p => p.type === 'page');
  if(!page) throw new Error('no page: ' + JSON.stringify(pages));
  const socket = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((ok, no) => { socket.onopen = ok; socket.onerror = () => no(new Error('no socket')); });
  let id = 0; const waiting = new Map();
  socket.onmessage = m => { const d = JSON.parse(m.data); waiting.get(d.id)?.(d); waiting.delete(d.id); };
  const run = expression => new Promise(ok => {
    waiting.set(++id, d => ok(d.result?.exceptionDetails ? {error: JSON.stringify(d.result.exceptionDetails).slice(0, 400)} : d.result?.result?.value));
    socket.send(JSON.stringify({id, method: 'Runtime.evaluate', params: {expression, awaitPromise: true, returnByValue: true}}));
  });
  const until = async (expression, ms) => {
    for(const end = Date.now() + ms; Date.now() < end; await wait(250)) if(await run(expression) === true) return true;
    return false;
  };
  const state = () => run(`({title: document.getElementById('appTitle')?.textContent, version: S.init?.version,
    ffmpegReady: S.init?.ffmpeg_ok === true,
    ffText: document.getElementById('ffText').textContent, saveDir: S.saveDir,
    list: document.getElementById('list').innerText.slice(0, 600),
    overlays: [...document.querySelectorAll('.overlay.on')].map(o => o.id)})`);
  let out;
  if(action === 'state') out = await state();
  else if(action === 'download'){
    const [url, tab, quality] = args, steps = {};
    await run(`(() => { const i = document.getElementById('linkInput').offsetParent ? document.getElementById('linkInput') : document.getElementById('emptyInput');
      i.focus(); i.value = ${JSON.stringify(url)}; i.dispatchEvent(new Event('input', {bubbles: true})); })()`);
    await run(`document.getElementById('linkInput').offsetParent ? document.getElementById('pasteBtn').click() : emptyLinkAnalyze()`);
    steps.analysed = await until(`!!S.analyze || getComputedStyle(document.getElementById('mErr')).display !== 'none'`, 90000);
    steps.popup = await run(`({title: document.getElementById('mTitle').textContent, meta: document.getElementById('mMeta').textContent,
      choices: document.getElementById('mPicker').innerText, error: document.getElementById('mErr').innerText})`);
    if(tab === 'audio') await run(`document.getElementById('tabAudio').click()`);
    else if(quality) steps.picked = await run(`(() => { const b = [...document.querySelectorAll('#mPicker button, #mPicker [role=radio], #mPicker label')].find(e => e.innerText.includes(${JSON.stringify(quality)})); b?.click(); return !!b; })()`);
    await run(`document.getElementById('mConfirm').click()`);
    steps.closed = await until(`!document.getElementById('ovPaste').classList.contains('on')`, 15000);
    steps.finished = await until(`tally().active === 0`, 180000);
    out = {...steps, ...await state()};
  }
  console.log(JSON.stringify(out));
  socket.close();
}
main().then(() => process.exit(0), e => { console.log(JSON.stringify({error: String(e)})); process.exit(1); });
