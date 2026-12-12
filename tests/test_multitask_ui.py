import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def chromium():
    candidates = [shutil.which(name) for name in ('chromium', 'google-chrome', 'chrome', 'msedge')]
    for base in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        for name in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
            candidates.append(Path(os.environ.get(base, '')) / name)
    return next((str(path) for path in candidates if path and Path(path).is_file()), None)


class ResultParser(HTMLParser):
    result = None

    def handle_starttag(self, tag, attrs):
        if tag == 'body':
            self.result = dict(attrs).get('data-result')


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class MultiTaskTests(unittest.TestCase):
    def test_scoped_server_limits(self):
        # Reuse the monitor suite's isolated home, database and MCP host.
        from test_monitor import MonitorTests
        host = MonitorTests()
        host.setUp()
        self.addCleanup(host.doCleanups)
        self.addCleanup(host.tearDown)
        server = host.load_server()
        with server.routing.connection(True) as db:
            db.executemany("""INSERT INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                VALUES (?,'room','task','','read-only','low','','dsh','completed',?,?,?,'{}')""",
                [(f'job-{i}', i, i, i) for i in range(1, 53)])
        for result, count in [
            (server.open_codex_monitor(conversation_id='room'), 50),
            (server._route_result(lambda: None, 'room'), 50),
            (server.get_codex_state(conversation_id='room'), 50),
            (server.get_codex_state(conversation_id='room', limit=3), 3),
            (server.get_codex_state(conversation_id='room', all_history=True), 15),
            (server.get_codex_state(conversation_id='room', all_history=True, limit=20), 20),
        ]:
            self.assertEqual(len(result.structuredContent['sessions']), count)

        with server.routing.connection(True) as db:
            db.execute("UPDATE jobs SET conversation='foreign' WHERE started>2")
        page = server.get_codex_state(conversation_id='room', all_history=True, include_conversation_tasks=True).structuredContent
        self.assertEqual(len(page['history_session_ids']), 15)
        self.assertEqual(len(page['sessions']), 17)
        self.assertEqual([s['session_id'] for s in page['sessions'] if s['conversation_id']=='room'], ['job-2','job-1'])
        searched = server.get_codex_state(conversation_id='room', all_history=True, include_conversation_tasks=True,
                                          query='job-48').structuredContent
        self.assertEqual(searched['history_session_ids'], ['job-48'])
        self.assertEqual({s['session_id'] for s in searched['sessions']}, {'job-1','job-2','job-48'})

    @unittest.skipUnless(shutil.which('node'), 'Node.js is unavailable')
    def test_conversation_cohort_order_and_activity(self):
        script = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
const source = fs.readFileSync('app.ts', 'utf8');
const contents = source.replace('void boot();', '').replace(/^import \{[\s\S]*?\} from '[^']+';/, '');
const js = require('esbuild').buildSync({stdin:{contents, loader:'ts', resolveDir:process.cwd()},
  bundle:true, format:'esm', treeShaking:false, write:false}).outputFiles[0].text;
const window = {}; window.parent = window;
const {computeMultiTaskCohort,latestTaskActivity} = require('node:vm').runInNewContext(
  js + '\n;({computeMultiTaskCohort,latestTaskActivity})', {window});
function job(id, start, end, conversation_id = 'a') {
  return {session_id:id, conversation_id, dispatch_ids:[id], updated_ms:end ?? start, cwd:'/repo',
    status:end === null ? 'running' : 'completed',
    turns:[{started_ms:start, duration_s:end != null && start != null ? (end-start)/1000 : null, events:[]}]};
}
const ids = (jobs, conv='a') => Array.from(computeMultiTaskCohort(jobs, conv), s=>s.session_id);
for (const count of [1,2,3,8,32,50]) {
  for (const gap of [0,500,300000]) {
    const jobs=Array.from({length:count},(_,i)=>job('task-'+i,i*(10+gap),i*(10+gap)+20));
    const foreign=job('foreign',0,null,'b'), anonymous=job('anonymous',0,null,'');
    assert.deepEqual(ids([foreign,...jobs,anonymous]),jobs.map(s=>s.session_id).reverse());
    assert.deepEqual(ids([...jobs,anonymous],''),['anonymous']);
  }
}
const a=job('a',10,null), b=job('b',10,null), c=job('c',20,null);
const done=job('done',12,35), failed=job('failed',15,33), aborted=job('aborted',15,30);
failed.status='failed'; aborted.status='aborted';
const unknown=job('unverified',null,18); unknown.status='unverified';
const jobs=[c,failed,done,b,unknown,a,aborted];
assert.deepEqual(ids(jobs),['a','b','c','done','failed','aborted','unverified']);
a.updated_ms=1000; b.updated_ms=2000; a.session_id='rollout';
assert.deepEqual(ids(jobs),['rollout','b','c','done','failed','aborted','unverified']);

