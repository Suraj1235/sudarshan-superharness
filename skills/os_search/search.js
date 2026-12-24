#!/usr/bin/env node
/*
 * Sudarshan research search through a local SearXNG instance.
 *
 * Usage: node search.js [--workspace DIR --record-search] [--] QUERY...
 *
 * Environment:
 *   SEARXNG_URL                       SearXNG base URL (default http://127.0.0.1:8080).
 *                                     user:password@ in the URL is sent as HTTP Basic auth.
 *   SUDARSHAN_SEARCH_TIMEOUT_MS       per-request timeout (default 15000)
 *   SUDARSHAN_SEARCH_MIN_INTERVAL_MS  minimum gap between searches on this machine (default 2000)
 *   SUDARSHAN_SEARCH_RETRY_BASE_MS    first retry delay when there is no Retry-After (default 2000, doubles)
 *   SUDARSHAN_PYTHON                  interpreter for --record-search (default python3; python on Windows)
 *
 * Results are printed as JSON on stdout; errors as JSON on stderr.
 * Exit codes: 0 success; 1 error (usage, Node too old, SearXNG offline, timeout,
 * HTTP error, --record-search failure); 3 no results because the engines failed.
 *
 * Written in ES2017 syntax so that the Node.js version check runs on old releases.
 */
'use strict';

const childProcess = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const MIN_NODE_MAJOR = 18;
const MAX_ATTEMPTS = 3;
const RETRY_STATUSES = [429, 502, 503];
const MAX_RETRY_AFTER_MS = 60000;
const MAX_RESULTS = 10;
const DEFAULT_SEARXNG_URL = 'http://127.0.0.1:8080';
const USER_AGENT = 'SudarshanResearch/17 (search.js)';
const EXIT_ERROR = 1;
const EXIT_ENGINES_FAILED = 3;
const START_HINT = 'Start SearXNG: see infrastructure/searxng/README.md (native mode), or export SEARXNG_SECRET ' +
    'and run "docker compose up -d" in infrastructure/searxng. Set SEARXNG_URL if it runs elsewhere.';
const USAGE = 'Usage: node search.js [--workspace DIR --record-search] [--] "your search query"';

class SearchError extends Error {
    constructor(message, exitCode, details) {
        super(message);
        this.name = 'SearchError';
        this.exitCode = exitCode || EXIT_ERROR;
        this.details = details || {};
    }
}

function nodeVersionError(version) {
    const major = parseInt(String(version || '').replace(/^v/, '').split('.')[0], 10);
    if (major >= MIN_NODE_MAJOR) {
        return null;
    }
    return 'search.js requires Node.js ' + MIN_NODE_MAJOR + ' or newer (found ' + (version || 'unknown') +
        '); it uses the built-in fetch API.';
}

function parseArgs(argv) {
    const options = { workspace: null, recordSearch: false, help: false, query: '' };
    const words = [];
    for (let index = 0; index < argv.length; index += 1) {
        const arg = argv[index];
        if (arg === '--') {
            words.push.apply(words, argv.slice(index + 1));
            break;
        } else if (arg === '--record-search') {
            options.recordSearch = true;
        } else if (arg === '--workspace') {
            if (index + 1 >= argv.length) {
                throw new SearchError('--workspace requires a directory');
            }
            options.workspace = argv[index + 1];
            index += 1;
        } else if (arg.indexOf('--workspace=') === 0) {
            options.workspace = arg.slice('--workspace='.length);
        } else if (arg === '--help' || arg === '-h') {
            options.help = true;
        } else {
            words.push(arg);
        }
    }
    options.query = words.join(' ').trim();
    if (options.recordSearch && !options.workspace) {
        throw new SearchError('--record-search requires --workspace DIR');
    }
    return options;
}

function searxngTarget(rawUrl) {
    let url;
    try {
        url = new URL(rawUrl || DEFAULT_SEARXNG_URL);
    } catch (error) {
        throw new SearchError('SEARXNG_URL is not a valid URL');
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
        throw new SearchError('SEARXNG_URL must use http or https');
    }
    const headers = {};
    const secrets = [];
    if (url.username || url.password) {
        const user = decodeURIComponent(url.username);
        const password = decodeURIComponent(url.password);
        headers.Authorization = 'Basic ' + Buffer.from(user + ':' + password).toString('base64');
        secrets.push(password, url.password, headers.Authorization.slice(6));
        url.username = '';
        url.password = '';
    }
    url.search = '';
    url.hash = '';
    return { base: url.toString().replace(/\/+$/, ''), headers: headers, secrets: secrets.filter(Boolean) };
}

