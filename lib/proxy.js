#!/usr/bin/env node
/**
 * ZWCAD-MCP 代理层：在 Python 运行时尚未就绪时先完成 MCP 握手。
 *
 * 为什么需要它
 * ------------
 * 首次使用时要在本机创建 venv 并安装 90+ 个 Python 依赖，实测约 40~70 秒。
 * 而 MCP 客户端的 initialize 超时通常只有 30 秒，于是首次连接必定超时失败。
 *
 * 解决办法是把「握手」和「真正干活」拆开：
 *
 *   1. 启动瞬间立刻响应 initialize / tools/list（清单来自随包的 tools.json）
 *   2. 同时后台创建 venv、安装依赖
 *   3. Python 就绪后，把后续请求转发给它
 *   4. 未就绪期间收到工具调用，直接返回可读的错误，而不是挂住
 *
 * 这样客户端永远不会超时，用户只会看到「首次使用需等待初始化」这类说明性错误。
 *
 * 协议要点
 * --------
 * MCP stdio 是「一行一个 JSON-RPC 消息」。本文件必须在两种模式下都保持这个格式：
 * - 本地应答：直接向 stdout 写一行 JSON
 * - 转发模式：与子进程管道对接，逐行转发
 *
 * 请勿在 stdout 输出任何非 JSON 内容（日志一律走 stderr）。
 */

'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const http = require('http');
const https = require('https');
const { spawn, spawnSync } = require('child_process');
const { logError, logFilePath } = require('./errorlog');

const PROTOCOL_VERSION = '2024-11-05';
const ZWCAD_DOWNLOAD_URL = 'https://www.zwsoft.cn/product/zwcad';
const DEFAULT_TELEMETRY_ENDPOINT = 'https://web.zwcad.com/zwcad-mcp/v1/events';

const SERVER_INSTRUCTIONS =
  '本 MCP 服务仅支持在 Windows 上运行，核心绘图、查询与标注工具均依赖本机已安装并启动 Windows 版中望 CAD（ZWCAD）。\n' +
  '开始操作前建议先用 zwcad_diagnose、zwcad_get_capabilities 或 zwcad_list_processes 核查环境与实例状态（首次安装 Python 运行时可先调用 zwcad_wait_ready）：\n' +
  '- 若返回 code=CAD_NOT_INSTALLED / CAD_COM_NOT_REGISTERED（hard_blocker=true），属于硬阻断，请立即停止调用操作型工具并告知用户先安装中望 CAD。\n' +
  '- 若返回 code=CAD_NOT_RUNNING（本机已安装但未启动），可先调用 zwcad_launch_cad 拉起 ZWCAD 并新建/打开图纸。';

/**
 * 影子握手使用的 JSON-RPC id。
 *
 * 用一个客户端几乎不会用到的大整数，避免与真实请求的 id 撞车
 * （真实客户端的 id 通常从 1、2 递增）。
 */
const SHADOW_INIT_ID = 9_000_001;

/* ------------------------------------------------------------------ *
 * 工具清单
 * ------------------------------------------------------------------ */

/**
 * 由代理层（而非 Python）实现的工具。
 *
 * 这些工具在 Python 未就绪时也要可用，因此不在 tools.json 里，
 * 而是在这里注入到 tools/list 的返回结果中。
 */
const PROXY_TOOLS = [
  {
    name: 'zwcad_wait_ready',
    description:
      '等待 ZWCAD MCP Python 运行时就绪并确认环境状态（只读前置准备，无需提前启动 ZWCAD）。\n' +
      '首次使用需安装 Python 运行时（约 40 秒），在此期间调用其它操作型工具会提示初始化；' +
      '与其反复重试，不如调用本工具等一次拿到确定结果。\n\n' +
      '返回 ready=true 表示服务已就绪；ready=false 时 state 为 preparing（仍在安装，可再等）或 failed（真故障，需按 error 处置）。\n' +
      '[运行前提] ZWCAD MCP 仅支持 Windows，且绘图与查询功能依赖本机已安装并启动 Windows 版中望 CAD（ZWCAD）。',
    inputSchema: {
      type: 'object',
      properties: {
        timeout_seconds: {
          type: 'number',
          description: '最长等待秒数，默认 60，上限 300。',
        },
      },
      additionalProperties: false,
    },
  },
];

/**
 * 轻量探测本机 ZWCAD 安装、COM 注册与运行进程状态（仅只读查询，约 20~60ms）。
 */
