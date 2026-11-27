/**
 * Doc2Lecture Motion Render HTTP Service (port 8024)
 * Wraps the vendored workbuddy (dsh-drawai Remotion) engine with a strict single-task queue.
 *
 * Endpoints:
 *   GET  /motion/health
 *   GET  /docs
 *   GET  /openapi.json
 *   GET  /motion/styles
 *   GET  /motion/cards
 *   GET  /motion/projects
 *   POST /motion/projects
 *   POST /motion/preview
 *   POST /motion/render
 *   POST /motion/qa
 *   GET  /motion/tasks/:id
 */

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { spawn, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const MOTION_ROOT = path.resolve(__dirname, '..');
const REPO_ROOT = path.resolve(MOTION_ROOT, '..', '..');
const WB_SCRIPT = path.join(MOTION_ROOT, 'workbuddy', 'scripts', 'wb.mjs');

const HOST = process.env.MOTION_HOST || '127.0.0.1';
const PORT = Number(process.env.MOTION_PORT || '8024');
const SERVICES_DATA_ROOT = process.env.D2L_SERVICES_DATA_ROOT
  ? path.resolve(process.env.D2L_SERVICES_DATA_ROOT)
  : path.join(REPO_ROOT, 'services_data');
const PROJECTS_ROOT = process.env.MOTION_PROJECTS_DIR
  ? path.resolve(process.env.MOTION_PROJECTS_DIR)
  : path.join(SERVICES_DATA_ROOT, 'motion-render', 'projects');

fs.mkdirSync(PROJECTS_ROOT, { recursive: true });

function findFirstExisting(paths) {
  for (const p of paths) {
    if (p && fs.existsSync(p)) return p;
  }
  return null;
}

function discoverChrome() {
  return findFirstExisting([
    process.env.WORKBUDDY_CHROME_PATH,
    process.env.CHROME_PATH,
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    path.join(os.homedir(), 'AppData', 'Local', 'Google', 'Chrome', 'Application', 'chrome.exe'),
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  ]);
}

function discoverFfmpeg() {
  if (process.env.WORKBUDDY_FFMPEG_PATH && fs.existsSync(process.env.WORKBUDDY_FFMPEG_PATH)) {
    return process.env.WORKBUDDY_FFMPEG_PATH;
  }
  if (process.env.FFMPEG_PATH && fs.existsSync(process.env.FFMPEG_PATH)) {
    return process.env.FFMPEG_PATH;
  }
  try {
    const out = execFileSync(process.platform === 'win32' ? 'where' : 'which', ['ffmpeg'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
    if (out) return out.split(/\r?\n/)[0].trim();
  } catch {
    // ignore
  }
  const wsDir = path.join(os.homedir(), 'Workspace');
  if (fs.existsSync(wsDir)) {
    for (const entry of fs.readdirSync(wsDir)) {
      if (entry.toLowerCase().startsWith('ffmpeg')) {
        const cand = path.join(wsDir, entry, 'bin', 'ffmpeg.exe');
        if (fs.existsSync(cand)) return cand;
      }
    }
  }
  return null;
}

function buildWbEnv() {
  const env = { ...process.env };
  const chrome = discoverChrome();
  const ffmpeg = discoverFfmpeg();
  if (chrome) {
    env.WORKBUDDY_CHROME_PATH = chrome;
    env.DRAWAI_CHROME_PATH = chrome;
  }
  if (ffmpeg) {
    env.WORKBUDDY_FFMPEG_PATH = ffmpeg;
    env.DRAWAI_FFMPEG_PATH = ffmpeg;
    const ffDir = path.dirname(ffmpeg);
    env.PATH = `${ffDir}${path.delimiter}${env.PATH || ''}`;
  }
  return env;
}

function runWb(args, timeoutMs = 600_000) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [WB_SCRIPT, ...args], {
      cwd: path.join(MOTION_ROOT, 'workbuddy'),
      env: buildWbEnv(),
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });
    let stdout = '';
    let stderr = '';
    let killed = false;

    const timer = setTimeout(() => {
      killed = true;
      child.kill('SIGTERM');
    }, timeoutMs);

    child.stdout.on('data', (chunk) => { stdout += chunk.toString('utf8'); });
    child.stderr.on('data', (chunk) => { stderr += chunk.toString('utf8'); });
    child.on('error', (err) => {
      clearTimeout(timer);
      resolve({ code: 1, stdout, stderr: `${stderr}\n${err.message}`.trim() });
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      resolve({ code: killed ? 124 : (code ?? 1), stdout, stderr });
    });
  });
}