function parseRetryAfter(value, now) {
    if (value === null || value === undefined) {
        return null;
    }
    const text = String(value).trim();
    if (/^\d+(\.\d+)?$/.test(text)) {
        return Math.round(parseFloat(text) * 1000);
    }
    const when = Date.parse(text);
    if (!isNaN(when)) {
        return Math.max(0, when - (now === undefined ? Date.now() : now));
    }
    return null;
}

function normalizeUnresponsive(raw) {
    if (!Array.isArray(raw)) {
        return [];
    }
    return raw.map(function (item) {
        if (Array.isArray(item)) {
            return { engine: String(item[0] || 'unknown'), reason: String(item[1] || '') };
        }
        if (item && typeof item === 'object') {
            return { engine: String(item.engine || item.name || 'unknown'), reason: String(item.reason || item.error || '') };
        }
        return { engine: String(item), reason: '' };
    });
}

function redactSecrets(text, extra, env) {
    let result = String(text || '');
    const environment = env || process.env;
    const values = (extra || []).slice();
    Object.keys(environment).forEach(function (name) {
        if (/KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH/i.test(name)) {
            values.push(environment[name]);
        }
    });
    values
        .filter(function (value) { return value && String(value).length >= 8; })
        .sort(function (a, b) { return String(b).length - String(a).length; })
        .forEach(function (value) { result = result.split(String(value)).join('[REDACTED]'); });
    return result;
}

function intFromEnv(env, name, fallback) {
    const value = parseInt(env[name], 10);
    return isNaN(value) || value < 0 ? fallback : value;
}

function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
}

function request(url, headers, timeoutMs) {
    // Credentials must never follow a redirect, so authenticated requests refuse them.
    const redirect = headers && headers.Authorization ? 'error' : 'follow';
    return fetch(url, { headers: headers, redirect: redirect, signal: AbortSignal.timeout(timeoutMs) });
}

function isTimeout(error) {
    const code = error && error.cause && error.cause.code;
    return Boolean(error && (error.name === 'TimeoutError' || error.name === 'AbortError')) ||
        code === 'UND_ERR_CONNECT_TIMEOUT' || code === 'UND_ERR_HEADERS_TIMEOUT' || code === 'UND_ERR_BODY_TIMEOUT';
}

async function enforceMinInterval(minIntervalMs) {
    if (!(minIntervalMs > 0)) {
        return;
    }
    const stamp = path.join(os.tmpdir(), 'os_search_last_run.txt');
    try {
        const wait = parseInt(fs.readFileSync(stamp, 'utf8'), 10) + minIntervalMs - Date.now();
        if (wait > 0 && wait <= minIntervalMs) {
            await sleep(wait);
        }
    } catch (error) {
        // First search on this machine or an unreadable stamp: no wait.
    }
    try {
        fs.writeFileSync(stamp, String(Date.now()));
    } catch (error) {
        // A read-only temp directory only disables the throttle.
    }
}

async function healthCheck(target, timeoutMs) {
    const limitMs = Math.min(timeoutMs, 5000);
    try {
        const response = await request(target.base + '/healthz', target.headers, limitMs);
        await response.arrayBuffer();
        if (response.ok) {
            return;
        }
        throw new SearchError('[SYSTEM: SEARXNG_OFFLINE] SearXNG health check at ' + target.base + '/healthz returned HTTP ' +
            response.status + '. ' + START_HINT);
    } catch (error) {
        if (error instanceof SearchError) {
            throw error;
        }
        if (isTimeout(error)) {
            throw new SearchError('[SYSTEM: SEARXNG_TIMEOUT] SearXNG health check did not answer within ' + limitMs +
                'ms at ' + target.base + '. It may still be starting; retry in a few seconds.');
        }
        throw new SearchError('[SYSTEM: SEARXNG_OFFLINE] SearXNG is unreachable at ' + target.base + '. ' + START_HINT);
    }
}