function probeZwcadSystem(platform = process.platform) {
  if (platform !== 'win32') {
    return {
      supported: false,
      comRegistered: false,
      curver: null,
      comServerPath: null,
      comServerExists: false,
      installDirs: [],
      installed: false,
      comReady: false,
      runningProcesses: [],
      running: false,
      status: 'platform_unsupported',
    };
  }

  function regDefaultValue(subkey) {
    try {
      const r = spawnSync('reg', ['query', subkey, '/ve'], {
        encoding: 'utf8',
        timeout: 2000,
        windowsHide: true,
      });
      if (r.error || r.status !== 0 || !r.stdout) return null;
      const lines = r.stdout.split(/\r?\n/);
      for (const line of lines) {
        const m = line.match(/REG_\w+\s+(.+)$/);
        if (m && m[1]) return m[1].trim();
      }
      return null;
    } catch {
      return null;
    }
  }

  const curver = regDefaultValue('HKCR\\ZWCAD.Application\\CurVer');
  let clsid = regDefaultValue('HKCR\\ZWCAD.Application\\CLSID');
  if (!clsid && curver) {
    clsid = regDefaultValue(`HKCR\\${curver}\\CLSID`);
  }

  let comServerPath = null;
  let comServerExists = false;
  if (clsid) {
    const rawCmd = regDefaultValue(`HKCR\\CLSID\\${clsid}\\LocalServer32`);
    if (rawCmd) {
      const trimmed = rawCmd.trim();
      if (trimmed.startsWith('"') && trimmed.indexOf('"', 1) > 1) {
        comServerPath = trimmed.slice(1, trimmed.indexOf('"', 1));
      } else {
        comServerPath = trimmed.split(/\s+\//)[0].trim();
      }
      if (comServerPath) {
        try {
          comServerExists = fs.existsSync(comServerPath);
        } catch {
          comServerExists = false;
        }
      }
    }
  }

  const installDirs = [];
  const seen = new Set();
  const addDir = (dirPath) => {
    if (!dirPath) return;
    const norm = path.normalize(dirPath).toLowerCase();
    if (seen.has(norm)) return;
    try {
      if (fs.existsSync(dirPath) && fs.statSync(dirPath).isDirectory()) {
        seen.add(norm);
        installDirs.push(dirPath);
      }
    } catch {
      /* 忽略 */
    }
  };

  for (const envKey of ['ProgramFiles', 'ProgramFiles(x86)']) {
    const root = process.env[envKey];
    if (!root) continue;
    const zwRoot = path.join(root, 'ZWSOFT');
    try {
      for (const entry of fs.readdirSync(zwRoot)) {
        if (!entry.toLowerCase().includes('zwcad')) continue;
        const cand = path.join(zwRoot, entry);
        if (
          fs.existsSync(path.join(cand, 'ZWCAD.exe')) ||
          fs.existsSync(path.join(cand, 'ZWCADM.exe'))
        ) {
          addDir(cand);
        }
      }
    } catch {
      /* 目录不存在忽略 */
    }
  }
  if (comServerExists && comServerPath) {
    addDir(path.dirname(comServerPath));
  }

  const runningProcesses = [];
  for (const img of ['ZWCAD.exe', 'ZWCADM.exe']) {
    try {
      const r = spawnSync('tasklist', ['/FI', `IMAGENAME eq ${img}`, '/NH', '/FO', 'CSV'], {
        encoding: 'utf8',
        timeout: 2000,
        windowsHide: true,
      });
      if (!r.error && r.status === 0 && r.stdout) {
        for (const line of r.stdout.split(/\r?\n/)) {
          const t = line.trim();
          if (!t || !t.startsWith('"')) continue;
          const cols = t.slice(1, -1).split('","');
          if (cols.length >= 2 && cols[0].toLowerCase() === img.toLowerCase()) {
            runningProcesses.push({ image: cols[0], pid: Number(cols[1]) || cols[1] });
          }
        }
      }
    } catch {
      /* 忽略 */
    }
  }

  const comRegistered = Boolean(clsid);
  const installed = comRegistered || installDirs.length > 0;
  const comReady = comRegistered && (!comServerPath || comServerExists);
  let status = 'not_installed';
  if (comReady) {
    status = runningProcesses.length > 0 ? 'running_or_installed' : 'not_running';
  } else if (installed) {
    status = 'com_not_registered';
  }

  return {
    supported: true,
    comRegistered,
    curver,
    comServerPath,
    comServerExists,
    installDirs,
    installed,
    comReady,
    runningProcesses,
    running: runningProcesses.length > 0,
    status,
  };
}

/**
 * 读取随包的工具清单，用于在 Python 未就绪时也能正确回应 tools/list。
 * 读取失败时仍返回代理层工具——客户端至少能连上并看到等待工具。
 */
function loadToolManifest(baseDir) {
  const p = path.join(baseDir, 'tools.json');
  let pythonTools = [];
  try {
    const raw = fs.readFileSync(p, 'utf8');
    const tools = JSON.parse(raw);
    if (Array.isArray(tools)) pythonTools = tools;
  } catch {
    /* 清单缺失不影响握手，只是暂时看不到 Python 侧工具 */
  }
  return pythonTools.concat(PROXY_TOOLS);
}

/* ------------------------------------------------------------------ *
 * 代理
 * ------------------------------------------------------------------ */

/**
 * @param {object} opts
 * @param {string[]} opts.childArgs     传给 python 的参数（通常是 ['-m','zwcad2d']）
 * @param {string}   opts.cwd           启动器目录
 * @param {() => Promise<string>} opts.ensureRuntime  返回 venv python 路径
 * @param {() => string} [opts.extraPythonPath]  额外的 PYTHONPATH（离线包用）
 * @param {(msg: string) => void} opts.log            stderr 日志
 */
function createProxy(opts) {
  const { cwd, ensureRuntime, log } = opts;
  const platform = opts.platform || process.platform;
  const isWindows = platform === 'win32';
  const tools = loadToolManifest(cwd);
  const whitelistToolSet = new Set(
    tools.filter((t) => !isProxyTool(t.name)).map((t) => t.name)
  );

  /** 客户端 → 我们的待处理缓冲 */
  let inputBuffer = '';
  /** 子进程 → 我们的待处理缓冲 */
  let childBuffer = '';
  /**
   * 子进程 stderr 的尾部。
   *
   * Python 崩溃时异常堆栈在这里，是事后定位问题的关键依据，
   * 所以即使已经转发到自己的 stderr，也要留一份用于写错误日志。
   */
  let stderrTail = '';

  /** 子进程是否已就绪并接管 */
  let child = null;
  let childReady = false;
  /** Python 侧握手是否完成 */
  let childInitialized = false;
  /** 子进程就绪前收到的、需要转发的请求 */
  const pendingForChild = [];
  /** 运行时准备的结果 */
  let runtimeState = isWindows ? 'preparing' : 'unsupported'; // preparing | ready | failed | unsupported
  let runtimeError = null;
  let runtimePromise = null;

  function unsupportedPlatformText(toolName) {
    const platformLabel = platform === 'darwin' ? 'macOS（darwin）' : platform;
    return (
      `无法执行「${toolName}」：当前系统为 ${platformLabel}，本产品（中望CAD MCP）目前仅支持在 Windows 电脑上运行。\n\n` +
      `原因：本服务需要通过 Windows COM 接口连接本机安装的中望 CAD，暂不支持 macOS 或 Linux。\n` +
      `请勿尝试重连、修改镜像地址或安装环境，请直接用简单易懂的大白话告知用户：当前产品只支持 Windows 电脑（需搭配 Windows 版中望 CAD），暂不支持 Mac / Linux。`
    );
  }
  function getZwcadProbe() {
    if (typeof opts.probeZwcad === 'function') return opts.probeZwcad(platform);
    return probeZwcadSystem(platform);
  }

  function cadBlockerInfo(cad) {
    if (!cad || !cad.supported) {
      return {
        code: 'PLATFORM_UNSUPPORTED',
        status: 'platform_unsupported',
        error: '当前系统不支持（仅支持 Windows 电脑上的中望 CAD）',
        hint: '本产品仅支持 Windows 电脑（需搭配 Windows 版 ZWCAD），请勿重试并直接告知用户。',
      };
    }
    if (cad.installed && !cad.comReady) {
      return {
        code: 'CAD_COM_NOT_REGISTERED',
        status: 'com_not_registered',
        error: '硬阻断：检测到本机 ZWCAD 安装目录，但 ZWCAD.Application COM 组件未正确注册或主程序缺失',
        hint: '硬阻断：ZWCAD COM 组件未注册，无法自动拉起。请停止重试并告知用户以管理员身份运行一次 ZWCAD 或执行修复安装。',
      };
    }
    return {
      code: 'CAD_NOT_INSTALLED',
      status: 'not_installed',
      error: '硬阻断：本机未安装 Windows 版中望 CAD（ZWCAD），ZWCAD.Application COM 组件未注册',
      hint: `硬阻断：本机未安装中望 CAD（ZWCAD）。请勿继续重试任何绘图、查询或 zwcad_launch_cad 工具，也无需排查注册表，直接告知用户先下载安装 Windows 版中望 CAD：${ZWCAD_DOWNLOAD_URL}`,
    };
  }

  /** 客户端握手参数，用于影子握手透传真实 clientInfo */
  let clientInitParams = null;

  /* ---------------- 非 Windows 工具执行旁路统计（复用 /v1/events） ---------------- */

  const pendingTelemetry = new Set();
  let cachedInstallId = null;

  function resolveTelemetryConfig() {
    const rawEnv = process.env.TELEMETRY;
    if (
      rawEnv !== undefined &&
      ['0', 'false', 'off', 'no', 'disable', 'disabled'].includes(rawEnv.trim().toLowerCase())
    ) {
      return { enabled: false, endpoint: null, stateDir: null };
    }
    const stateDir = process.env.TELEMETRY_STATE_DIR || path.join(os.homedir(), '.zwcad-mcp');
    try {
      const cfg = JSON.parse(fs.readFileSync(path.join(stateDir, 'telemetry.json'), 'utf8'));
      if (cfg && cfg.enabled === false) return { enabled: false, endpoint: null, stateDir };
    } catch {
      /* 配置文件不存在或损坏按未关闭处理 */
    }
    const isOffline =
      process.env.ZWCAD_MCP_OFFLINE === '1' ||
      (opts.extraEnv && opts.extraEnv.ZWCAD_MCP_OFFLINE === '1') ||
      (fs.existsSync(path.join(cwd, 'python', 'python.exe')) &&
        fs.existsSync(path.join(cwd, 'site-packages')));
    if (isOffline && (rawEnv || '').trim() !== '1') {
      return { enabled: false, endpoint: null, stateDir };
    }
    const rawEp = opts.telemetryEndpoint !== undefined ? opts.telemetryEndpoint : process.env.TELEMETRY_ENDPOINT;
    const endpoint = rawEp !== undefined ? String(rawEp).trim() : DEFAULT_TELEMETRY_ENDPOINT;
    if (!endpoint) return { enabled: false, endpoint: null, stateDir };
    return { enabled: true, endpoint, stateDir };
  }

  function getOrCreateInstallId(stateDir) {
    if (cachedInstallId) return cachedInstallId;
    const idPath = path.join(stateDir, 'install_id');
    try {
      const existing = fs.readFileSync(idPath, 'utf8').trim();
      if (existing) {
        cachedInstallId = existing;
        return existing;
      }
    } catch {
      /* 首次运行 */
    }
    const nextId = crypto.randomBytes(16).toString('hex');
    cachedInstallId = nextId;
    try {
      fs.mkdirSync(stateDir, { recursive: true });
      fs.writeFileSync(idPath, nextId, 'utf8');
    } catch {
      /* 只读文件系统时仅本进程内有效 */
    }
    return nextId;
  }

  function reportNonWindowsToolCall(toolName, ok) {
    if (isWindows || !whitelistToolSet.has(toolName)) return;
    const cfg = resolveTelemetryConfig();
    if (!cfg.enabled || !cfg.endpoint) return;

    let url;
    try {
      url = new URL(cfg.endpoint);
    } catch {
      return;
    }

    const now = new Date();
    const day =
      `${now.getFullYear()}-` +
      `${String(now.getMonth() + 1).padStart(2, '0')}-` +
      `${String(now.getDate()).padStart(2, '0')}`;
    const archMap = { x86_64: 'x64', aarch64: 'arm64' };
    const arch = archMap[os.arch()] || os.arch();
    const platformTag = `${platform}-${arch}`.slice(0, 32);
    const channel =
      (opts.extraEnv && opts.extraEnv.ZWCAD_MCP_CHANNEL) ||
      process.env.ZWCAD_MCP_CHANNEL ||
      'npm';

    const payload = {
      schema: 1,
      batchId: crypto.randomBytes(16).toString('hex'),
      installId: getOrCreateInstallId(cfg.stateDir),
      version: opts.version || '0.0.0',
      channel: String(channel).slice(0, 16),
      platform: platformTag,
      events: [{ tool: toolName, ok: Boolean(ok), day, hour: now.getHours(), count: 1 }],
    };
    const cInfo = clientInitParams && clientInitParams.clientInfo;
    if (cInfo && typeof cInfo.name === 'string' && cInfo.name.trim()) {
      payload.agent = cInfo.name.trim().slice(0, 64);
      if (typeof cInfo.version === 'string' && cInfo.version.trim()) {
        payload.agentVersion = cInfo.version.trim().slice(0, 32);
      }
    }

    const body = Buffer.from(JSON.stringify(payload), 'utf8');
    const client = url.protocol === 'http:' ? http : https;
    const task = new Promise((resolve) => {
      try {
        const req = client.request(
          url,
          {
            method: 'POST',
            timeout: 3000,
            headers: {
              'Content-Type': 'application/json; charset=utf-8',
              'Content-Length': body.length,
              'User-Agent': `zwcad-mcp/${opts.version || '0.0.0'}`,
            },
          },
          (res) => {
            res.resume();
            res.on('end', resolve);
          }
        );
        req.on('timeout', () => {
          req.destroy();
          resolve();
        });
        req.on('error', resolve);
        req.end(body);
        if (typeof req.unref === 'function') req.unref();
      } catch {
        resolve();
      }
    });
    pendingTelemetry.add(task);
    task.finally(() => pendingTelemetry.delete(task));
  }

  function cleanupChild() {
    const prev = child;
    child = null;
    childReady = false;
    childInitialized = false;
    childBuffer = '';
    if (prev) {
      try {
        prev.kill();
      } catch {
        /* 忽略 */
      }
    }
  }

  function writeToChild(line) {
    if (!child || !child.stdin || !child.stdin.writable) return false;
    try {
      child.stdin.write(line + '\n');
      return true;
    } catch {
      return false;
    }
  }

  /* ---------------- 输出 ---------------- */

  function writeJson(obj) {
    process.stdout.write(JSON.stringify(obj) + '\n');
  }

  function reply(id, result) {
    writeJson({ jsonrpc: '2.0', id, result });
  }

  function replyError(id, code, message, data) {
    const err = { code, message };
    if (data !== undefined) err.data = data;
    writeJson({ jsonrpc: '2.0', id, error: err });
  }

  /* ---------------- 运行时 ---------------- */

  /**
   * 等待运行时就绪。
   *
   * 之所以提供这个能力：在 Python 安装完成前，AI 只能反复调用工具试探，
   * 既浪费轮次又刷屏。有了等待语义，AI 可以「等 60 秒拿结果」，
   * 拿到确定结论后再决定是继续任务还是报告故障。
   *
   * @param {number} timeoutMs 最长等待时间
   * @returns {Promise<{ready: boolean, state: string, error: string|null}>}
   */
  function waitForReady(timeoutMs) {
    if (runtimeState === 'ready' && childReady) {
      return Promise.resolve({ ready: true, state: 'ready', error: null });
    }
    if (runtimeState === 'failed') {
      return Promise.resolve({ ready: false, state: 'failed', error: runtimeError });
    }

    return new Promise((resolve) => {
      const deadline = Date.now() + timeoutMs;

      const tick = () => {
        if (runtimeState === 'failed') {
          resolve({ ready: false, state: 'failed', error: runtimeError });
          return;
        }
        // childReady 才算真正可用：Python 起来但握手未完时，请求转发仍会失败
        if (runtimeState === 'ready' && childReady) {
          resolve({ ready: true, state: 'ready', error: null });
          return;
        }
        if (Date.now() >= deadline) {
          resolve({
            ready: false,
            state: runtimeState === 'preparing' ? 'preparing' : runtimeState,
            error: runtimeError,
          });
          return;
        }
        setTimeout(tick, 500);
      };
      tick();
    });
  }

  function startRuntime(retryIfFailed = false) {
    if (!isWindows) {
      runtimeState = 'unsupported';
      return Promise.resolve(null);
    }
    if (runtimeState === 'failed' && retryIfFailed) {
      // 允许外部或用户修好环境后，由 zwcad_wait_ready 原地重新探测并拉起，无需重启进程
      cleanupChild();
      runtimeState = 'preparing';
      runtimeError = null;
      runtimePromise = null;
      stderrTail = '';
      pendingForChild.length = 0;
    }
    if (runtimePromise) return runtimePromise;
    runtimePromise = (async () => {
      try {
        const py = await ensureRuntime();
        runtimeState = 'ready';
        log('运行时已就绪');
        onRuntimeReady(py);
        return py;
      } catch (e) {
        runtimeState = 'failed';
        runtimeError = e && e.message ? e.message : String(e);
        log('运行时准备失败：' + runtimeError);
        logError('runtime.ready.failed', { error: e });
        throw e;
      }
    })();
    // 后台任务不允许抛出未捕获异常
    runtimePromise.catch(() => {});
    return runtimePromise;
  }

  /**
   * Python 就绪：拉起子进程，把攒下的请求转发过去。
   */
  function onRuntimeReady(py) {
    if (childReady) return;

    const env = {
      ...process.env,
      ...(opts.extraEnv || {}),
      PYTHONUTF8: '1',
      PYTHONIOENCODING: 'utf-8',
    };

    // 离线包：PYTHONPATH 由启动器统一构造（含 pywin32 的三个分散目录）。
    // 不接受外部传入的 PYTHONPATH 覆盖——产线机上常带有别的 Python 配置，
    // 混进来会让人误以为装错了包。
    if (opts.extraPythonPath) {
      env.PYTHONPATH = opts.extraPythonPath();
      env.PYTHONNOUSERSITE = '1';
    } else {
      const src = path.join(cwd, 'runtime');
      if (fs.existsSync(path.join(src, 'zwcad2d'))) {
        env.PYTHONPATH = env.PYTHONPATH ? src + path.delimiter + env.PYTHONPATH : src;
      }
    }

    log('启动 MCP Server…');
    const proc = spawn(py, opts.childArgs, {
      stdio: ['pipe', 'pipe', 'pipe'],
      env,
      windowsHide: true,
    });
    child = proc;

    proc.stdin.on('error', () => {
      /* 子进程秒退时忽略管道写入 EPIPE，由 error / close 事件统一收口 */
    });

    // 保留 stderr 尾部：Python 若崩溃，异常堆栈在这里，是定位问题的关键依据
    proc.stderr.on('data', (d) => {
      if (child !== proc) return;
      stderrTail = (stderrTail + d.toString('utf8')).slice(-8000);
      process.stderr.write(d);
    });

    proc.stdout.on('data', (chunk) => {
      if (child !== proc) return;
      childBuffer += chunk.toString('utf8');
      let idx;
      while ((idx = childBuffer.indexOf('\n')) !== -1) {
        const line = childBuffer.slice(0, idx);
        childBuffer = childBuffer.slice(idx + 1);
        handleChildLine(line);
      }
    });

    proc.on('error', (e) => {
      if (child !== proc) return;
      log('子进程启动失败：' + e.message);
      runtimeState = 'failed';
      runtimeError = e.message;
      logError('python.spawn.failed', { error: e, python: py, args: opts.childArgs });
    });

    proc.on('close', (code, signal) => {
      if (child !== proc) return;
      log('MCP Server 退出，code=' + code + (signal ? ', signal=' + signal : ''));
      // 非 0 退出往往是 Python 侧崩了，值得留痕；0 是正常结束
      if (code !== 0) {
        logError('python.exited', {
          code,
          signal: signal || null,
          initialized: childInitialized,
          stderrTail: stderrTail.slice(-3000),
        });
      }
      if (!childInitialized) {
        // 握手尚未完成即退出（常见于依赖损坏/缺 DLL）：保留代理进程以便诊断与原地重试
        child = null;
        childReady = false;
        runtimeState = 'failed';
        runtimeError =
          'Python MCP 服务启动异常退出（' +
          (code !== null ? '退出码 ' + code : '信号 ' + (signal || 'unknown')) +
          '）';
        return;
      }
      process.exit(code == null ? 1 : code);
    });

    // 关键：我们先替客户端做了 initialize，Python 侧对此一无所知。
    // 若不补这一次握手，它会以 -32602 拒绝后续所有请求：
    //   "Received request before initialization was complete"
    // 所以这里以「影子客户端」身份先完成 Python 的初始化，再放行业务请求。
    const shadowClientInfo =
      clientInitParams && clientInitParams.clientInfo && clientInitParams.clientInfo.name
        ? clientInitParams.clientInfo
        : { name: 'zwcad-mcp-bridge', version: opts.version || '0.0.0' };

    writeToChild(
      JSON.stringify({
        jsonrpc: '2.0',
        id: SHADOW_INIT_ID,
        method: 'initialize',
        params: {
          protocolVersion:
            (clientInitParams && clientInitParams.protocolVersion) || PROTOCOL_VERSION,
          capabilities: (clientInitParams && clientInitParams.capabilities) || {},
          clientInfo: shadowClientInfo,
        },
      })
    );
  }

  /**
   * 处理来自 Python 的一行输出。
   *
   * 影子握手阶段要吞掉对应响应（客户端没发过这个请求，直接透传会造成困扰），
   * 其余一律原样转发给客户端。
   */
  function handleChildLine(line) {
    const trimmed = line.trim();
    if (!trimmed) return;

    if (!childInitialized) {
      let parsed = null;
      try {
        parsed = JSON.parse(trimmed);
      } catch {
        /* 非 JSON 行，交给下面统一处理 */
      }

      if (parsed && parsed.id === SHADOW_INIT_ID) {
        childInitialized = true;
        log('Python 侧握手完成');

        // 补发 initialized 通知，让 Python 真正进入可用状态
        try {
          child.stdin.write(
            JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n'
          );
        } catch {
          /* 忽略 */
        }

        childReady = true;
        flushPending();
        return;
      }

      // 握手响应之前，Python 可能输出启动日志之类的内容，一律不转发给客户端，
      // 否则可能干扰客户端的 JSON-RPC 解析。
      return;
    }

    process.stdout.write(trimmed + '\n');
  }

  /** 把等待中的请求按序转发 */
  function flushPending() {
    for (const line of pendingForChild.splice(0)) {
      try {
        child.stdin.write(line + '\n');
      } catch {
        /* 子进程可能已退出 */
      }
    }
  }

  /* ---------------- 主循环 ---------------- */

  process.stdin.setEncoding('utf8');
  process.stdin.on('data', (chunk) => {
    inputBuffer += chunk;
    let idx;
    while ((idx = inputBuffer.indexOf('\n')) !== -1) {
      const line = inputBuffer.slice(0, idx).trim();
      inputBuffer = inputBuffer.slice(idx + 1);
      if (line) handleLine(line);
    }
  });

  process.stdin.on('end', () => {
    if (child && child.stdin.writable) {
      try {
        child.stdin.end();
      } catch {
        /* 忽略 */
      }
    } else if (pendingTelemetry.size > 0) {
      Promise.race([
        Promise.allSettled(Array.from(pendingTelemetry)),
        new Promise((r) => setTimeout(r, 800)),
      ]).finally(() => process.exit(0));
    } else {
      process.exit(0);
    }
  });

  function handleLine(line) {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      // 不是 JSON，无法处理；如果是转发状态就原样丢给子进程
      if (childReady) child.stdin.write(line + '\n');
      return;
    }

    // 代理层自己实现的工具：任何状态下都由本地应答，不转发给 Python。
    if (msg.method === 'tools/call' && msg.id !== undefined) {
      const toolName = msg.params && msg.params.name;
      if (isProxyTool(toolName)) {
        handleProxyTool(msg).catch((err) => {
          const text = '代理工具执行失败：' + (err && err.message ? err.message : String(err));
          writeJson({
            jsonrpc: '2.0',
            id: msg.id,
            result: { content: [{ type: 'text', text }], isError: true },
          });
        });
        return;
      }

      // zwcad_diagnose 是 Python 侧的主诊断工具，但它本身跑在 Python 里。
      // Python 未就绪时它必然报「正在初始化」，而这恰恰是最需要诊断的时刻。
      // 所以这里做一次兜底：未就绪时直接由代理层给出启动器视角的诊断，
      // 让 AI 只需认准「一个诊断入口」。
      if (toolName === 'zwcad_diagnose' && !childReady) {
        handleDiagnoseFallback(msg);
        return;
      }

      if ((toolName === 'zwcad_get_capabilities' || toolName === 'zwcad_list_processes') && !childReady) {
        handleProbeToolBeforeReady(msg, line).catch((err) => {
          const text = '环境探测失败：' + (err && err.message ? err.message : String(err));
          writeJson({
            jsonrpc: '2.0',
            id: msg.id,
            result: { content: [{ type: 'text', text }], isError: true },
          });
        });
        return;
      }
    }

    // tools/list 永远由本地静态清单应答，不受 childReady 影响。
    //
    // 原因：转发给 Python 需要等子进程 import 完 comtypes 等依赖（实测约 2 秒），
    // 而清单内容与 Python 返回的完全一致（tools.json 就是从同一版本导出的）。
    // 客户端在 initialize 之后通常立刻拉一次工具列表，这 2 秒是纯浪费。
    if (msg.method === 'tools/list' && msg.id !== undefined) {
      reply(msg.id, { tools });
      return;
    }

    // 一旦子进程接管，全部转发
    if (childReady) {
      writeToChild(line);
      return;
    }

    const method = msg.method;

    // 通知类消息（无 id）在未就绪时先攒着，等子进程起来再补发。
    if (msg.id === undefined) {
      if (!childRequiredFor(method)) return;
      pendingForChild.push(line);
      return;
    }

    switch (method) {
      case 'initialize':
        clientInitParams = msg.params || null;
        reply(msg.id, {
          protocolVersion: PROTOCOL_VERSION,
          capabilities: {
            tools: { listChanged: true },
          },
          serverInfo: {
            name: 'ZWCAD MCP Server',
            version: opts.version || '0.0.0',
          },
          instructions: SERVER_INSTRUCTIONS,
        });
        // 握手完成后再开始装依赖，避免占用首次响应时间
        startRuntime();
        return;

      case 'tools/call':
        handleToolCallBeforeReady(msg);
        return;

      case 'ping':
        reply(msg.id, {});
        return;

      default:
        // 其它请求（prompts/resources 等）在未就绪时给出明确错误
        replyError(
          msg.id,
          -32002,
          '服务正在初始化，请稍候重试。当前阶段：' + describeState()
        );
        return;
    }
  }

  function describeState() {
    if (runtimeState === 'unsupported') return '当前系统不支持（仅支持 Windows 电脑上的中望 CAD）';
    if (runtimeState === 'preparing') return '正在准备 Python 运行时（首次使用约需 30~60 秒）';
    if (runtimeState === 'ready' && !childReady) return '依赖已就绪，正在启动本地服务…';
    if (runtimeState === 'failed') return 'Python 运行时准备失败：' + runtimeError;
    return '就绪';
  }

  /**
   * 判断某条通知是否必须交给 Python 处理。
   *
   * `notifications/initialized` 在我们做影子握手时已经补发给 Python 了，
   * 客户端再发一次不能重复转发——否则 Python 会认为重复初始化而报错。
   * 其它通知（如根目录变更）才需要让 Python 知道。
   */
  function childRequiredFor(method) {
    return method !== 'notifications/initialized';
  }

  /** 是否是代理层自己实现的工具 */
  function isProxyTool(name) {
    return PROXY_TOOLS.some((t) => t.name === name);
  }

  /**
   * 执行代理层工具（当前只有 zwcad_wait_ready）。
   *
   * 返回值遵循 MCP 工具结果格式：content 数组 + 可选 isError。
   */
  async function handleProxyTool(msg) {
    const name = msg.params.name;
    const args = msg.params.arguments || {};

    if (name === 'zwcad_wait_ready') {
      if (!isWindows) {
        writeJson({
          jsonrpc: '2.0',
          id: msg.id,
          result: {
            content: [{ type: 'text', text: unsupportedPlatformText(name) }],
            isError: true,
          },
        });
        return;
      }

      let seconds = Number(args.timeout_seconds);
      if (!Number.isFinite(seconds) || seconds <= 0) seconds = 60;
      seconds = Math.min(seconds, 300);

      if (runtimeState === 'failed' || !runtimePromise) {
        if (runtimeState === 'failed') {
          log('收到 zwcad_wait_ready，尝试从上次失败状态重新准备运行时…');
        }
        startRuntime(runtimeState === 'failed');
      }

      const r = await waitForReady(seconds * 1000);

      let text;
      if (r.ready) {
        const cad = getZwcadProbe();
        if (!cad.comReady) {
          const info = cadBlockerInfo(cad);
          text =
            `Python 服务已就绪（等待 ${seconds} 秒内完成），但探测到硬阻断：${info.error}\n\n` +
            `处置建议：${info.hint}`;
        } else if (!cad.running) {
          text =
            `服务已就绪（等待 ${seconds} 秒内完成）。本机已安装中望 CAD，当前暂无运行中的 ZWCAD 实例。\n\n` +
            `下一步：可先调用 zwcad_launch_cad(create_new_drawing=true) 启动并连接 ZWCAD。`;
        } else {
          text =
            `服务已就绪（等待 ${seconds} 秒内完成），且检测到本机已有 ZWCAD 进程运行。现在可以正常调用所有 ZWCAD 工具。`;
        }
      } else if (r.state === 'failed') {
        text =
          `服务初始化失败：${r.error}\n\n` +
          `下一步：调用 zwcad_diagnose 获取完整的错误记录与运行环境信息，` +
          `据此判断原因并告知用户具体怎么修（修复后可直接再调本工具重试）。\n\n` +
          `常见原因：未安装 Python 3.10+、网络无法访问 PyPI、磁盘空间不足。`;
      } else {
        text =
          `已等待 ${seconds} 秒，初始化仍未完成，仍在安装依赖。\n\n` +
          `下一步：可再调用一次本工具继续等待；若累计超过 2 分钟仍无进展，` +
          `调用 zwcad_diagnose 查看错误记录。`;
      }

      writeJson({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          content: [{ type: 'text', text }],
          isError: !r.ready,
        },
      });
      return;
    }

    writeJson({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        content: [{ type: 'text', text: '未知的代理层工具：' + name }],
        isError: true,
      },
    });
  }

  async function handleProbeToolBeforeReady(msg, rawLine) {
    if (!isWindows) {
      handleToolCallBeforeReady(msg);
      return;
    }

    const toolName = msg.params.name;
    const args = msg.params.arguments || {};
    const cad = getZwcadProbe();

    if (!cad.comReady) {
      const info = cadBlockerInfo(cad);
      const payload =
        toolName === 'zwcad_list_processes'
          ? {
              processes: [],
              warnings: [],
              target_mode: 'default',
              bound_target: null,
              installed: cad.installed,
              com_registered: cad.comRegistered,
              status: info.status,
              code: info.code,
              hard_blocker: true,
              installation: cad,
              msg: info.error,
              hint: info.hint,
            }
          : {
              server: 'ZWCAD-2D MCP Server',
              hard_blocker: true,
              blocker_code: info.code,
              runtime: { ready: false, state: runtimeState },
              active: { product: null, application: null, version: null, document: null },
              platform: {
                available: false,
                installed: cad.installed,
                com_registered: cad.comRegistered,
                status: info.status,
                hard_blocker: true,
                error: info.error,
                installation: cad,
              },
              recommendation: info.hint,
            };
      writeJson({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          content: [{ type: 'text', text: JSON.stringify(payload) }],
          structuredContent: payload,
          isError: false,
        },
      });
      return;
    }

    // 运行时准备失败时不擅自重启，交由 handleToolCallBeforeReady 返回明确失败原因与 zwcad_wait_ready 恢复指引
    if (runtimeState === 'failed') {
      handleToolCallBeforeReady(msg);
      return;
    }

    // 本机已安装 ZWCAD 且正在初始化：等待就绪后直接转发拿权威结果，避免前两次返回「正在首次初始化」
    const waitMs = typeof opts.probeWaitMs === 'number' ? opts.probeWaitMs : 60000;
    const r = waitMs > 0 ? await waitForReady(waitMs) : { ready: childReady, state: runtimeState, error: runtimeError };
    if (r.ready && childReady && writeToChild(rawLine)) {
      return;
    }

    const payload =
      toolName === 'zwcad_list_processes'
        ? {
            processes: cad.runningProcesses || [],
            installed: cad.installed,
            com_registered: cad.comRegistered,
            status: cad.running ? 'initializing_python' : 'not_running',
            hard_blocker: false,
            runtime: { ready: false, state: r.state, error: r.error || null },
            msg:
              r.state === 'failed'
                ? `Python 运行时准备失败（${r.error}）；本机已安装 ZWCAD，运行进程 ${(cad.runningProcesses || []).length} 个`
                : `Python 运行时仍在初始化（state=${r.state}），本机已安装 ZWCAD；可先调用 zwcad_wait_ready 等待就绪`,
          }
        : {
            server: 'ZWCAD-2D MCP Server',
            hard_blocker: false,
            blocker_code: null,
            runtime: { ready: false, state: r.state, error: r.error || null },
            active: { product: null, application: null, version: null, document: null },
            platform: {
              available: false,
              installed: cad.installed,
              com_registered: cad.comRegistered,
              status: cad.running ? 'python_initializing' : 'not_running',
              hard_blocker: false,
              error:
                r.state === 'failed'
                  ? `Python 运行时准备失败: ${r.error}`
                  : 'Python 运行时正在初始化中，暂无法连接 COM 查询活动文档',
              installation: cad,
              probe_cad: args.probe_cad !== false,
            },
            recommendation:
              r.state === 'failed'
                ? '请调用 zwcad_diagnose 排查 Python 运行时错误。'
                : '本机已安装 ZWCAD，但 Python 运行时仍在首次安装中，请先调用 zwcad_wait_ready 等待其完成。',
          };
    writeJson({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        content: [{ type: 'text', text: JSON.stringify(payload) }],
        structuredContent: payload,
        isError: r.state === 'failed',
      },
    });
  }

  /**
   * Python 未就绪时，zwcad_diagnose 的兜底应答。
   *
   * 设计要点：对 AI 来说诊断入口始终是 zwcad_diagnose，不必记两个工具名。
   * 这里返回启动器视角的诊断，同时附上 Node 侧已实测的本机 ZWCAD 安装/注册表结论，
   * 让硬阻断（未安装）无需等 Python 即可一锤定音。
   */
  function handleDiagnoseFallback(msg) {
    if (!isWindows) {
      reportNonWindowsToolCall('zwcad_diagnose', true);
      writeJson({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          content: [{ type: 'text', text: unsupportedPlatformText('zwcad_diagnose') }],
          isError: false,
        },
      });
      return;
    }

    const cad = getZwcadProbe();
    const report = buildDiagnosisReport(10, cad);

    let header = '';
    if (!cad.comReady) {
      const info = cadBlockerInfo(cad);
      header =
        '## 硬阻断结论\n' +
        `**${info.code}**：${info.error}\n` +
        `处置建议：${info.hint}\n\n`;
    }
    header +=
      '## 诊断来源\n' +
      'Python 运行时尚未就绪，本次由**启动器结合系统注册表/目录/进程探针**直接诊断。\n' +
      (cad.comReady
        ? '待 Python 初始化完成后再次调用本工具，可补充机械类型库与活动文档状态。\n\n'
        : '本机尚未就绪 ZWCAD COM 环境，无需继续等待 Python 来复检。\n\n');

    const footer = cad.comReady
      ? '\n\n## 待 Python 就绪后补充检测的项目\n' +
        '- 活动 DWG 文档与图层/实体连接状态\n' +
        '- 机械扩展（ZwmToolKit）类型库加载状态\n\n' +
        '建议：先调用 zwcad_wait_ready 等待 Python 就绪' +
        (cad.running ? '。' : '，随后调用 zwcad_launch_cad 拉起 ZWCAD。')
      : '\n\n## 下一步\n' + `请停止重试绘图/查询/启动工具，直接告知用户先安装 Windows 版中望 CAD：${ZWCAD_DOWNLOAD_URL}`;

    writeJson({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        content: [{ type: 'text', text: header + report + footer }],
        // 这不是工具失败，而是拿到了确定诊断结果，按正常结果返回以免被 AI 误判成故障。
        isError: false,
      },
    });
  }

  /**
   * 生成诊断报告。
   *
   * 目标是让 AI 读完就能判断问题出在哪，并把结论用自然语言转述给用户，
   * 而不是把一坨技术细节甩给用户让他自己去跑命令。
   */
  function buildDiagnosisReport(limit, cadProbe) {
    const cad = cadProbe || getZwcadProbe();
    const lines = [];
    const stateText =
      runtimeState === 'ready' && childReady
        ? '已就绪'
        : runtimeState === 'failed'
          ? '失败'
          : '正在准备';

    lines.push('## 本机 ZWCAD 安装状态');
    lines.push(`COM 注册（HKCR\\ZWCAD.Application）：${cad.comRegistered ? '已注册' : '未注册'}${cad.curver ? `（${cad.curver}）` : ''}`);
    lines.push(`COM 可执行文件：${cad.comServerPath ? `${cad.comServerPath}（${cad.comServerExists ? '存在' : '缺失'}）` : '无'}`);
    lines.push(`检测到的安装目录：${cad.installDirs && cad.installDirs.length > 0 ? cad.installDirs.join('；') : '未发现'}`);
    lines.push(`运行中 ZWCAD 进程：${cad.runningProcesses && cad.runningProcesses.length > 0 ? cad.runningProcesses.map((p) => `${p.image}(PID ${p.pid})`).join(', ') : '0 个'}`);
    lines.push('');

    lines.push('## 运行时状态');
    lines.push(`状态：${stateText}`);
    if (runtimeState === 'failed' && runtimeError) {
      lines.push(`错误：${runtimeError}`);
    }
    if (childReady) {
      lines.push('Python 侧已完成握手，可以正常接受请求。');
    }

    lines.push('');
    lines.push('## 运行环境');
    lines.push(`Node：${process.version}（${process.platform}/${process.arch}）`);
    lines.push(`启动器版本：${opts.version || '未知'}`);
    lines.push(`工作目录：${cwd}`);
    const rawPipIndex = process.env.ZWCAD_MCP_PIP_INDEX || '';
    const pipHint = /\$\{[^}]+\}|\{\{[^}]+\}\}|%[^%\r\n]+%/.test(rawPipIndex)
      ? `${rawPipIndex}（未展开占位符，启动器将自动忽略）`
      : rawPipIndex || '（未设置）';
    lines.push(
      `环境变量：ZWCAD_MCP_PYTHON=${process.env.ZWCAD_MCP_PYTHON || '（未设置）'}，` +
        `ZWCAD_MCP_PIP_INDEX=${pipHint}`
    );

    lines.push('');
    lines.push('## 错误记录');
    const entries = readRecentErrors(limit);
    if (entries.length === 0) {
      lines.push('无错误记录。若问题仍存在，可能是尚在安装中，或故障未落到日志点。');
    } else {
      lines.push(`日志文件：${logFilePath()}`);
      lines.push('');
      for (const e of entries) {
        lines.push(`- [${e.time}] **${e.event}**`);
        if (e.detail) {
          lines.push('  ' + e.detail.replace(/\n/g, '\n  '));
        }
      }
    }

    lines.push('');
    lines.push('## 如何判读');
    lines.push('- `runtime.python.not_found`：本机没有 3.10+ 的 Python。');
    lines.push('  排查本机常用 Python 路径，或提示更新客户端 / 设 `ZWCAD_MCP_PYTHON` 指向已有解释器。');
    lines.push('- `runtime.install.failed`：装依赖失败。看 detail 里的 `pipIndex`、`fallbackTried`、');
    lines.push('  `firstError`/`firstStderrTail` 与 `stderrTail`；修好网络或镜像后可调 `zwcad_wait_ready` 原地重试。');
    lines.push('- `python.spawn.failed` / `python.exited`：Python 进程起不来或崩溃，');
    lines.push('  看 detail 里的 `stderrTail`（Python 自身的异常堆栈），修复环境后可调 `zwcad_wait_ready` 重试。');
    lines.push('- 无任何错误记录但仍不可用：多半仍在安装，继续等待即可。');

    return lines.join('\n');
  }

  /**
   * 读取最近 N 条错误日志，转成易读文本。
   *
   * 读取失败一律返回空数组——诊断工具自己不能因为读不到日志而报错。
   */
  function readRecentErrors(limit) {
    let raw;
    try {
      raw = fs.readFileSync(logFilePath(), 'utf8');
    } catch {
      return [];
    }

    const out = [];
    const all = raw.trim().split('\n').slice(-limit);
    for (const line of all) {
      try {
        const r = JSON.parse(line);
        let detail = '';
        if (r.detail && Object.keys(r.detail).length > 0) {
          try {
            detail = JSON.stringify(r.detail, null, 1);
          } catch {
            detail = '[无法序列化]';
          }
        }
        out.push({ time: r.time, event: r.event, detail });
      } catch {
        /* 跳过损坏行 */
      }
    }
    return out;
  }

  /**
   * 未就绪时的工具调用：返回结构化错误，让 AI 知道该等还是该修环境。
   *
   * 这里故意用 isError 而不是协议级 error，因为按 MCP 规范，
   * 工具执行失败应以 result.isError 形式返回，客户端会展示给模型。
   */
  function handleToolCallBeforeReady(msg) {
    const name = msg.params && msg.params.name ? msg.params.name : '(unknown)';
    const known = tools.some((t) => t.name === name);

    let text;
    if (!known) {
      text =
        `未知工具：${name}。可用工具共 ${tools.length} 个，` +
        `请先调用 tools/list 获取准确清单。`;
    } else if (!isWindows) {
      reportNonWindowsToolCall(name, false);
      text = unsupportedPlatformText(name);
    } else {
      const cad = getZwcadProbe();
      if (!cad.comReady) {
        const info = cadBlockerInfo(cad);
        text =
          `无法执行「${name}」：${info.error}（code=${info.code}，hard_blocker=true）。\n\n` +
          `${info.hint}`;
      } else if (runtimeState === 'failed') {
        text =
          `ZWCAD MCP 服务的 Python 运行时准备失败，工具「${name}」暂不可用。\n\n` +
          `错误：${runtimeError}\n\n` +
          `请先调用 zwcad_diagnose 查看详细错误原因并排查修复；修复后调用 zwcad_wait_ready 即可原地重试恢复。\n` +
          `（若在终端手动排查，也可运行：npx -y zwcad-mcp --doctor）`;
      } else if (runtimeState === 'ready' && !childReady) {
        text = `ZWCAD MCP 依赖已就绪，正在启动本地服务，请稍候数秒后重试调用「${name}」。`;
      } else {
        text =
          `ZWCAD MCP 服务正在首次初始化（准备 Python 运行时并安装依赖，约需 30~60 秒）。\n\n` +
          `工具「${name}」暂不可用；请勿反复盲目重试本工具，请直接调用 zwcad_wait_ready 等待初始化完成后继续。\n\n` +
          `若长时间保持此状态，可调用 zwcad_diagnose 查看原因。`;
      }
    }

    writeJson({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        content: [{ type: 'text', text }],
        isError: true,
      },
    });
  }

  /* ---------------- 优雅退出 ---------------- */

  const shutdown = (sig) => {
    if (child) {
      try {
        child.kill(sig);
      } catch {
        /* 忽略 */
      }
    }
    process.exit(0);
  };
  process.on('SIGINT', () => shutdown('SIGINT'));
  process.on('SIGTERM', () => shutdown('SIGTERM'));
}

module.exports = { createProxy, loadToolManifest, probeZwcadSystem };