const task=job('activity',0,null), turn=task.turns[0];
const activity=()=>latestTaskActivity(task).text;
turn.events=[{kind:'commentary',text:'任务已派发，等待 Codex 启动并写入事件流...'}];
assert.equal(latestTaskActivity(task).waiting,true);
turn.events.push({kind:'commentary',text:'## 检查配置\n下一行'});
assert.equal(activity(),'检查配置');
const ev={kind:'command',cmd:'git status',phase:'waiting'};
turn.events.push(ev);
assert.equal(activity(),'$ git status（等待结果）');
Object.assign(ev,{phase:'returned',exit_code:0});
assert.equal(activity(),'已执行：$ git status');
for(const wrapper of [
  String.raw`"C:\Program Files\PowerShell\7\pwsh.exe" -Command 'rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py'`,
  `powershell.exe -NoProfile -Command 'rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py'`,
  `powershell.exe -NoProfile -ExecutionPolicy Bypass -Command 'rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py'`,
  'cmd.exe /c rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py',
  'cmd.exe /d /s /c rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py',
  `bash -lc 'rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py'`,
]) {
  ev.cmd=wrapper;
  assert.equal(activity(),'已执行：$ rg -n "^MAX_PAYLOAD_BYTES" plugin/state_payload.py');
}
for (const shell of ['bash -lc','sh -c','zsh -c','pwsh -c']) {
  ev.cmd=shell+' "git status"';
  assert.equal(activity(),'已执行：$ git status');
}
for (const plain of [`'git status'`, `"git status"`, 'git status']) {
  ev.cmd=plain;
  assert.equal(activity(),'已执行：$ git status');
}
ev.cmd='git status';
Object.assign(ev,{phase:'error',exit_code:7});
assert.equal(activity(),'命令退出 7：$ git status');
turn.events.push({kind:'file_change',changes:[{path:'/repo/a.ts',kind:'add'},{path:'b.ts'}]});
assert.equal(activity(),'新建文件：a.ts 等 2 个文件');
task.status='failed'; assert.equal(activity(),'命令退出 7：$ git status');
task.status='aborted'; assert.equal(activity(),'任务已中止 · 共执行 1 条命令');
task.status='completed'; assert.equal(activity(),'共执行 1 条命令');
turn.final_message='\n### **完成** [检查](https://example.com)\n第二行';
assert.equal(activity(),'完成 检查');
"""
        subprocess.run(['node', '-'], input=script, encoding='utf-8', cwd=ROOT/'ui-src', check=True, timeout=20)

    @unittest.skipUnless(chromium(), 'Chromium browser is unavailable')
    def test_built_sidebar_with_two_executors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            shutil.copyfile(ROOT/'plugin/ui/app.html', path/'panel.html')
            (path/'index.html').write_text(HOST_PAGE, encoding='utf-8')
            server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=directory))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                proc = subprocess.run([
                    chromium(), '--headless', '--disable-gpu', '--disable-background-networking',
                    '--no-first-run', '--no-sandbox', '--no-proxy-server', '--force-prefers-reduced-motion',
                    '--user-data-dir=' + str(path/'profile'), '--virtual-time-budget=30000', '--dump-dom',
                    f'http://127.0.0.1:{server.server_port}/index.html',
                ], capture_output=True, encoding='utf-8', errors='replace', timeout=60, check=True)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            parser = ResultParser()
            parser.feed(proc.stdout)
            self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-2000:])


HOST_PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="starting">
<iframe id="panel" style="width:340px;height:640px;border:0"></iframe><script>
const panel = document.querySelector('iframe'), calls = [];
const baseline = Date.now() - 60000;
function job(id,executor,start) {
  return {session_id:id, dispatch_ids:[id], project:'project', cwd:'/repo', executor, conversation_id:'ag',
    status:'running', updated_ms:start, display_title:'检查工作目录中的全部文件并整理检查结果',
    turns:[{turn_id:id, dispatch_id:id, started_ms:start, executor, status:'running', prompt:'日志 '+id,
      final_message:'',files:[],events:[]}]};
}
const codex=job('pending-codex','codex',baseline), dsh=job('work-dsh','dsh',baseline+1000);
const ct=codex.turns[0], dt=dsh.turns[0];
ct.events=Array.from({length:64},(_,i)=>({kind:'commentary',text:'正在读取项目文件 '+i}));
ct.events.push({kind:'command',phase:'waiting',cmd:'ls',call_id:'command',started_ms:baseline,
  output:'output line\n'.repeat(100),exit_code:null});
const foreign={...job('foreign','dsh',baseline+1),conversation_id:'other'};
const snapshot={sessions:[codex,foreign],conversation_id:'ag',route_executor:'codex',history_version:3,
  executors:{codex:{available:true},dsh:{available:true}}};
const post = obj => panel.contentWindow.postMessage({jsonrpc:'2.0',...obj},location.origin);
let polls=0, lastLimit;
const stops=[], replies=[], answers=[], steers=[];
window.addEventListener('message', e=>{
  if(e.source!==panel.contentWindow || e.data?.id == null) return;
  const {method,params,id}=e.data;
  let result={};
  if(method==='ui/initialize') result={protocolVersion:params.protocolVersion,
    hostInfo:{name:'Test host',version:'1'},hostCapabilities:{serverTools:{}},hostContext:{theme:'light'}};
  if(method==='tools/call') {
    calls.push(params.name);
    if(params.name==='get_codex_state') {polls++; lastLimit=params.arguments.limit;}
    result={content:[],structuredContent:params.name==='get_codex_state'?snapshot:{installed_version:'2.3.0'}};
    if(params.name==='cancel_monitor_dispatch') {
      stops.push(params.arguments);
      result={content:[],structuredContent:{requested:true}};
    }
    if(params.name==='steer_monitor_dispatch') {
      const args=params.arguments;
      steers.push(args);
      result={content:[],structuredContent:{steer_receipt:{...args,delivery_state:'accepted'}}};
    }
    if(params.name==='continue_monitor_dispatch') {
      const args=params.arguments;
      replies.push(args);
      if(replies.length<=2) result={isError:true,content:[],structuredContent:{error:'资源冲突，请重试',code:'resource_conflict'}};
      else {
        const child=job(args.dispatch_id,'dsh',Date.now());
        Object.assign(child.turns[0],{origin:'panel',conversation_id:'ag',prompt:args.reply});
        snapshot.sessions.unshift(child);
        snapshot.sessions.find(s=>s.turns[0].dispatch_id===args.parent_dispatch_id).turns[0].can_continue=false;
        result={content:[],structuredContent:{...snapshot,focus_dispatch_id:args.dispatch_id,dispatch_receipt:{dispatch_id:args.dispatch_id}}};
      }
    }
    if(params.name==='reply_to_monitor_question') {
      const args=params.arguments;
      answers.push(args);
      if(answers.length<3) result={isError:true,content:[],structuredContent:{error:'问题版本已更新，请刷新后重试'}};
      else {
        const turn=snapshot.sessions.flatMap(s=>s.turns).find(t=>t.dispatch_id===args.dispatch_id);
        turn.pending_questions=[];
        snapshot.pending_questions=snapshot.pending_questions.filter(n=>n.dispatch_id!==args.dispatch_id);
        turn.latest_question_reply={...args,delivery_state:'accepted'};
        result={content:[],structuredContent:{reply_receipt:turn.latest_question_reply}};
      }
    }
  }
  post({id,result});
});
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function check(value,why){if(!value) throw Error(why)}
function contrast(el,card){
  const style=node=>panel.contentWindow.getComputedStyle(node);
  const rgb=color=>color.match(/[\d.]+/g).map(Number);
  const bg=rgb(style(card).backgroundColor), wash=rgb(style(el).backgroundColor), alpha=wash[3]??1;
  const blended=bg.map((n,i)=>n*(1-alpha)+wash[i]*alpha);
  const luminance=values=>values.slice(0,3).reduce((sum,n,i)=>{
    const s=n/255;
    return sum+[.2126,.7152,.0722][i]*(s<=.04045?s/12.92:((s+.055)/1.055)**2.4);
  },0);
  const fg=luminance(rgb(style(el).color)), back=luminance(blended);
  return (Math.max(fg,back)+.05)/(Math.min(fg,back)+.05);
}
async function until(condition,label) {
  for(let i=0;i<150;i++){if(condition())return;await pause(10)}
  throw Error('Waiting for '+label);
}
async function run(){
  panel.src='panel.html';
  const doc=()=>panel.contentDocument;
  const q=s=>doc().querySelector(s), qa=s=>Array.from(doc().querySelectorAll(s));
  const card=id=>q('.mt-card[data-sid="'+id+'"]');
  const refresh=async()=>{
    let synced=false;
    const observer=new MutationObserver(()=>{synced=doc().documentElement.dataset.syncLabel==='实时同步'});
    observer.observe(doc().documentElement,{attributes:true,attributeFilter:['data-sync-label']});
    try {
      const before=polls; q('#refresh-btn').click();
      await until(()=>polls>before && synced,'poll response ('+doc().documentElement.dataset.syncLabel+')');
    } finally {observer.disconnect()}
  };
  await until(()=>q('#chat-feed .step-out'),'initial Codex log');
  // Bind the host conversation, as when opening the embedded monitor.
  post({method:'ui/notifications/tool-result',params:{content:[],structuredContent:snapshot}});
  await until(()=>doc().documentElement.dataset.route==='codex','initial route'); await pause(50);
  check(q('#multi-task-deck').hidden && !q('.chat-pane').classList.contains('is-multitask'),'single mode');
  check(q('.compact-switcher').offsetHeight>0,'single task picker');
  const scroll=q('#chat-scroll'), feed=q('#chat-feed'), first=feed.firstElementChild;
  const out=q('.step-out');
  scroll.scrollTop=170; out.scrollTop=48;
  check(scroll.scrollTop===170 && out.scrollTop===48,'initial reading position');
  snapshot.sessions=[dsh,foreign,codex]; await refresh();
  check(!q('#multi-task-deck').hidden && q('.chat-pane').classList.contains('is-multitask'),'multi mode');
  check(qa('.mt-card').length===2 && qa('.mt-card')[0]===card(codex.session_id),'order and scope');
  check(q('#multi-deck-summary').textContent==='2 运行中' && qa('.mt-progress .is-waiting').length===2,'both meters');
  check(card(dsh.session_id).querySelector('.is-waiting.mt-activity').textContent.includes('等待 DSH'),'honest waiting');
  const reading=()=>check(feed.firstElementChild===first && scroll.scrollTop===170 && out.scrollTop===48 &&
    card(codex.session_id).getAttribute('aria-pressed')==='true',['Codex node, selection and scroll',feed.firstElementChild===first,scroll.scrollTop,out.scrollTop,card(codex.session_id).getAttribute('aria-pressed')].join(' '));
  reading();
  check(lastLimit===50 && q('#mt-expand-btn').hidden,'current limit and two-card controls');
  const deckTop=q('#multi-task-deck').getBoundingClientRect().top;
  scroll.scrollTop=400; check(q('#multi-task-deck').getBoundingClientRect().top===deckTop,'deck pinned'); scroll.scrollTop=170;
  check(q('.compact-switcher').offsetHeight===0,'collapsed compact switcher');
  q('#mt-history-btn').click();
  check(q('#task-picker').open && q('.task-options').offsetHeight>0,'history opens');
  check(q('.task-options').getBoundingClientRect().top>=q('.mt-deck-head').getBoundingClientRect().bottom-1,'history placement');
  q('#mt-history-btn').click(); check(!q('#task-picker').open,'history closes');
  dt.events.push({kind:'commentary',text:'DSH 正在分析'}); await refresh();
  check(card(dsh.session_id).textContent.includes('DSH 正在分析'),'live DSH activity'); reading();
  for(const [status,label] of [['completed','已完成'],['failed','执行失败'],['aborted','已中止']]){
    dt.status=dsh.status=status; dt.duration_s=3; dt.final_message='## **本轮结果**\n详情';
    await refresh();
    check(card(dsh.session_id).querySelector('.mt-status').textContent.includes(label),'DSH '+status);
    check(card(codex.session_id).querySelector('.mt-status').textContent.includes('运行中'),'Codex still running');
    check(q('.side-item[data-sid="work-dsh"] .status-dot.'+(status==='completed'?'done':status)),'sidebar '+status);
    reading();
  }
  const rail=q('#chat-feed .turn-progress.is-waiting');
  const railStyle=doc().createElement('style');
  railStyle.textContent='#chat-feed .turn-progress.is-waiting {transform:translateX(-500vw)}';
  doc().head.append(railStyle);
  // Seed the observer result: Chromium virtual time does not schedule intersections reliably.
  rail.setAttribute('data-offscreen','');
  ct.events.push({kind:'commentary',text:'Codex 新活动'}); await refresh();
  check(rail.isConnected && rail.hasAttribute('data-offscreen'),'log updates preserve an offscreen progress pause');
  railStyle.remove();
  check(feed.firstElementChild===first && q('.step-out')===out && scroll.scrollTop===170 && q('.step-out').scrollTop===48,'changed log keeps both scroll positions');
  scroll.scrollTop=250; codex.session_id='real-rollout'; await refresh();
  check(card('real-rollout').getAttribute('aria-pressed')==='true' && scroll.scrollTop===250,'selected rollout migration');
  card(dsh.session_id).click();
  check(feed.textContent.includes('日志 work-dsh') && card(codex.session_id).dataset.status==='running','inspect DSH');
  check(q('#mixed-route').textContent.includes('下次派发给 Codex'),'inspection route label');
  card(codex.session_id).click(); check(scroll.scrollTop===250 && q('.step-out').scrollTop===48,'restore Codex scroll');
  check(doc().documentElement.dataset.route==='codex' && !calls.includes('set_monitor_executor'),'route untouched');

  const peer=job('second-codex','codex',baseline+1000);
  snapshot.sessions=[peer,codex]; await refresh();
  check(new Set(qa('.mt-disambig').map(el=>el.textContent)).size===2,'same-executor suffixes');
  check(qa('.mt-disambig').every(el=>el.offsetWidth>0 && el.offsetWidth>=el.scrollWidth),'visible short IDs');
  snapshot.sessions=[codex,dsh];
  for (const route of ['codex','dsh']) {
    snapshot.route_executor=route; await refresh();
    for (const theme of ['light','dark']) {
      if(doc().documentElement.dataset.theme!==theme) q('#theme-btn').click();
      await pause(200);
      for(const [executor,accent] of Object.entries(theme==='light'?{codex:'#b5532f',dsh:'#2563eb'}:{codex:'#d9784f',dsh:'#4d8bff'})){
        const el=q('.mt-card[data-executor="'+executor+'"]'), css=panel.contentWindow.getComputedStyle(el);
        check(css.getPropertyValue('--provider').trim()===accent,route+' '+theme+' '+executor+' accent');
        check(el.offsetHeight===54 && el.scrollWidth<=el.clientWidth,'compact card geometry');
        for(const label of el.querySelectorAll('.mt-exec,.mt-status,.mt-view-tag,.mt-title,.mt-activity')){
          const labelStyle=panel.contentWindow.getComputedStyle(label), ratio=contrast(label,el);
          check(ratio>=4.5,[theme,route,executor,label.className,ratio,labelStyle.color,labelStyle.backgroundColor,css.backgroundColor].join(' '));
        }
      }
    }
  }
  panel.style.width='960px'; await pause(30);
  const cards=qa('.mt-card').map(el=>el.getBoundingClientRect());
  check(cards[0].top===cards[1].top && cards[0].right<cards[1].left,'wide two-column deck');
  const scope=q('.sidebar [data-history-scope]');
  scope.value='all'; scope.dispatchEvent(new Event('change'));
  snapshot.sessions.push(foreign); snapshot.history_session_ids=[foreign.session_id]; await refresh();
  check(!q('.side-item[data-sid="work-dsh"]') && card(dsh.session_id),'cards survive a disjoint history page');
  check(q('.side-item[data-sid="foreign"]') && !card('foreign'),'all-history scope only changes history');
  ct.status=codex.status='completed'; ct.duration_s=30; await refresh();
  check(qa('.mt-card').length===2,'completed wave');
  check(!q('#multi-deck-list').hidden, 'keep aborted task visible');
  dt.status=dsh.status='completed'; await refresh();
  check(q('#multi-deck-list').hidden, 'completed tasks folded');
  q('#mt-heading').click();
  check(!q('#multi-deck-list').hidden,'reopen completed tasks');
  q('#mt-heading').click();await refresh();
  check(q('#multi-deck-list').hidden,'preserve folded deck on refresh');
  q('#mt-heading').click();
  dt.status=dsh.status='aborted'; await refresh();
  card(codex.session_id).click();
  for(const detail of qa('#chat-feed details')) detail.open=true;
  await until(()=>q('.step-out')?.textContent.includes('output line'),'expanded command body');
  scroll.scrollTop=250; q('.step-out').scrollTop=48;
  check(scroll.scrollTop===250 && q('.step-out').scrollTop===48,'reading completed log');
  const solo=job('later','codex',baseline+90000); snapshot.sessions.unshift(solo); await refresh();
  const selected=()=>q('.mt-card.is-selected')?.dataset.sid;
  check(lastLimit===15 && !card('foreign'),'history limit and isolation');
  check(qa('.mt-card').length===3 && qa('.mt-card')[0]===card('later') && q('#mt-expand-btn').hidden,'three including sequential');
  check(selected()===codex.session_id && scroll.scrollTop===250 && q('.step-out').scrollTop===48,'completed log stays selected');
  panel.style.width='340px';
  delete snapshot.history_session_ids;
  scope.value='current'; scope.dispatchEvent(new Event('change'));
  const expand=q('#mt-expand-btn'), deck=q('#multi-task-deck'), list=q('#multi-deck-list');
  for(let i=3;i<32;i++){
    const old=job('older-'+i,'codex',baseline-i*300000);
    old.status=old.turns[0].status='completed'; old.turns[0].duration_s=1;
    snapshot.sessions.unshift(old);
    if([3,7,31].includes(i)){
      await refresh();
      check(qa('.mt-card').length===i+1 && !expand.hidden && !card('foreign'),'complete deck '+(i+1));
    }
  }
  check(card('later')===list.firstElementChild && card('older-31')===list.lastElementChild,'large deck order');
  check(q('#multi-deck-summary').textContent==='共 32 笔 · 1 运行中 · 30 已完成 · 1 已中止','status summary');
  check(list.clientHeight<=214 && list.scrollHeight>list.clientHeight,'collapsed scrolling list');
  expand.click();
  check(deck.classList.contains('is-deck-expanded') && expand.getAttribute('aria-expanded')==='true' &&
    expand.textContent==='收起' && list.clientHeight>212,'expand');
  await refresh();
  check(deck.classList.contains('is-deck-expanded'),'expanded across polls');
  expand.click();
  check(!deck.classList.contains('is-deck-expanded') && expand.getAttribute('aria-expanded')==='false' &&
    expand.textContent==='展开全部' && list.clientHeight<=214,'collapse');

  const menu=q('#conversation-menu'), stop=q('[data-menu-stop]'), del=q('[data-menu-delete]');
  const menuFor=(id,container)=>q('#'+container+' [data-more-session="'+id+'"]').click();
  const left=job('left','codex',baseline), right=job('right','dsh',baseline+1000);
  for(const row of [left,right]){
    const t=row.turns[0];
    row.dispatch_ids=['old-'+row.session_id,'live-'+row.session_id];
    t.dispatch_id=row.dispatch_ids[1]; t.cancel_token=crypto.randomUUID().replaceAll('-','');
  }
  snapshot.sessions=[left,right]; panel.style.width='960px'; await refresh();
  card('left').click();
  menuFor('right','side-list');
  check(!menu.hidden && !stop.disabled && !del.disabled && stop.textContent.includes('中止本单'),'wide DSH menu');
  stop.click(); check(!stops.length && stop.textContent.includes('确认中止本单'),'confirm scoped DSH stop');
  stop.click(); await until(()=>stops.length===1 && menu.hidden,'send DSH stop');
  check(stops[0].dispatch_id==='live-right' && stops[0].run_token===right.turns[0].cancel_token &&
    stops[0].conversation_id==='ag' && !stops[0].all_history && selected()==='left','stop the row, keep reading');

  menuFor('left','side-list');
  stop.click();
  const nextRunToken=crypto.randomUUID().replaceAll('-','');
  left.turns[0].cancel_token=nextRunToken;
  await refresh();
  check(stop.disabled && !del.disabled,'stale menu cannot target a replacement run');
  stop.click(); check(stops.length===1,'no stale stop');
  menu.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  right.status=right.turns[0].status='completed'; await refresh();
  menuFor('right','side-list'); check(stop.disabled && !del.disabled,'finished row allows delete only');
  menu.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  panel.style.width='340px'; await pause(40); q('#mt-history-btn').click();
  menuFor('left','task-options');
  check(!stop.disabled && !menu.hidden,'compact Codex menu');
  stop.click(); check(stops.length===1 && stop.textContent.includes('确认中止本单'),'confirm scoped Codex stop');
  stop.click(); await until(()=>stops.length===2 && menu.hidden,'send Codex stop');
  check(stops[1].dispatch_id==='live-left' && stops[1].run_token===nextRunToken,'stop correct Codex turn');
  check(!calls.includes('delete_monitor_chat') && !calls.includes('set_monitor_executor'),'no delete or reroute');

  Object.assign(left.turns[0],{conversation_id:'ag',can_continue:false});
  Object.assign(right.turns[0],{conversation_id:'ag',can_continue:true,continue_revision:'right-rev'});
  await refresh();
  const form=()=>q('form[data-parent]'), input=()=>form()?.querySelector('textarea');
  const type=text=>{input().value=text;input().dispatchEvent(new Event('input',{bubbles:true}));};
  card('left').click();
  const replyDrawer=()=>form().closest('.reply-drawer');
  check(!replyDrawer().open, 'steer form starts folded');
  replyDrawer().querySelector('summary').click();
  type('left draft'); input().focus(); input().setSelectionRange(2,4);
  const originalInput=input();
  const button=()=>form().querySelector('button');
  check(!input().disabled && !input().readOnly && !button().disabled && button().textContent==='插队发送' &&
    form().querySelector('small').textContent==='本轮正在执行，发送后将在下一步插队介入。','steer ready during run');
  const shortcut=(meta=false)=>input().dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',ctrlKey:!meta,metaKey:meta,bubbles:true}));
  left.turns[0].events.push({kind:'commentary',text:'updated while typing'});
  // Poll without clicking a button that would take focus from the editor.
  post({method:'ui/notifications/tool-result',params:{content:[],structuredContent:snapshot}});
  await until(()=>feed.textContent.includes('updated while typing'),'live transcript update');
  check(input()===originalInput && doc().activeElement===input() && input().selectionStart===2 &&
    input().selectionEnd===4 && input().value==='left draft','preserve editor, cursor and draft');
  card('right').click(); check(!input().value && !button().disabled,'terminal turn ready with an empty draft');
  check(!replyDrawer().open,'continuation starts folded');
  replyDrawer().querySelector('summary').click();
  button().click(); check(!input().validity.valid && replies.length===0,'empty reply requires text');
  type('right draft'); card('left').click();
  check(input().value==='left draft' && doc().activeElement===input() && input().selectionStart===2 && input().selectionEnd===4,'restore parent draft and selection');
  shortcut();
  await until(()=>steers.length===1 && !input().value,'send steer during run');
  check(steers[0].dispatch_id==='live-left' && steers[0].message==='left draft' && steers[0].origin==='panel' &&
    form().querySelector('small').textContent==='插队指令已提交，将在下一步介入。','steer notice shown');
  type('left draft'); input().focus(); input().setSelectionRange(2,4);
  for(const status of ['completed','aborted','failed']){
    left.status=left.turns[0].status=status; left.turns[0].can_continue=true; await refresh();
    check(!button().disabled && button().textContent==='回复并继续' && form().querySelector('small').textContent==='发送后，将在原会话开始下一轮。' &&
      input().value==='left draft' && replies.length===0,'manual continuation '+status);
  }
  left.status=left.turns[0].status='running'; left.turns[0].can_continue=false;
  right.status=right.turns[0].status='running'; right.turns[0].can_continue=false;
  const questions=[{id:'one',header:'范围',question:'第一题：检查哪些文件？',multiSelect:true,
    options:[{label:'源文件',description:'包含所有代码'},{label:'测试',description:'包含测试用例'}]},
    {id:'two',question:'第二题：何时执行？',options:[{label:'现在',description:'立即运行'},{label:'稍后',description:'等待确认'}]}];
  snapshot.pending_questions=[left,right].map(row=>{
    const t=row.turns[0];
    t.pending_questions=[{question_id:'same',attempt_id:'attempt',revision:1,kind:'user_input',
      source:row===left?'codex_rpc':'dsh_question',reply_route:row===left?'live_rpc':'dsh_bridge',notification_state:'pending',questions}];
    return {question_id:'same',conversation_id:'ag',session_id:row.session_id,dispatch_id:t.dispatch_id,executor:row.executor,task_title:row.session_id,header:'范围'};
  });
  await refresh();
  const notices=()=>qa('#question-notices button'), question=()=>q('form.question-card');
  const choices=()=>qa('.question-option'), texts=()=>qa('.question-card textarea');
  const submit=()=>question().querySelector('[type=submit]'), sent=()=>q('.question-reply'), status=()=>sent()?.querySelector('[role=status]').textContent;
  check(!form() && answers.length===0 && replies.length===0 && notices().length===2,'question priority, no automatic send');
  for(const [row,label] of [[left,'Codex 等你回复'],[right,'DSH 等你回复']]){
    for(const list of ['#multi-deck-list','#side-list','#task-options']){
      check(q(list+' [data-sid="'+row.session_id+'"]').textContent.includes(label),'badge '+list+' '+label);
    }
  }
  notices()[1].click(); check(selected()==='right' && doc().activeElement===question(),'jump to other question');
  check(q('#thread-meta').textContent.includes('DSH 等你回复') && question().textContent.includes('面板已提醒，等待原对话同步') && submit().disabled,'pending sync');
  const fill=(input,value)=>{input.value=value;input.dispatchEvent(new Event('input',{bubbles:true}));};
  choices()[0].click(); fill(texts()[0],'右侧草稿');
  notices()[0].click(); check(selected()==='left' && !texts()[0].value && choices().every(b=>b.getAttribute('aria-pressed')==='false'),'same question id isolated');
  check(['第一题：检查哪些文件？','第二题：何时执行？','包含所有代码','包含测试用例','立即运行','等待确认'].every(s=>question().textContent.includes(s)),'original questions and descriptions');
  for(const b of choices()) b.click();
  check(choices().map(b=>b.getAttribute('aria-pressed')).join()==='true,true,false,true','multi and single choices');
  fill(texts()[0],'手动补充'); texts()[0].focus(); texts()[0].setSelectionRange(1,3);
  const oldQuestionInput=texts()[0];
  left.turns[0].pending_questions[0].notification_state='notified';
  post({method:'ui/notifications/tool-result',params:{content:[],structuredContent:snapshot}});
  await until(()=>question().textContent.includes('已提醒原对话'),'official hook synced');
  check(oldQuestionInput===texts()[0] && doc().activeElement===oldQuestionInput && oldQuestionInput.selectionStart===1 && oldQuestionInput.selectionEnd===3,'question editor survives repaint');
  notices()[1].click(); check(texts()[0].value==='右侧草稿' && choices()[0].getAttribute('aria-pressed')==='true','right answer survives switch');
  notices()[0].click(); check(texts()[0].value==='手动补充' && doc().activeElement===texts()[0] && !submit().disabled,'left answer survives switch');
  submit().click(); question().requestSubmit();
  check(submit().disabled && submit().textContent==='发送中…','sending guard');
  await until(()=>question().querySelector('[role=alert]').textContent.includes('问题版本已更新'),'inline question conflict');
  submit().click(); await until(()=>answers.length===2 && !submit().disabled,'retry unchanged answer');
  check(answers[1].reply_id===answers[0].reply_id && texts()[0].value==='手动补充','question retry id and draft');
  fill(texts()[0],'修改补充'); submit().click();
  await until(()=>answers.length===3 && status()==='已提交，等待执行器确认送达…','accepted');
  check(answers[2].reply_id!==answers[1].reply_id && answers[2].dispatch_id==='live-left' && answers[2].conversation_id==='ag' &&
    answers[2].question_id==='same' && answers[2].expected_question_revision===1 && answers[2].origin==='panel' &&
    answers[2].answers.one.answers.join()==='源文件,测试,修改补充' && answers[2].answers.two.answers.join()==='稍后','exact answer payload');
  left.turns[0].latest_question_reply.delivery_state='claimed'; await refresh();
  check(!question() && status()==='已提交，等待执行器确认送达…','claimed awaits confirmation');
  left.turns[0].latest_question_reply.delivery_state='delivered'; await refresh();
  check(status()==='已送达' && notices().length===1 && notices()[0].dataset.sid==='right','delivered by worker, peer still waiting');
  check(qa('.question-reply-value').map(el=>el.textContent).join('|')==='源文件|测试|修改补充|稍后','sent choices and free text stay visible');
  right.turns[0].pending_questions=[]; snapshot.pending_questions=[];
  right.turns[0].can_continue=true; right.status=right.turns[0].status='completed'; await refresh();
  card('right').click(); check(input().value==='right draft','independent right draft');
  shortcut(); form().requestSubmit();
  await until(()=>form().querySelector('[role=alert]').textContent.includes('资源冲突'),'inline conflict');
  check(replies.length===1 && input().value==='right draft','double submit and failure preserve draft');
  shortcut(true);
  await until(()=>replies.length===2 && !form().querySelector('button').disabled,'retry');
  check(replies[1].dispatch_id===replies[0].dispatch_id,'retry uses same ID');
  type('edited reply'); shortcut();
  await until(()=>replies.length===3 && !!feed.querySelector('.round-pair[data-origin="panel"]') && feed.textContent.includes('edited reply') && !feed.textContent.includes('面板回复'),'child focus and origin');
  check(replies[2].dispatch_id!==replies[0].dispatch_id && replies[2].parent_dispatch_id==='live-right' &&
    replies[2].expected_parent_revision==='right-rev' && replies[2].origin==='panel' && replies[2].reply==='edited reply','edited draft identity');
  check(form().dataset.parent===replies[2].dispatch_id && !input().value,'focus child, clear draft');

}
run().then(()=>document.body.dataset.result='passed',error=>document.body.dataset.result=String(error.stack));
</script>'''