async function searchWithRetry(target, query, settings, log) {
    const url = target.base + '/search?q=' + encodeURIComponent(query) + '&format=json';
    const headers = Object.assign({ 'User-Agent': USER_AGENT, Accept: 'application/json' }, target.headers);
    for (let attempt = 1; ; attempt += 1) {
        const response = await request(url, headers, settings.timeoutMs);
        if (response.ok) {
            try {
                return { data: await response.json(), attempts: attempt };
            } catch (error) {
                throw new SearchError('SearXNG returned invalid JSON; enable the json format in its settings.yml');
            }
        }
        try {
            await response.arrayBuffer();
        } catch (error) {
            // The body is irrelevant for a failed attempt.
        }
        const status = response.status;
        const retryable = RETRY_STATUSES.indexOf(status) !== -1;
        let hint = '';
        if (status === 429) {
            hint = ' SearXNG is rate limiting this client (see limiter.toml in infrastructure/searxng).';
        } else if (status === 403) {
            hint = ' Enable the json output format in the SearXNG settings.yml (search.formats).';
        }
        if (!retryable || attempt >= MAX_ATTEMPTS) {
            throw new SearchError('SearXNG returned HTTP ' + status + (retryable ? ' after ' + attempt + ' attempts.' : '.') + hint,
                EXIT_ERROR, { status: status, attempts: attempt });
        }
        const retryAfter = parseRetryAfter(response.headers.get('retry-after'));
        if (retryAfter !== null && retryAfter > MAX_RETRY_AFTER_MS) {
            throw new SearchError('SearXNG returned HTTP ' + status + ' with Retry-After ' + Math.ceil(retryAfter / 1000) +
                's; search.js waits at most ' + (MAX_RETRY_AFTER_MS / 1000) + 's.' + hint,
                EXIT_ERROR, { status: status, attempts: attempt, retry_after_seconds: Math.ceil(retryAfter / 1000) });
        }
        const delay = retryAfter !== null ? retryAfter : settings.retryBaseMs * Math.pow(2, attempt - 1);
        log('WARN: SearXNG returned HTTP ' + status + '; retrying in ' + (delay / 1000).toFixed(1) + 's (attempt ' +
            (attempt + 1) + '/' + MAX_ATTEMPTS + ')');
        await sleep(delay);
    }
}

function mapResults(data) {
    const raw = data && Array.isArray(data.results) ? data.results : [];
    return raw.slice(0, MAX_RESULTS).map(function (item) {
        const engines = Array.isArray(item.engines) ? item.engines : [];
        return {
            title: String(item.title || ''),
            url: String(item.url || ''),
            snippet: String(item.content || item.snippet || ''),
            engine: String(item.engine || engines[0] || ''),
        };
    });
}

function findTaskmanager() {
    // Source tree and overlay: <root>/skills/os_search/search.js -> <root>/taskmanager.py.
    // Wheel: site-packages/sudarshan_assets/skills/os_search/search.js -> site-packages/taskmanager.py.
    const candidates = [
        path.resolve(__dirname, '..', '..', 'taskmanager.py'),
        path.resolve(__dirname, '..', '..', '..', 'taskmanager.py'),
    ];
    for (let index = 0; index < candidates.length; index += 1) {
        if (fs.existsSync(candidates[index])) {
            return candidates[index];
        }
    }
    return null;
}

function recordSearch(workspace, env, secrets) {
    const script = findTaskmanager();
    if (!script) {
        return { error: 'taskmanager.py not found relative to search.js' };
    }
    const python = env.SUDARSHAN_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
    const result = childProcess.spawnSync(python, [script, '--workspace', path.resolve(workspace), '--record-search'], {
        encoding: 'utf8',
        timeout: 60000,
        windowsHide: true,
        env: Object.assign({}, env, { PYTHONIOENCODING: 'utf-8' }),
    });
    if (result.error) {
        return { error: 'could not run taskmanager.py --record-search: ' + (result.error.code || result.error.message) };
    }
    const stdout = result.stdout || '';
    const report = { exit_code: result.status };
    const count = /#\s*(\d+)\s*\/\s*(\d+)/.exec(stdout);
    if (count) {
        report.count = Number(count[1]);
        report.limit = Number(count[2]);
    }
    const signals = stdout.split(/\r?\n/).filter(function (line) { return line.indexOf('[SYSTEM: ') !== -1; })
        .map(function (line) { return line.trim(); });
    report.limit_hit = signals.some(function (line) { return line.indexOf('PHASE_0_SEARCH_LIMIT_HIT') !== -1; });
    if (signals.length) {
        report.signals = signals;
    }
    if (result.status !== 0 && !report.limit_hit) {
        const detail = redactSecrets(((result.stderr || '') + '\n' + stdout).trim(), secrets, env).slice(-500);
        report.error = 'taskmanager.py --record-search exited with ' + result.status + (detail ? ': ' + detail : '');
    }
    return report;
}