function tryParseJson(text) {
  const trimmed = (text || '').trim();
  if (!trimmed) return null;
  try {
    return JSON.parse(trimmed);
  } catch {
    // Try last JSON object line/block
    const firstBrace = trimmed.indexOf('{');
    const lastBrace = trimmed.lastIndexOf('}');
    if (firstBrace >= 0 && lastBrace > firstBrace) {
      try {
        return JSON.parse(trimmed.slice(firstBrace, lastBrace + 1));
      } catch {
        return null;
      }
    }
    const firstBracket = trimmed.indexOf('[');
    const lastBracket = trimmed.lastIndexOf(']');
    if (firstBracket >= 0 && lastBracket > firstBracket) {
      try {
        return JSON.parse(trimmed.slice(firstBracket, lastBracket + 1));
      } catch {
        return null;
      }
    }
    return null;
  }
}

const PROJECT_NAME_RE = /^[A-Za-z0-9._-]+$/;
const SPEC_RE = /^(\d+)x(\d+)@(\d+)$/;

function resolveProjectDir(name) {
  if (!name || !PROJECT_NAME_RE.test(name)) {
    throw Object.assign(new Error('Invalid project name: only A-Z, a-z, 0-9, ., _, - allowed.'), { status: 400 });
  }
  const resolved = path.resolve(PROJECTS_ROOT, name);
  if (!resolved.startsWith(PROJECTS_ROOT)) {
    throw Object.assign(new Error('Project path escapes projects root.'), { status: 400 });
  }
  return resolved;
}

const tasks = new Map();
let activeTaskId = null;

function createSerialTask(kind, project, workerFn) {
  if (activeTaskId) {
    const cur = tasks.get(activeTaskId);
    if (cur && cur.status === 'RUNNING') {
      throw Object.assign(
        new Error(`Another motion task (${activeTaskId}, kind=${cur.kind}) is already running; tasks must run serially.`),
        { status: 400 }
      );
    }
  }
  const id = `MOTION-${crypto.randomBytes(4).toString('hex').toUpperCase()}`;
  const rec = {
    id,
    kind,
    project,
    status: 'RUNNING',
    result: null,
    error: null,
    started_at: new Date().toISOString(),
    finished_at: null,
  };
  tasks.set(id, rec);
  activeTaskId = id;

  Promise.resolve()
    .then(workerFn)
    .then((result) => {
      rec.status = 'SUCCESS';
      rec.result = result;
      rec.finished_at = new Date().toISOString();
      if (activeTaskId === id) activeTaskId = null;
    })
    .catch((err) => {
      rec.status = 'FAILED';
      rec.error = err?.message || String(err);
      rec.finished_at = new Date().toISOString();
      if (activeTaskId === id) activeTaskId = null;
    });

  return rec;
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload, null, 2);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
  });
  res.end(body);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk.toString('utf8');
      if (raw.length > 5 * 1024 * 1024) {
        reject(Object.assign(new Error('Request body too large'), { status: 413 }));
      }
    });
    req.on('end', () => {
      if (!raw.trim()) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(Object.assign(new Error('Malformed JSON body'), { status: 400 }));
      }
    });
    req.on('error', reject);
  });
}

const OPENAPI_SPEC = {
  openapi: '3.0.3',
  info: { title: 'Doc2Lecture Motion Render Service (8024)', version: '1.0.0' },
  paths: {
    '/motion/health': { get: { summary: 'Health & dependency checks' } },
    '/motion/styles': { get: { summary: 'List available workbuddy styles' } },
    '/motion/cards': { get: { summary: 'List available shotcraft cards' } },
    '/motion/projects': {
      get: { summary: 'List motion projects' },
      post: { summary: 'Create a motion project (2-60s, <=1920px, 12-30fps)' },
    },
    '/motion/preview': { post: { summary: 'Render preview contact sheet (serial task)' } },
    '/motion/render': { post: { summary: 'Render final .out/film.mp4 (serial task)' } },
    '/motion/qa': { post: { summary: 'Run frame-level QA checks on rendered video (serial task)' } },
    '/motion/tasks/{id}': { get: { summary: 'Poll async motion task status & result' } },
  },
};

const DOCS_HTML = `<!doctype html><html><head><meta charset="utf-8"><title>Motion Render API (8024)</title>
<style>body{font-family:system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 20px;background:#0f172a;color:#f8fafc}
code,pre{background:#1e293b;padding:2px 6px;border-radius:4px;color:#38bdf8}pre{padding:14px;overflow:auto}
h1{color:#38bdf8}a{color:#818cf8}</style></head><body>
<h1>Doc2Lecture Motion Render Service (8024)</h1>
<p>Powered by <code>workbuddy</code> (dsh-drawai Remotion engine). Projects root: <code>${PROJECTS_ROOT}</code></p>
<p>OpenAPI JSON: <a href="/openapi.json">/openapi.json</a> | Health: <a href="/motion/health">/motion/health</a></p>
<pre>${JSON.stringify(OPENAPI_SPEC.paths, null, 2)}</pre>
</body></html>`;

