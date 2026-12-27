"""Run details must refresh while open, leave themselves alone when nothing changed, and ignore obsolete async responses."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_live_run_drawer_refresh_and_navigation():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    page = Path(__file__).parents[1] / "src/kx/views/dashboard.html"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const page = fs.readFileSync(process.argv[1], 'utf8');
new vm.Script(page.split('<script>').pop().split('</script>')[0]);
const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    const classes = new Set();
    elements.set(id, {children: [], scrollTop: 0, events: {},
      classList: {add: x => classes.add(x), remove: x => classes.delete(x), contains: x => classes.has(x),
        toggle: (x, on) => on ? classes.add(x) : classes.delete(x)},
      replaceChildren(...children) { this.children = children; }, setAttribute() {},
      addEventListener(name, handler) {this.events[name] = handler;}});
  }
  return elements.get(id);
}
let timer;
const pushed = [];
const context = vm.createContext({document: {getElementById: element, addEventListener() {}, hidden: false},
  h: (...args) => args, history: {replaceState() {}, pushState(_, __, u) { pushed.push(u); }, back() { pushed.push('back'); }},
  location: {search: '', hash: ''}, COMP: 'fixture', TAB: 'runs', changes: 0, setOffline() {}, tickAgo() {},
  Date, Promise, lastLoad: Date.now(), load() {}, tickUpdated() {}, syncPicks() {}, setInterval: fn => timer = fn});
vm.runInContext(page.slice(page.indexOf('const drawer ='), page.indexOf('// -- a run\'s training telemetry')), context);
vm.runInContext(page.slice(page.lastIndexOf('setInterval(() =>'), page.indexOf('// -- startup')), context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  let count = 0, fresh = true;  // fresh: the next build reads data that differs from the last
  context.openDrawer(async () => { if (fresh) context.changes++; return ['sample-' + (++count)]; }, 'run=r1', true);
  await flush();
  assert.deepEqual(pushed, ['?comp=fixture#runs/run=r1']);  // Back closes it
  const drawer = element('drawer'); drawer.scrollTop = 234;
  vm.runInContext('drawerState.updated=0', context);
  timer(); await flush();
  assert.equal(count, 2); assert.equal(drawer.children.at(-1), 'sample-2');
  assert.equal(drawer.scrollTop, 234);
  fresh = false; vm.runInContext('drawerState.updated=0', context);
  timer(); await flush();  // a timed refresh that read nothing new leaves the drawer as it was
  assert.equal(count, 3); assert.equal(drawer.children.at(-1), 'sample-2');
  context.refreshDrawer(); await flush();  // one asked for by hand draws again
  assert.equal(drawer.children.at(-1), 'sample-4');
  fresh = true;
  let finish;
  context.openDrawer(() => new Promise(resolve => finish = resolve), 'run=old', true);
  context.openDrawer(async () => ['new-run'], 'run=new', true);
  await flush(); finish(['obsolete']); await flush();
  assert.equal(drawer.children.at(-1), 'new-run');
  let finishClosed;
  context.openDrawer(() => new Promise(resolve => finishClosed = resolve), 'run=closing', true);
  context.closeDrawer(true); finishClosed(['late']); await flush();
  assert.equal(pushed.at(-1), 'back');  // closing by hand takes back the entry its opening added
  assert.equal(drawer.classList.contains('open'), false);
  assert.notEqual(drawer.children.at(-1), 'late');
  let finishPending, calls=0;
  context.openDrawer(() => {calls++; return new Promise(resolve => finishPending=resolve);}, 'run=pending', true);
  timer(); timer(); assert.equal(calls, 1);
  finishPending(['finished']); await flush();
  console.log('live refresh, preserved scrolling, navigation/close races and overlapping polls passed');
})().catch(error => {console.error(error); process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", script, str(page)], text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_chart_labels_and_storage_commands_keep_the_right_references():
    """Run numbers may go backwards. A copied fetch command must be valid even for a tricky filename."""
    import json
    import shlex

    from kx.cli.main import build_parser

    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    page = Path(__file__).parents[1] / "src/kx/views/dashboard.html"
    script = r'''
const fs = require("fs"), vm = require("vm"), assert = require("assert/strict");
const page = fs.readFileSync(process.argv[1], "utf8");
const ctx = vm.createContext({showRun: id => id});
for (const [start, end] of [["function ticksBetween(", "const dayTicks"],
    ["function originOf(", "function scorePanel("], ["function fetchCommand(", "function fileRow("]]) {
  vm.runInContext(page.slice(page.indexOf(start), page.indexOf(end)), ctx);
}
const axis = ctx.runAxis([{x:1, run:"r0035"}, {x:2, run:"r0001", permanent:"gpu~0123456789ab/r35"}]);
assert.equal(axis.xFmt(2), "r0001");
assert.equal(axis.onPoint(2), "r0001");
assert.match(axis.tipTitle(2), /r0001 · gpu/);
assert.equal(axis.xFmt(1), "r0035");
assert.equal(axis.onPoint(1), "r0035");
assert.deepEqual([...axis.xTicks(1, 2, 6)], [1, 2]);
assert.deepEqual([...axis.xTicks(21, 51, 3)], [21, 31, 41, 51]);
assert.match(ctx.searchRefs({run:"r0001", permanent:"gpu~0123456789ab/r35"}), /r0001 .*gpu\/r35/);
for (const [low, high] of [[1e-24, 2e-24], [1, 1 + Number.EPSILON], [-5, 6]]) {
  const ticks = ctx.niceTicks(low, high);
  assert(ticks.length && ticks.length < 20);
  assert(ticks.every(t => Number.isFinite(t) && t >= low && t <= high));
}
const paths = JSON.parse(process.argv[2]);
console.log(JSON.stringify(paths.map(p => ctx.fetchCommand("gpu~0123456789ab/r35", p))));
'''
    paths = ["model/best.pt", "fold's weights.bin", "--records", "a file $HOME [1]", "~/model.bin"]
    result = subprocess.run([node, "-e", script, str(page), json.dumps(paths)], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    parser = build_parser()
    for path, cmd in zip(paths, json.loads(result.stdout), strict=True):
        assert cmd == "kx fetch -- gpu~0123456789ab/r35 " + shlex.quote(path)
        args = parser.parse_args(shlex.split(cmd)[1:])
        assert args.run == "gpu~0123456789ab/r35" and args.paths == [path] and not args.records


def test_training_links_keep_missing_runs_and_collapse_aliases():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    page = Path(__file__).parents[1] / "src/kx/views/dashboard.html"
    script = r'''
const fs = require("fs"), vm = require("vm"), assert = require("assert/strict");
const page = fs.readFileSync(process.argv[1], "utf8");
const run = {run:"r0003", permanent:"laptop~0123456789ab/r2"};
const other = {run:"r0002", permanent:"gpu~0123456789ab/r2"};
let fetched = false;
const ctx = vm.createContext({COMP:"demo", cmpRun: async ref => {
  if (ref === run.run || ref === run.permanent) return run;
  if (ref !== other.permanent) throw new Error("offline");
  if (fetched) return other;
  throw Object.assign(new Error("not here"), {status:400, fix:"kx pull"});
}});
vm.runInContext(page.slice(page.indexOf("function pageUrl("), page.indexOf("function dhead(")), ctx);
vm.runInContext(page.slice(page.indexOf("async function resolveSelection("), page.indexOf("async function renderTraining(")), ctx);
(async () => {
  const refs = [other.permanent, run.run, run.permanent];
  const before = await ctx.resolveSelection(refs);
  assert.equal(before.length, 2);
  assert.equal(before[0].fix, "kx pull");
  const link = "?comp=demo#training/compare=gpu~0123456789ab%2Fr2,laptop~0123456789ab%2Fr2";
  assert.equal(ctx.trainingUrl(before), link);
  fetched = true;
  const after = await ctx.resolveSelection(refs);
  assert.deepEqual([...after], [other, run]);
  assert.equal(ctx.trainingUrl(after), link);
  await assert.rejects(ctx.resolveSelection(["offline"]), /offline/);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    result = subprocess.run([node, "-e", script, str(page)], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


def test_an_idle_connection_does_not_hold_up_the_dashboard():
    """Browsers open connections ahead of time and send nothing on them; the server must answer the others meanwhile."""
    import socket
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from kx.views.dashboard import Handler

    Handler.comps, Handler.default = {}, ""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/api/comps", timeout=5) as r:
            assert r.status == 200
    finally:
        idle.close()
        httpd.shutdown()
        httpd.server_close()


def test_switching_tabs_while_one_loads_shows_the_new_tab():
    """A tab picked while another is still loading must load (it used to be dropped, leaving the old tab's content),
    and a tab seen before shows its last content at once while it refreshes."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    page = Path(__file__).parents[1] / "src/kx/views/dashboard.html"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const page = fs.readFileSync(process.argv[1], 'utf8');
const main = {children: [], classList: {add() {}, remove() {}, toggle() {}}, querySelectorAll: () => [], contains: () => false, replaceChildren(...c) { this.children = c; }};
const pending = {};
const render = tab => () => new Promise(resolve => (pending[tab] = resolve));
const context = vm.createContext({
  document: {getElementById: id => id === 'main' ? main : {textContent: ''}, querySelectorAll: () => [], activeElement: null},
  drawer: {classList: {contains: () => false}}, location: {hash: '', search: ''}, history: {replaceState() {}, pushState() {}},
  window: {scrollY: 0, scrollTo() {}}, COMP: 'c', TAB: 'status', Date, Promise, encodeURIComponent, setTimeout, clearTimeout,
  changes: 0, drawerState: null, setOffline() {}, pageUrl: (tab, deep) => `#${tab}${deep ? '/' + deep : ''}`,
  renderStatus: render('status'), renderRuns: render('runs'), renderTasks: render('tasks'), renderFindings: render('findings'),
  renderSubs: render('subs'), renderTraining: render('training'), errBox: e => e, dur: x => x, syncPicks() {}});
vm.runInContext(page.slice(page.indexOf('const RENDER ='), page.indexOf('const tabs =')), context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  context.setTab('status'); await flush();
  context.setTab('runs'); await flush();   // status still loading
  pending.status(['status page']); await flush();
  assert.deepEqual(main.children, []);     // the late status page is not drawn over the runs tab
  pending.runs(['runs page']); await flush();
  assert.deepEqual(main.children, ['runs page']);
  context.setTab('status'); await flush();
  pending.status(['status page 2']); await flush();
  context.setTab('runs');
  assert.deepEqual(main.children, ['runs page']);  // at once, before its fresh data
  pending.runs(['runs page 2']); await flush();
  assert.deepEqual(main.children, ['runs page 2']);
  console.log('tab switches passed');
})().catch(error => {console.error(error); process.exitCode=1;});
'''
    result = subprocess.run([node, "-e", script, str(page)], text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_sync_from_the_page_does_not_hold_up_the_page(monkeypatch, tmp_path):
    """kx sync takes minutes (rclone, games): the page goes on answering, and a second sync waits for the first."""
    import json
    import threading
    import time
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from kx.views import dashboard
    from kx.views.dashboard import Handler

    started, release = threading.Event(), threading.Event()

    def slow_sync(root):
        started.set()
        release.wait(10)
        return 200, {"ok": True}
    monkeypatch.setattr(dashboard, "sync", slow_sync)
    Handler.comps, Handler.default, Handler.token = {"demo": tmp_path}, "demo", "t0k"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://localhost:{httpd.server_address[1]}/api"

    def post():
        req = urllib.request.Request(f"{url}/sync?comp=demo", data=b"{}", method="POST", headers={"X-KX-Token": "t0k"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        first = []
        t = threading.Thread(target=lambda: first.append(post()))
        t.start()
        assert started.wait(5)
        t0 = time.monotonic()
        with urllib.request.urlopen(f"{url}/comps", timeout=5) as r:
            assert r.status == 200 and time.monotonic() - t0 < 2  # answered while the sync runs
        assert post()[0] == 409  # one sync at a time
        release.set()
        t.join(5)
        assert first == [(200, {"ok": True})]
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()


def test_chart_helpers_line_runs_up_pool_repeats_and_label_runs_once():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    page = Path(__file__).parents[1] / "src/kx/views/dashboard.html"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const page = fs.readFileSync(process.argv[1], 'utf8');
const body = page.split('<script>').pop().split('</script>')[0];
function source(name) {  // a top-level function of the page, by its braces
  const at = body.indexOf(`function ${name}(`); let i = body.indexOf('{', body.indexOf(')', at)), depth = 0;
  for (; i < body.length; i++) { if (body[i] === '{') depth++; if (body[i] === '}' && --depth === 0) break; }
  return body.slice(at, i + 1);
}
const context = vm.createContext({});
vm.runInContext(['lo', 'hi', 'ticksBetween', 'niceTicks', 'intTicks', 'interpAt', 'lineAt', 'meanBand', 'flatten', 'seedKey', 'fmt', 'compact', 'xAxis', 'dur'].map(source).join('\n'), context);
const c = context, eq = (x, y) => assert.equal(JSON.stringify(x), JSON.stringify(y));  // arrays of another context
eq(c.intTicks(74, 75, 5), [74, 75]);  // not r0074 r0074 r0074 r0075
const counter = [{step: 0, v: 0}, {step: 10, v: 1000}, {step: 20, v: 3000}];
assert.equal(c.interpAt(counter, 15), 2000);
assert.equal(c.interpAt(counter, 20), 3000);
assert.equal(c.interpAt(counter, 25), null);  // past what the counter logged
const ax = c.xAxis('m:samples', {samples: {counter: true, passes: [counter]}}, 0);
assert.equal(ax.f({step: 10}), 1000);
assert.equal(c.xAxis('m:samples', {}, 0).f({step: 10}), null);  // a run without it is left off
const {mean, band} = c.meanBand([[[0, 1], [10, 3]], [[0, 3], [5, 3]]], 10);
eq(mean[0], [0, 2]);
eq(band[0], [0, 1, 3]);
eq(mean.at(-1), [10, 3]);  // only the longer run reaches x=10
const a = {run: 'r1', kind: 'experiment', git_sha: 'abc', command: 'python train.py --seed 1', config: {lr: 0.1, seed: 1}};
const b = {...a, run: 'r2', command: 'python train.py --seed 2', config: {lr: 0.1, seed: 2}};
const d = {...a, run: 'r3', config: {lr: 0.2, seed: 1}};
assert.equal(c.seedKey(a), c.seedKey(b));
assert.notEqual(c.seedKey(a), c.seedKey(d));
const probe = {...a, kind: 'probe', git_dirty: true, patch: 'p1', command: ['python', 'train.py', '--seed', '1']};
const repeat = {...probe, run: 'r4', command: ['python', 'train.py', '--seed=2']};
assert.equal(c.seedKey(probe), c.seedKey(repeat));
assert.notEqual(c.seedKey(probe), c.seedKey({...repeat, patch: 'p2'}));
assert.notEqual(c.seedKey({...probe, repeat_key: 'input1'}), c.seedKey({...repeat, repeat_key: 'input2'}));
assert.notEqual(c.seedKey({...probe, patch: null}), c.seedKey({...repeat, patch: null}));
assert.notEqual(c.seedKey(probe), c.seedKey({...repeat, command: ['python train.py']}));
assert.notEqual(c.seedKey({...a, git_sha: null}), c.seedKey({...b, git_sha: null}));
assert.notEqual(c.compact(49000), c.compact(49500));
console.log('chart helpers passed');
'''
    result = subprocess.run([node, "-e", script, str(page)], text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
