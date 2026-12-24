// Behavior tests for skills/os_search/search.js against a local mock SearXNG.
// Run: node --test tests/node/search.test.mjs   (tests/test_search_js.py runs it from pytest)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { spawn, spawnSync } from 'node:child_process';
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..');
const SCRIPT = path.join(ROOT, 'skills', 'os_search', 'search.js');
const search = createRequire(import.meta.url)(SCRIPT);
const PYTHON = process.env.SUDARSHAN_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const HAVE_PYTHON = spawnSync(PYTHON, ['--version']).status === 0;

function startServer(handler) {
  const requests = [];
  const server = createServer((req, res) => {
    requests.push({ method: req.method, url: req.url, headers: req.headers });
    handler(req, res, requests);
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        url: `http://127.0.0.1:${port}`,
        requests,
        searches: () => requests.filter((item) => item.url.startsWith('/search')),
        close: () => new Promise((done) => { server.closeAllConnections?.(); server.close(done); }),
      });
    });
  });
}

function sendJson(res, status, body, headers = {}) {
  const text = JSON.stringify(body);
  res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(text), ...headers });
  res.end(text);
}

function searxng(searchResponder) {
  return (req, res, requests) => {
    if (req.url === '/healthz') {
      res.writeHead(200, { 'Content-Type': 'text/plain' });
      res.end('OK');
      return;
    }
    searchResponder(req, res, requests.filter((item) => item.url.startsWith('/search')).length);
  };
}

function runSearch(args, env = {}, script = SCRIPT) {
  const childEnv = { ...process.env };
  delete childEnv.SEARXNG_URL;
  Object.assign(childEnv, {
    SUDARSHAN_SEARCH_MIN_INTERVAL_MS: '0',
    SUDARSHAN_SEARCH_RETRY_BASE_MS: '10',
    SUDARSHAN_PYTHON: PYTHON,
    ...env,
  });
  return new Promise((resolve) => {
    const started = Date.now();
    const child = spawn(process.execPath, [script, ...args], { env: childEnv });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('close', (code) => resolve({ code, stdout, stderr, elapsed: Date.now() - started }));
  });
}

function lastJsonLine(text) {
  const lines = text.trim().split(/\r?\n/).filter((line) => line.trim().startsWith('{'));
  return JSON.parse(lines[lines.length - 1]);
}

const RESULTS = {
  results: [
    { title: 'Asyncio docs', url: 'https://docs.python.org/3/library/asyncio.html', content: 'Asynchronous I/O', engine: 'duckduckgo' },
    { title: 'Tutorial', url: 'https://example.org/t', snippet: 'A tutorial', engines: ['bing', 'google'] },
  ],
  unresponsive_engines: [['google', 'timeout']],
};

test('maps results, reports unresponsive engines, and honors SEARXNG_URL', async () => {
  const server = await startServer(searxng((req, res) => sendJson(res, 200, RESULTS)));
  try {
    const run = await runSearch(['python', 'asyncio'], { SEARXNG_URL: `${server.url}/` });
    assert.equal(run.code, 0, run.stderr);
    const output = JSON.parse(run.stdout);
    assert.equal(output.query, 'python asyncio');
    assert.equal(output.count, 2);
    assert.equal(output.attempts, 1);
    assert.deepEqual(output.results[0], {
      title: 'Asyncio docs', url: 'https://docs.python.org/3/library/asyncio.html', snippet: 'Asynchronous I/O', engine: 'duckduckgo',
    });
    assert.equal(output.results[1].engine, 'bing');
    assert.deepEqual(output.unresponsive_engines, [{ engine: 'google', reason: 'timeout' }]);
    const [request] = server.searches();
    assert.equal(request.url, '/search?q=python%20asyncio&format=json');
    assert.match(request.headers['user-agent'], /Sudarshan/);
  } finally {
    await server.close();
  }
});