function classifyError(error, target, settings) {
    if (error instanceof SearchError) {
        return error;
    }
    const cause = error && error.cause;
    const code = cause && cause.code;
    const where = target ? target.base : DEFAULT_SEARXNG_URL;
    if (isTimeout(error)) {
        return new SearchError('[SYSTEM: SEARXNG_TIMEOUT] SearXNG did not answer within ' + settings.timeoutMs + 'ms at ' +
            where + '. It may still be starting; retry in a few seconds.');
    }
    if (code === 'ECONNREFUSED' || code === 'ECONNRESET' || code === 'ENOTFOUND' || code === 'EAI_AGAIN' ||
        code === 'EHOSTUNREACH' || code === 'ENETUNREACH') {
        return new SearchError('[SYSTEM: SEARXNG_OFFLINE] Connection to SearXNG at ' + where + ' failed (' + code + '). ' + START_HINT);
    }
    return new SearchError('SearXNG request failed: ' + ((error && error.message) || String(error)));
}

function emitError(error, secrets, env) {
    const payload = Object.assign({ error: redactSecrets(error.message, secrets, env) }, error.details || {});
    process.stderr.write(JSON.stringify(payload) + '\n');
    process.exitCode = error.exitCode || EXIT_ERROR;
}

async function main(argv, env) {
    const versionError = nodeVersionError(process.versions.node);
    if (versionError) {
        emitError(new SearchError(versionError));
        return;
    }
    let options;
    let target = null;
    const settings = {
        timeoutMs: intFromEnv(env, 'SUDARSHAN_SEARCH_TIMEOUT_MS', 15000),
        minIntervalMs: intFromEnv(env, 'SUDARSHAN_SEARCH_MIN_INTERVAL_MS', 2000),
        retryBaseMs: intFromEnv(env, 'SUDARSHAN_SEARCH_RETRY_BASE_MS', 2000),
    };
    try {
        options = parseArgs(argv);
        if (options.help) {
            process.stdout.write(USAGE + '\n');
            return;
        }
        if (!options.query) {
            throw new SearchError('No query provided. ' + USAGE);
        }
        target = searxngTarget(env.SEARXNG_URL);
        await enforceMinInterval(settings.minIntervalMs);
        await healthCheck(target, settings.timeoutMs);
        const outcome = await searchWithRetry(target, options.query, settings, function (line) {
            process.stderr.write(line + '\n');
        });
        const results = mapResults(outcome.data);
        const unresponsive = normalizeUnresponsive(outcome.data && outcome.data.unresponsive_engines);
        if (results.length === 0 && unresponsive.length > 0) {
            const names = unresponsive.map(function (item) {
                return item.reason ? item.engine + ' (' + item.reason + ')' : item.engine;
            });
            throw new SearchError('No results because these search engines failed: ' + names.join(', '),
                EXIT_ENGINES_FAILED, { query: options.query, unresponsive_engines: unresponsive });
        }
        const output = {
            query: options.query,
            engine: 'Sovereign-SearXNG',
            count: results.length,
            results: results,
            unresponsive_engines: unresponsive,
            attempts: outcome.attempts,
        };
        if (options.recordSearch) {
            output.record_search = recordSearch(options.workspace, env, target.secrets);
            (output.record_search.signals || []).forEach(function (line) { process.stderr.write(line + '\n'); });
        }
        process.stdout.write(JSON.stringify(output, null, 2) + '\n');
        if (output.record_search && output.record_search.error) {
            emitError(new SearchError(output.record_search.error), target.secrets, env);
        }
    } catch (error) {
        emitError(classifyError(error, target, settings), target ? target.secrets : [], env);
    }
}

module.exports = {
    MAX_ATTEMPTS: MAX_ATTEMPTS,
    nodeVersionError: nodeVersionError,
    normalizeUnresponsive: normalizeUnresponsive,
    parseArgs: parseArgs,
    parseRetryAfter: parseRetryAfter,
    redactSecrets: redactSecrets,
    searxngTarget: searxngTarget,
};

if (require.main === module) {
    process.on('unhandledRejection', function (error) {
        process.stderr.write(JSON.stringify({ error: (error && error.message) || 'Unknown async error in search.js' }) + '\n');
        process.exit(EXIT_ERROR);
    });
    main(process.argv.slice(2), process.env);
}