async function handleRequest(req, res) {
  const urlObj = new URL(req.url || '/', `http://${HOST}:${PORT}`);
  const pathname = urlObj.pathname.replace(/\/+$/, '') || '/';
  const method = (req.method || 'GET').toUpperCase();

  try {
    if (method === 'GET' && pathname === '/docs') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(DOCS_HTML);
    }

    if (method === 'GET' && pathname === '/openapi.json') {
      return sendJson(res, 200, OPENAPI_SPEC);
    }

    if (method === 'GET' && pathname === '/motion/health') {
      const chrome = discoverChrome();
      const ffmpeg = discoverFfmpeg();
      const wbExists = fs.existsSync(WB_SCRIPT);
      let doctor = null;
      if (wbExists) {
        const dr = await runWb(['doctor', '--json'], 20_000);
        doctor = tryParseJson(dr.stdout) || { exitCode: dr.code, stderr: dr.stderr.slice(0, 400) };
      }
      const checks = {
        node: process.version,
        workbuddy: wbExists,
        chrome: Boolean(chrome),
        chrome_path: chrome,
        ffmpeg: Boolean(ffmpeg),
        ffmpeg_path: ffmpeg,
        doctor,
      };
      const ready = wbExists && Boolean(chrome) && Boolean(ffmpeg);
      return sendJson(res, ready ? 200 : 503, {
        status: ready ? 'ok' : 'degraded',
        service: 'motion-render',
        projects_root: PROJECTS_ROOT,
        active_task_id: activeTaskId,
        checks,
      });
    }

    if (method === 'GET' && pathname === '/motion/styles') {
      const r = await runWb(['style', 'list', '--json'], 30_000);
      if (r.code !== 0) return sendJson(res, 500, { error: r.stderr || r.stdout });
      return sendJson(res, 200, tryParseJson(r.stdout) ?? { raw: r.stdout });
    }

    if (method === 'GET' && pathname === '/motion/cards') {
      const r = await runWb(['card', 'list', '--json'], 30_000);
      if (r.code !== 0) return sendJson(res, 500, { error: r.stderr || r.stdout });
      return sendJson(res, 200, tryParseJson(r.stdout) ?? { raw: r.stdout });
    }

    if (method === 'GET' && pathname === '/motion/projects') {
      const entries = fs.readdirSync(PROJECTS_ROOT, { withFileTypes: true })
        .filter((d) => d.isDirectory())
        .map((d) => ({
          name: d.name,
          dir: path.join(PROJECTS_ROOT, d.name),
          has_timeline: fs.existsSync(path.join(PROJECTS_ROOT, d.name, 'timeline.json')),
          has_video: fs.existsSync(path.join(PROJECTS_ROOT, d.name, '.out', 'film.mp4')),
        }));
      return sendJson(res, 200, { projects: entries });
    }

    if (method === 'POST' && pathname === '/motion/projects') {
      const body = await readJsonBody(req);
      const name = String(body.name || '').trim();
      const projDir = resolveProjectDir(name);
      const duration = Number(body.duration ?? 8);
      if (!Number.isFinite(duration) || duration < 2 || duration > 60) {
        return sendJson(res, 400, { error: `duration must be between 2 and 60 seconds (got ${body.duration}).` });
      }
      const spec = String(body.spec || '1920x1080@30').trim();
      const sm = SPEC_RE.exec(spec);
      if (!sm) {
        return sendJson(res, 400, { error: `spec must match WxH@FPS (e.g. 1920x1080@30), got '${spec}'.` });
      }
      const w = Number(sm[1]);
      const h = Number(sm[2]);
      const fps = Number(sm[3]);
      if (w > 1920 || h > 1920 || w < 128 || h < 128 || fps < 12 || fps > 30) {
        return sendJson(res, 400, { error: `spec out of limits (max 1920px side, 12-30fps): ${spec}` });
      }
      const force = Boolean(body.force);
      if (fs.existsSync(path.join(projDir, 'timeline.json')) && !force) {
        return sendJson(res, 400, { error: `Project '${name}' already exists; pass force:true to overwrite.` });
      }

      const args = ['create', '--dir', projDir, '--spec', spec, '--duration', String(duration), '--json'];
      if (body.style) args.push('--style', String(body.style));
      if (body.prompt) args.push('--prompt', String(body.prompt));
      if (body.segments) args.push('--segments', String(body.segments));
      if (force) args.push('--force');

      const r = await runWb(args, 120_000);
      if (r.code !== 0) {
        return sendJson(res, 500, { error: r.stderr || r.stdout || 'wb create failed' });
      }
      const tlPath = path.join(projDir, 'timeline.json');
      const timeline = fs.existsSync(tlPath) ? JSON.parse(fs.readFileSync(tlPath, 'utf8')) : null;
      return sendJson(res, 200, { project: name, dir: projDir, timeline });
    }

    if (method === 'POST' && pathname === '/motion/preview') {
      const body = await readJsonBody(req);
      const name = String(body.project || '').trim();
      const projDir = resolveProjectDir(name);
      if (!fs.existsSync(path.join(projDir, 'timeline.json'))) {
        return sendJson(res, 400, { error: `Project '${name}' not found.` });
      }
      const args = ['preview', '--dir', projDir, '--json'];
      if (body.at) args.push('--at', String(body.at));
      if (body.frames) args.push('--frames', String(body.frames));
      if (body.crop) args.push('--crop', String(body.crop));

      const task = createSerialTask('preview', name, async () => {
        const r = await runWb(args, 300_000);
        if (r.code !== 0) throw new Error(r.stderr || r.stdout || 'wb preview failed');
        const parsed = tryParseJson(r.stdout) || {};
        const sheet = parsed.sheet || parsed.contactSheet || parsed.output || path.join(projDir, '.out', 'preview.png');
        return { sheet, frames: parsed.frames || [], raw: parsed };
      });
      return sendJson(res, 200, { id: task.id, status: task.status });
    }

    if (method === 'POST' && pathname === '/motion/render') {
      const body = await readJsonBody(req);
      const name = String(body.project || '').trim();
      const projDir = resolveProjectDir(name);
      if (!fs.existsSync(path.join(projDir, 'timeline.json'))) {
        return sendJson(res, 400, { error: `Project '${name}' not found.` });
      }
      const args = ['render', '--dir', projDir, '--wait', '--json'];
      if (body.range) args.push('--range', String(body.range));
      if (body.frames) args.push('--frames', String(body.frames));

      const task = createSerialTask('render', name, async () => {
        const r = await runWb(args, 600_000);
        if (r.code !== 0) throw new Error(r.stderr || r.stdout || 'wb render failed');
        const parsed = tryParseJson(r.stdout) || {};
        const video = parsed.output || parsed.video || path.join(projDir, '.out', 'film.mp4');
        return { video, raw: parsed };
      });
      return sendJson(res, 200, { id: task.id, status: task.status });
    }

    if (method === 'POST' && pathname === '/motion/qa') {
      const body = await readJsonBody(req);
      const name = String(body.project || '').trim();
      const projDir = resolveProjectDir(name);
      if (!fs.existsSync(path.join(projDir, 'timeline.json'))) {
        return sendJson(res, 400, { error: `Project '${name}' not found.` });
      }
      const args = ['qa', '--dir', projDir, '--json'];
      if (body.file) args.push('--file', String(body.file));

      const task = createSerialTask('qa', name, async () => {
        const r = await runWb(args, 300_000);
        const parsed = tryParseJson(r.stdout);
        if (r.code !== 0 && !parsed) {
          throw new Error(r.stderr || r.stdout || 'wb qa failed');
        }
        const verdict = (parsed?.verdict || parsed?.status || (r.code === 0 ? 'pass' : 'fail')).toLowerCase();
        return { verdict, report: parsed || { raw: r.stdout, stderr: r.stderr } };
      });
      return sendJson(res, 200, { id: task.id, status: task.status });
    }

    if (method === 'GET' && pathname.startsWith('/motion/tasks/')) {
      const taskId = pathname.slice('/motion/tasks/'.length);
      const rec = tasks.get(taskId);
      if (!rec) return sendJson(res, 404, { error: `Unknown motion task: ${taskId}` });
      return sendJson(res, 200, rec);
    }

    return sendJson(res, 404, { error: `Not found: ${method} ${pathname}` });
  } catch (err) {
    const status = err?.status || 500;
    return sendJson(res, status, { error: err?.message || String(err) });
  }
}

const server = http.createServer(handleRequest);
server.listen(PORT, HOST, () => {
  console.log(`[motion-render] listening on http://${HOST}:${PORT} (projects: ${PROJECTS_ROOT})`);
});
