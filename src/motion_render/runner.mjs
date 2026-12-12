#!/usr/bin/env node
/**
 * Doc2Lecture Native Remotion Motion Renderer (`src/motion_render/runner.mjs`).
 *
 * Replaces the 3,374-file vendored `workbuddy` wrapper with a lean, single-process
 * Remotion 4.x runner featuring:
 *  1. ~30ms esbuild TSX syntax pre-check (never leaves stale files or breaks repair loops)
 *  2. Shared persistent `_studio` workspace + Webpack 5 filesystem cache + direct local
 *     `services_data/fonts/` mounting (zero 43 MB per-scene font copies, zero 55 MB bundle bloat)
 *  3. Explicit multi-weight font loading (`Noto Sans SC` 400/700, `Inter` 400/600/700, `JetBrains Mono` 400/600)
 *  4. Pre-render DOM 6-item anti-collision, overflow, contrast, `y>=930` subtitle safe-zone,
 *     opening-frame non-blank, and motion-progression audit inside Remotion's Chrome instance
 *  5. Fast visually-lossless intermediate encode (`h264`, `crf=16`, `fast`, `bt709`, `muted=true`, adaptive concurrency)
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync, copyFileSync, statSync, rmSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import os from 'node:os';
import { createRequire } from 'node:module';
import { D2L_REMOTION_AUDIT_SOURCE } from './layout_audit.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(HERE, '..', '..');
const KIT_SRC_DIR = join(REPO_ROOT, 'src', 'doc2lecture', 'compilers', 'remotion_kit');
const localRequire = createRequire(import.meta.url);

const REQUIRED_PACKAGES = [
  'remotion',
  '@remotion/bundler',
  '@remotion/renderer',
  '@remotion/paths',
  '@remotion/layout-utils',
  'react',
  'react-dom',
  'esbuild',
];

const MANAGED_FONT_FILES = [
  { file: 'NotoSansSC-VF.ttf', family: 'Noto Sans SC', weight: '100 900', style: 'normal' },
  { file: 'Google-Inter-opsz-wght-.ttf', family: 'Inter', weight: '100 900', style: 'normal' },
  { file: 'Google-Inter-Italic-opsz-wght-.ttf', family: 'Inter', weight: '100 900', style: 'italic' },
  { file: 'Google-JetBrainsMono-wght-.ttf', family: 'JetBrains Mono', weight: '100 800', style: 'normal' },
  { file: 'Google-JetBrainsMono-Italic-wght-.ttf', family: 'JetBrains Mono', weight: '100 800', style: 'italic' },
];

function parseArgs(argv) {
  const flags = {};
  const positional = [];
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith('--')) {
      const key = arg.slice(2);
      const next = argv[i + 1];
      if (!next || next.startsWith('--')) {
        flags[key] = true;
      } else {
        flags[key] = next;
        i += 1;
      }
    } else {
      positional.push(arg);
    }
  }
  return { command: positional[0] || 'doctor', flags };
}

function emitJson(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
}

function checkInstalledPackages() {
  const missing = [];
  for (const pkg of REQUIRED_PACKAGES) {
    try {
      localRequire.resolve(pkg + '/package.json');
    } catch {
      missing.push(pkg);
    }
  }
  return missing;
}

function syncFileIfChanged(src, dst) {
  if (!existsSync(src)) return false;
  mkdirSync(dirname(dst), { recursive: true });
  if (existsSync(dst)) {
    const sStat = statSync(src);
    const dStat = statSync(dst);
    if (sStat.size === dStat.size && Math.abs(sStat.mtimeMs - dStat.mtimeMs) < 10) {
      return false;
    }
  }
  copyFileSync(src, dst);
  return true;
}

function writeTextIfChanged(dst, content) {
  mkdirSync(dirname(dst), { recursive: true });
  if (existsSync(dst)) {
    try {
      if (readFileSync(dst, 'utf8') === content) return false;
    } catch {
      // fall through
    }
  }
  writeFileSync(dst, content, 'utf8');
  return true;
}

function syncD2LKit(studioSrcDir) {
  const kitDst = join(studioSrcDir, 'd2l-kit');
  mkdirSync(kitDst, { recursive: true });
  for (const name of ['core.tsx', 'cards.tsx', 'interactive_cards.tsx', 'index.ts']) {
    const src = join(KIT_SRC_DIR, name);
    if (existsSync(src)) {
      syncFileIfChanged(src, join(kitDst, name));
    }
  }
}

function syncLocalFonts(fontsDir, publicFontsDir) {
  mkdirSync(publicFontsDir, { recursive: true });
  const available = [];
  if (!fontsDir || !existsSync(fontsDir)) return available;
  for (const spec of MANAGED_FONT_FILES) {
    const src = join(fontsDir, spec.file);
    if (existsSync(src)) {
      syncFileIfChanged(src, join(publicFontsDir, spec.file));
      available.push(spec);
    }
  }
  return available;
}

function buildEntrySource() {
  return `import React from 'react';
import {
  AbsoluteFill,
  Composition,
  continueRender,
  delayRender,
  registerRoot,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import Scene from './scene';
import { runD2LLayoutAudit } from './audit';

interface FontFaceSpec {
  file: string;
  family: string;
  weight: string;
  style: string;
}

interface D2LRootProps {
  width: number;
  height: number;
  fps: number;
  durationInFrames: number;
  fontFaces: FontFaceSpec[];
  auditMode?: boolean;
  auditFrameTag?: string;
}

const DEFAULT_PROPS: D2LRootProps = {
  width: 1920,
  height: 1080,
  fps: 30,
  durationInFrames: 150,
  fontFaces: [],
  auditMode: false,
  auditFrameTag: '',
};

const D2LHost: React.FC<D2LRootProps> = ({ fontFaces, auditMode, auditFrameTag }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const [fontsReady, setFontsReady] = React.useState(false);
  const [fontHandle] = React.useState(() => delayRender('d2l-load-fonts'));
  const [auditHandle] = React.useState(() => (auditMode ? delayRender('d2l-layout-audit') : null));

  React.useEffect(() => {
    const loaders: Array<Promise<unknown>> = [
      document.fonts.load('400 24px "Noto Sans SC"'),
      document.fonts.load('700 48px "Noto Sans SC"'),
      document.fonts.load('400 22px "Inter"'),
      document.fonts.load('700 28px "Inter"'),
      document.fonts.load('400 18px "JetBrains Mono"'),
      document.fonts.load('600 18px "JetBrains Mono"'),
    ];
    Promise.allSettled(loaders)
      .then(() => document.fonts.ready)
      .finally(() => {
        setFontsReady(true);
        continueRender(fontHandle);
      });
  }, [fontHandle]);

  React.useEffect(() => {
    if (!auditMode || !auditHandle || !fontsReady) return;
    let cancelled = false;
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        if (cancelled) return;
        try {
          const result = runD2LLayoutAudit(width, height);
          console.warn('__D2L_AUDIT__:' + JSON.stringify({ tag: auditFrameTag || String(frame), frame, ...result }));
        } catch (err) {
          console.warn(
            '__D2L_AUDIT__:' +
              JSON.stringify({
                tag: auditFrameTag || String(frame),
                frame,
                error: 'Audit script exception: ' + String(err),
                visibleContentCount: 0,
                signature: '',
              })
          );
        } finally {
          continueRender(auditHandle);
        }
      });
    });
    return () => {
      cancelled = true;
    };
  }, [auditMode, auditHandle, fontsReady, width, height, frame, auditFrameTag]);

  const fontCss = React.useMemo(
    () =>
      (fontFaces || [])
        .map(
          (f) =>
            \`@font-face{font-family:\${JSON.stringify(f.family)};src:url(\${JSON.stringify(
              staticFile('fonts/' + f.file)
            )}) format("truetype");font-weight:\${f.weight};font-style:\${f.style};font-display:block;}\`
        )
        .join('\\n'),
    [fontFaces]
  );

  return (
    <AbsoluteFill id="d2l-audit-root" style={{ backgroundColor: '#FAF8F5' }}>
      {fontCss ? <style>{fontCss}</style> : null}
      <Scene />
    </AbsoluteFill>
  );
};

const Root: React.FC = () => (
  <Composition
    id="D2LScene"
    component={D2LHost}
    width={1920}
    height={1080}
    fps={30}
    durationInFrames={150}
    defaultProps={DEFAULT_PROPS}
    calculateMetadata={({ props }) => ({
      width: props.width || 1920,
      height: props.height || 1080,
      fps: props.fps || 30,
      durationInFrames: Math.max(1, props.durationInFrames || 150),
    })}
  />
);

registerRoot(Root);
`;
}

async function runDoctor() {
  const missing = checkInstalledPackages();
  emitJson({
    ok: missing.length === 0,
    node: process.version,
    platform: `${process.platform}-${process.arch}`,
    runnerDir: HERE,
    missingPackages: missing,
    requiredPackages: REQUIRED_PACKAGES,
  });
  process.exitCode = missing.length === 0 ? 0 : 1;
}

async function runRender(flags) {
  const startedAt = Date.now();
  const missing = checkInstalledPackages();
  if (missing.length > 0) {
    emitJson({
      ok: false,
      envError: true,
      phase: 'preflight',
      error: `Missing native Remotion Node packages (${missing.join(', ')}). Run npm install in ${HERE}.`,
      missingPackages: missing,
    });
    process.exitCode = 2;
    return;
  }

  const tsxPath = resolve(String(flags.tsx || ''));
  const outPath = resolve(String(flags.out || ''));
  const workDir = resolve(String(flags['work-dir'] || join(REPO_ROOT, 'services_data', 'motion-render')));
  const fontsDir = flags['fonts-dir']
    ? resolve(String(flags['fonts-dir']))
    : join(REPO_ROOT, 'services_data', 'fonts');
  const probeDir = flags['probe-dir'] ? resolve(String(flags['probe-dir'])) : null;
  const width = Math.max(256, Math.round(Number(flags.width) || 1920));
  const height = Math.max(256, Math.round(Number(flags.height) || 1080));
  const fps = Math.max(12, Math.min(60, Math.round(Number(flags.fps) || 30)));
  const durationSeconds = Math.max(1.0, Math.min(60.0, Number(flags.duration) || 10.0));
  const durationInFrames = Math.max(2, Math.round(durationSeconds * fps));
  const skipAudit = flags['skip-audit'] === true || flags['skip-audit'] === 'true';

  if (!existsSync(tsxPath)) {
    emitJson({ ok: false, phase: 'input', error: `TSX source file not found: ${tsxPath}` });
    process.exitCode = 1;
    return;
  }
  const tsxSource = readFileSync(tsxPath, 'utf8');

  // 1. Fast ~30ms esbuild syntax & TSX validation BEFORE touching webpack or Chrome
  const esbuild = localRequire('esbuild');
  try {
    await esbuild.transform(tsxSource, {
      loader: 'tsx',
      jsx: 'automatic',
      target: 'es2022',
      sourcefile: 'scene.tsx',
    });
  } catch (err) {
    emitJson({
      ok: false,
      phase: 'syntax',
      error: `TSX syntax/compile error: ${err?.message || String(err)}`,
    });
    process.exitCode = 1;
    return;
  }

  // 2. Prepare shared persistent studio workspace (zero per-scene font/bundle duplication!)
  const studioDir = join(workDir, '_studio');
  const srcDir = join(studioDir, 'src');
  const publicDir = join(studioDir, 'public');
  const publicFontsDir = join(publicDir, 'fonts');
  const bundleDir = join(studioDir, 'bundle');
  const webpackCacheDir = join(studioDir, '.webpack-cache');
  mkdirSync(srcDir, { recursive: true });
  mkdirSync(publicFontsDir, { recursive: true });

  syncD2LKit(srcDir);
  const fontFaces = syncLocalFonts(fontsDir, publicFontsDir);
  writeTextIfChanged(join(srcDir, 'audit.ts'), D2L_REMOTION_AUDIT_SOURCE);
  writeTextIfChanged(join(srcDir, 'index.tsx'), buildEntrySource());
  // Always cleanly overwrite scene.tsx — eliminates stale-file deadlock permanently
  writeFileSync(join(srcDir, 'scene.tsx'), tsxSource, 'utf8');

  const { bundle } = localRequire('@remotion/bundler');
  const { openBrowser, selectComposition, renderMedia, renderStill } = localRequire('@remotion/renderer');

  // 3. Bundle with Webpack 5 persistent filesystem cache (chdir into studioDir so Remotion keeps .cache under services_data/)
  const prevCwd = process.cwd();
  let serveUrl;
  try {
    process.chdir(studioDir);
    serveUrl = await bundle({
      entryPoint: join(srcDir, 'index.tsx'),
      outDir: bundleDir,
      publicDir,
      ignoreRegisterRootWarning: true,
      webpackOverride: (config) => ({
        ...config,
        cache: {
          type: 'filesystem',
          cacheDirectory: webpackCacheDir,
        },
        resolve: {
          ...config.resolve,
          modules: [join(HERE, 'node_modules'), ...(config.resolve?.modules || ['node_modules'])],
        },
      }),
    });
  } catch (err) {
    emitJson({
      ok: false,
      phase: 'bundle',
      error: `Remotion webpack bundle failed: ${err?.message || String(err)}`,
    });
    process.exitCode = 1;
    return;
  } finally {
    try {
      process.chdir(prevCwd);
    } catch {
      // ignore
    }
  }

  // Inject strict offline CSP so TSX can never issue external network requests
  const indexHtml = join(bundleDir, 'index.html');
  if (existsSync(indexHtml)) {
    const rawHtml = readFileSync(indexHtml, 'utf8');
    if (!rawHtml.includes('Content-Security-Policy')) {
      const csp =
        '<meta http-equiv="Content-Security-Policy" content="default-src \'self\' blob: data:; script-src \'self\' \'unsafe-inline\' \'unsafe-eval\'; style-src \'self\' \'unsafe-inline\'; connect-src \'self\'; img-src \'self\' blob: data:; media-src \'self\' blob:; font-src \'self\' data:; frame-src \'none\'; object-src \'none\'">';
      writeFileSync(indexHtml, rawHtml.replace('<head>', '<head>' + csp), 'utf8');
    }
  }

  // 4. Open Chrome ONCE for both DOM audit probes and full MP4 render
  const chromeCandidates = [
    flags.chrome ? String(flags.chrome) : '',
    process.env.CHROME_PATH || '',
    process.env.PLAYWRIGHT_CHROME_PATH || '',
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  ];
  const browserExecutable = chromeCandidates.find((p) => p && existsSync(p)) || undefined;

  let browser;
  const tmpProbeDir = probeDir || join(studioDir, '.tmp_probes');
  const probeImages = [];
  try {
    browser = await openBrowser('chrome', {
      browserExecutable,
      logLevel: 'error',
    });

    const baseProps = {
      width,
      height,
      fps,
      durationInFrames,
      fontFaces,
      auditMode: false,
    };

    const composition = await selectComposition({
      serveUrl,
      id: 'D2LScene',
      inputProps: baseProps,
      browserInstance: browser,
      browserExecutable,
      logLevel: 'error',
    });

    // 5. Pre-render DOM 6-item anti-collision, safe-zone, opening-frame & progression audit
    if (!skipAudit) {
      mkdirSync(tmpProbeDir, { recursive: true });
      const earlySec = Math.min(0.45, Math.max(0.05, durationSeconds * 0.12));
      const earlyFrame = Math.min(durationInFrames - 1, Math.max(0, Math.round(earlySec * fps)));
      const probeSpecs = [
        { tag: 'early', frac: 0.0, frame: earlyFrame, save: false },
        { tag: 'p15', frac: 0.15, frame: Math.min(durationInFrames - 1, Math.floor(durationInFrames * 0.15)), save: true },
        { tag: 'p55', frac: 0.55, frame: Math.min(durationInFrames - 1, Math.floor(durationInFrames * 0.55)), save: true },
        { tag: 'p92', frac: 0.92, frame: Math.min(durationInFrames - 1, Math.floor(durationInFrames * 0.92)), save: true },
      ];

      const signatures = {};
      for (const pSpec of probeSpecs) {
        let auditResult = null;
        const pageErrors = [];
        const stillOut = join(tmpProbeDir, `probe_${pSpec.tag}.png`);
        const auditProps = { ...baseProps, auditMode: true, auditFrameTag: pSpec.tag };
        await renderStill({
          serveUrl,
          composition: { ...composition, props: { ...(composition.props || {}), ...auditProps } },
          frame: pSpec.frame,
          output: stillOut,
          inputProps: auditProps,
          browserInstance: browser,
          browserExecutable,
          logLevel: 'warn',
          timeoutInMilliseconds: 30000,
          onBrowserLog: (log) => {
            const text = String(log.text || '');
            if (text.startsWith('__D2L_AUDIT__:')) {
              try {
                auditResult = JSON.parse(text.slice('__D2L_AUDIT__:'.length));
              } catch {
                // ignore malformed
              }
            } else if (log.type === 'error') {
              pageErrors.push(text);
            }
          },
        });

        if (pSpec.save && probeDir && existsSync(stillOut)) {
          probeImages.push(stillOut);
        }

        const tSec = (pSpec.frame / fps).toFixed(2);
        if (auditResult) {
          if (auditResult.error) {
            emitJson({
              ok: false,
              phase: 'layout_audit',
              error: `Remotion DOM layout audit failed at t=${tSec}s: ${auditResult.error}`,
            });
            process.exitCode = 1;
            return;
          }
          if (pSpec.tag === 'early' && auditResult.visibleContentCount === 0) {
            emitJson({
              ok: false,
              phase: 'layout_audit',
              error: `Opening frame check failed at t=${tSec}s: main content area is completely blank/invisible. Reveal the primary framework immediately at t=0.0s (within <=0.35s).`,
            });
            process.exitCode = 1;
            return;
          }
          if (pSpec.tag !== 'early' && auditResult.signature) {
            signatures[pSpec.tag] = auditResult.signature;
          }
        } else if (pageErrors.length > 0) {
          emitJson({
            ok: false,
            phase: 'runtime',
            error: `Remotion scene runtime error at t=${tSec}s: ${pageErrors[0]}`,
          });
          process.exitCode = 1;
          return;
        }
      }

      if (
        durationSeconds >= 12.0 &&
        signatures.p15 &&
        signatures.p55 &&
        signatures.p92 &&
        signatures.p15 === signatures.p55 &&
        signatures.p55 === signatures.p92
      ) {
        emitJson({
          ok: false,
          phase: 'layout_audit',
          error: `Animation progression check failed: main content remained static from t=${(durationSeconds * 0.15).toFixed(1)}s to t=${(durationSeconds * 0.92).toFixed(1)}s in a ${durationSeconds.toFixed(1)}s scene. Synchronize reveals and highlights across speech timing cues.`,
        });
        process.exitCode = 1;
        return;
      }
    }

    // 6. Render MP4 directly to outPath (fast visually-lossless intermediate, muted, bt709)
    mkdirSync(dirname(outPath), { recursive: true });
    const envConc = Number(process.env.D2L_REMOTION_CONCURRENCY || 0);
    const defaultConc = Math.max(2, Math.min(6, Math.floor((os.cpus()?.length || 4) / 2)));
    const concurrency = Number.isFinite(envConc) && envConc >= 1 ? Math.min(12, Math.round(envConc)) : defaultConc;

    await renderMedia({
      serveUrl,
      composition,
      inputProps: baseProps,
      outputLocation: outPath,
      codec: 'h264',
      crf: 16,
      x264Preset: 'fast',
      pixelFormat: 'yuv420p',
      colorSpace: 'bt709',
      muted: true,
      concurrency,
      browserInstance: browser,
      browserExecutable,
      logLevel: 'error',
    });

    if (!existsSync(outPath) || statSync(outPath).size <= 0) {
      throw new Error(`Remotion renderMedia completed but output MP4 missing/empty at ${outPath}`);
    }

    const elapsedSec = Math.round((Date.now() - startedAt) / 100) / 10;
    emitJson({
      ok: true,
      output: outPath,
      bytes: statSync(outPath).size,
      width,
      height,
      fps,
      frames: durationInFrames,
      durationSeconds: Math.round((durationInFrames / fps) * 1000) / 1000,
      seconds: elapsedSec,
      concurrency,
      probeImages,
    });
  } catch (err) {
    emitJson({
      ok: false,
      phase: 'render',
      error: err?.message || String(err),
    });
    process.exitCode = 1;
  } finally {
    await browser?.close({ silent: true }).catch(() => {});
    if (!probeDir && existsSync(tmpProbeDir)) {
      rmSync(tmpProbeDir, { recursive: true, force: true });
    }
  }
}

const { command, flags } = parseArgs(process.argv.slice(2));
if (command === 'doctor') {
  runDoctor();
} else if (command === 'render') {
  runRender(flags);
} else {
  emitJson({ ok: false, error: `Unknown command '${command}'. Supported: doctor, render.` });
  process.exitCode = 1;
}