test('retries HTTP 429 after the Retry-After delay', async () => {
  const server = await startServer(searxng((req, res, count) => {
    if (count === 1) {
      sendJson(res, 429, { error: 'slow down' }, { 'Retry-After': '1' });
    } else {
      sendJson(res, 200, RESULTS);
    }
  }));
  try {
    const run = await runSearch(['rate', 'limited'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(JSON.parse(run.stdout).attempts, 2);
    assert.equal(server.searches().length, 2);
    assert.ok(run.elapsed >= 900, `waited only ${run.elapsed}ms`);
    assert.match(run.stderr, /HTTP 429; retrying in 1\.0s \(attempt 2\/3\)/);
  } finally {
    await server.close();
  }
});

test('retries 502 and 503 and stops after three attempts', async () => {
  const server = await startServer(searxng((req, res, count) => sendJson(res, count === 1 ? 502 : 503, {})));
  try {
    const run = await runSearch(['always', 'down'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 1);
    assert.equal(server.searches().length, search.MAX_ATTEMPTS);
    const error = lastJsonLine(run.stderr);
    assert.match(error.error, /HTTP 503 after 3 attempts/);
    assert.equal(error.attempts, 3);
  } finally {
    await server.close();
  }
});

test('does not retry other HTTP errors', async () => {
  const server = await startServer(searxng((req, res) => sendJson(res, 500, {})));
  try {
    const run = await runSearch(['broken'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 1);
    assert.equal(server.searches().length, 1);
    assert.match(lastJsonLine(run.stderr).error, /HTTP 500\./);
  } finally {
    await server.close();
  }
});

test('gives up at once when Retry-After is longer than a minute', async () => {
  const server = await startServer(searxng((req, res) => sendJson(res, 429, {}, { 'Retry-After': '3600' })));
  try {
    const run = await runSearch(['too', 'long'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 1);
    assert.equal(server.searches().length, 1);
    const error = lastJsonLine(run.stderr);
    assert.match(error.error, /Retry-After 3600s/);
    assert.equal(error.retry_after_seconds, 3600);
  } finally {
    await server.close();
  }
});

test('exits 3 naming the engines when nothing came back because they failed', async () => {
  const body = { results: [], unresponsive_engines: [['duckduckgo', 'access denied'], ['google', 'CAPTCHA']] };
  const server = await startServer(searxng((req, res) => sendJson(res, 200, body)));
  try {
    const run = await runSearch(['dead', 'engines'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 3);
    assert.equal(run.stdout, '');
    const error = lastJsonLine(run.stderr);
    assert.match(error.error, /duckduckgo \(access denied\), google \(CAPTCHA\)/);
    assert.deepEqual(error.unresponsive_engines.map((item) => item.engine), ['duckduckgo', 'google']);
  } finally {
    await server.close();
  }
});

test('an empty result with healthy engines is not an error', async () => {
  const server = await startServer(searxng((req, res) => sendJson(res, 200, { results: [], unresponsive_engines: [] })));
  try {
    const run = await runSearch(['nothing'], { SEARXNG_URL: server.url });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(JSON.parse(run.stdout).count, 0);
  } finally {
    await server.close();
  }
});

test('reports SEARXNG_OFFLINE when nothing is listening', async () => {
  const server = await startServer(() => {});
  const { url } = server;
  await server.close();
  const run = await runSearch(['offline'], { SEARXNG_URL: url });
  assert.equal(run.code, 1);
  const error = lastJsonLine(run.stderr);
  assert.match(error.error, /^\[SYSTEM: SEARXNG_OFFLINE\]/);
  assert.match(error.error, /infrastructure\/searxng\/README\.md/);
});

test('reports SEARXNG_TIMEOUT when the search never answers', async () => {
  const server = await startServer(searxng(() => { /* never respond */ }));
  try {
    const run = await runSearch(['slow'], { SEARXNG_URL: server.url, SUDARSHAN_SEARCH_TIMEOUT_MS: '300' });
    assert.equal(run.code, 1);
    assert.match(lastJsonLine(run.stderr).error, /^\[SYSTEM: SEARXNG_TIMEOUT\]/);
  } finally {
    await server.close();
  }
});

test('sends credentials from SEARXNG_URL as Basic auth and never prints them', async () => {
  const secret = 'pa55word-not-for-output';
  let status = 200;
  const server = await startServer(searxng((req, res) => sendJson(res, status, RESULTS)));
  try {
    const url = `http://agent:${secret}@127.0.0.1:${server.port}`;
    const ok = await runSearch(['auth'], { SEARXNG_URL: url });
    assert.equal(ok.code, 0, ok.stderr);
    const expected = 'Basic ' + Buffer.from(`agent:${secret}`).toString('base64');
    for (const request of server.requests) {
      assert.equal(request.headers.authorization, expected);
    }
    status = 500;
    const failed = await runSearch(['auth'], { SEARXNG_URL: url });
    assert.equal(failed.code, 1);
    for (const text of [ok.stdout, ok.stderr, failed.stdout, failed.stderr]) {
      assert.ok(!text.includes(secret), 'secret leaked');
      assert.ok(!text.includes(Buffer.from(`agent:${secret}`).toString('base64')), 'encoded secret leaked');
    }
  } finally {
    await server.close();
  }
});

function fakeTree(taskmanagerSource) {
  const dir = mkdtempSync(path.join(tmpdir(), 'sudarshan-search-'));
  mkdirSync(path.join(dir, 'skills', 'os_search'), { recursive: true });
  copyFileSync(SCRIPT, path.join(dir, 'skills', 'os_search', 'search.js'));
  writeFileSync(path.join(dir, 'taskmanager.py'), taskmanagerSource);
  return { dir, script: path.join(dir, 'skills', 'os_search', 'search.js') };
}

const LOGGING_TASKMANAGER = (body) => [
  'import json, os, sys',
  'with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "argv.json"), "w") as handle:',
  '    json.dump(sys.argv[1:], handle)',
  body,
].join('\n') + '\n';

test('--record-search runs taskmanager.py next to the script and reports the count', { skip: !HAVE_PYTHON }, async () => {
  const tree = fakeTree(LOGGING_TASKMANAGER('print("SEARCH #7/40")'));
  const server = await startServer(searxng((req, res) => sendJson(res, 200, RESULTS)));
  try {
    const workspace = path.join(tree.dir, 'ws');
    const run = await runSearch(['--workspace', workspace, '--record-search', 'counted', 'query'], { SEARXNG_URL: server.url }, tree.script);
    assert.equal(run.code, 0, run.stderr);
    const output = JSON.parse(run.stdout);
    assert.equal(output.query, 'counted query');
    assert.deepEqual(output.record_search, { exit_code: 0, count: 7, limit: 40, limit_hit: false });
    assert.deepEqual(JSON.parse(readFileSync(path.join(tree.dir, 'argv.json'), 'utf8')), ['--workspace', path.resolve(workspace), '--record-search']);
  } finally {
    await server.close();
    rmSync(tree.dir, { recursive: true, force: true });
  }
});

test('--record-search relays PHASE_0_SEARCH_LIMIT_HIT', { skip: !HAVE_PYTHON }, async () => {
  const tree = fakeTree(LOGGING_TASKMANAGER([
    'print("SEARCH #40/40")',
    'print("[SYSTEM: PHASE_0_SEARCH_LIMIT_HIT] Run --check-gate 0 immediately.")',
    'sys.exit(1)',
  ].join('\n')));
  const server = await startServer(searxng((req, res) => sendJson(res, 200, RESULTS)));
  try {
    const run = await runSearch(['--workspace', tree.dir, '--record-search', 'last'], { SEARXNG_URL: server.url }, tree.script);
    assert.equal(run.code, 0, run.stderr);
    const output = JSON.parse(run.stdout);
    assert.equal(output.record_search.count, 40);
    assert.equal(output.record_search.limit_hit, true);
    assert.match(run.stderr, /\[SYSTEM: PHASE_0_SEARCH_LIMIT_HIT\] Run --check-gate 0 immediately\./);
  } finally {
    await server.close();
    rmSync(tree.dir, { recursive: true, force: true });
  }
});

test('a failing --record-search exits 1 but keeps the results', { skip: !HAVE_PYTHON }, async () => {
  const tree = fakeTree(LOGGING_TASKMANAGER('print("state file is corrupt", file=sys.stderr)\nsys.exit(2)'));
  const server = await startServer(searxng((req, res) => sendJson(res, 200, RESULTS)));
  try {
    const run = await runSearch(['--workspace', tree.dir, '--record-search', 'q'], { SEARXNG_URL: server.url }, tree.script);
    assert.equal(run.code, 1);
    assert.equal(JSON.parse(run.stdout).count, 2);
    assert.match(lastJsonLine(run.stderr).error, /exited with 2: state file is corrupt/);
  } finally {
    await server.close();
    rmSync(tree.dir, { recursive: true, force: true });
  }
});

test('usage errors exit 1 with JSON on stderr', async () => {
  for (const args of [[], ['--record-search', 'q'], ['--workspace']]) {
    const run = await runSearch(args, { SEARXNG_URL: 'http://127.0.0.1:9' });
    assert.equal(run.code, 1, `args ${JSON.stringify(args)}`);
    assert.ok(lastJsonLine(run.stderr).error);
  }
  const help = await runSearch(['--help']);
  assert.equal(help.code, 0);
  assert.match(help.stdout, /Usage: node search\.js/);
  const badUrl = await runSearch(['q'], { SEARXNG_URL: 'ftp://127.0.0.1' });
  assert.equal(badUrl.code, 1);
  assert.match(lastJsonLine(badUrl.stderr).error, /http or https/);
});

test('helpers: Node version check, Retry-After parsing, argument and URL parsing', () => {
  assert.match(search.nodeVersionError('16.20.2'), /requires Node\.js 18 or newer \(found 16\.20\.2\)/);
  assert.match(search.nodeVersionError('v14.0.0'), /Node\.js 18 or newer/);
  assert.equal(search.nodeVersionError('18.0.0'), null);
  assert.equal(search.nodeVersionError(process.versions.node), null);

  assert.equal(search.parseRetryAfter('2'), 2000);
  assert.equal(search.parseRetryAfter('0.5'), 500);
  assert.equal(search.parseRetryAfter(null), null);
  assert.equal(search.parseRetryAfter('soon'), null);
  const now = Date.parse('2026-12-24T10:00:00Z');
  assert.equal(search.parseRetryAfter('Thu, 24 Dec 2026 10:00:05 GMT', now), 5000);
  assert.equal(search.parseRetryAfter('Thu, 24 Dec 2026 09:00:00 GMT', now), 0);

  assert.deepEqual(search.parseArgs(['--workspace', 'w', '--record-search', 'a', 'b']), {
    workspace: 'w', recordSearch: true, help: false, query: 'a b',
  });
  assert.equal(search.parseArgs(['--', '--record-search', 'literally']).query, '--record-search literally');

  const target = search.searxngTarget('http://u:p%40ss@localhost:8080/searx/?x=1#y');
  assert.equal(target.base, 'http://localhost:8080/searx');
  assert.equal(target.headers.Authorization, 'Basic ' + Buffer.from('u:p@ss').toString('base64'));
  assert.equal(search.searxngTarget(undefined).base, 'http://127.0.0.1:8080');
  assert.deepEqual(search.normalizeUnresponsive([['a', 'b'], { engine: 'c', reason: 'd' }, 'e']), [
    { engine: 'a', reason: 'b' }, { engine: 'c', reason: 'd' }, { engine: 'e', reason: '' },
  ]);
  assert.equal(search.redactSecrets('token abcdefgh123', ['abcdefgh123'], {}), 'token [REDACTED]');
});
