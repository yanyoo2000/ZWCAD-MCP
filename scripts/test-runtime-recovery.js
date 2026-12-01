/**
 * 验证启动器与代理层的自愈恢复逻辑：
 *   1. resolvePipIndex() 过滤 ${...} / {{...}} / %...% 模板、参数注入及非 HTTP(S)/FILE URL，且日志对凭据脱敏；
 *   2. runStreaming() 保留 stderrTail、包装命令不存在报错、并支持超时中止；
 *   3. installDeps() 指定镜像失败时自动回退默认 PyPI 源重试，双失败时同时记录 firstError / firstStderrTail / stderrTail；
 *   4. lib/proxy.js 在 ensureRuntime 失败后、以及子进程握手前崩溃退出后，调用 zwcad_wait_ready 均可原地重试并恢复就绪。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn } = require('child_process');

const tmpLogDir = fs.mkdtempSync(path.join(os.tmpdir(), 'zwcad-recovery-test-'));
process.env.ZWCAD_MCP_LOG_DIR = tmpLogDir;

const {
  resolvePipIndex,
  sanitizeUrlForLog,
  buildPipArgs,
  runStreaming,
  installDeps,
} = require('../bridge');
const { logFilePath } = require('../lib/errorlog');

async function testBridgePipIndexAndFallback() {
  const prev = process.env.ZWCAD_MCP_PIP_INDEX;
  try {
    delete process.env.ZWCAD_MCP_PIP_INDEX;
    assert.strictEqual(resolvePipIndex(), null);

    for (const invalid of [
      '   ',
      '${ZWCAD_MCP_PIP_INDEX}',
      '{{ZWCAD_MCP_PIP_INDEX}}',
      '%ZWCAD_MCP_PIP_INDEX%',
      'https://mirror.example/${TOKEN}/simple',
      'undefined',
      'null',
      '--extra-index-url',
      'pypi.tuna.tsinghua.edu.cn/simple',
    ]) {
      process.env.ZWCAD_MCP_PIP_INDEX = invalid;
      assert.strictEqual(resolvePipIndex(), null, `应忽略无效配置: ${invalid}`);
    }

    process.env.ZWCAD_MCP_PIP_INDEX = 'https://pypi.tuna.tsinghua.edu.cn/simple';
    assert.strictEqual(resolvePipIndex(), 'https://pypi.tuna.tsinghua.edu.cn/simple');

    // URL 凭据脱敏
    assert.strictEqual(
      sanitizeUrlForLog('https://alice:s3cr3t@pypi.internal.local/simple'),
      'https://***@pypi.internal.local/simple'
    );

    // buildPipArgs 参数结构
    const withIdx = buildPipArgs('https://pypi.tuna.tsinghua.edu.cn/simple');
    assert.ok(withIdx.includes('-i'));
    assert.ok(withIdx.includes('https://pypi.tuna.tsinghua.edu.cn/simple'));
    const withoutIdx = buildPipArgs(null);
    assert.ok(!withoutIdx.includes('-i'));

    // 场景 A：指定镜像失败后，去掉 -i 自动回退默认源并成功
    process.env.ZWCAD_MCP_PIP_INDEX = 'https://alice:s3cr3t@pypi.internal.local/simple';
    const calls = [];
    await installDeps('python.exe', async (_exe, args) => {
      calls.push(args);
      if (calls.length === 1) {
        const err = new Error('mirror failed');
        err.stderrTail = 'ERROR: from versions: none';
        throw err;
      }
    });
    assert.strictEqual(calls.length, 2, '镜像失败后应自动回退重试一次');
    assert.ok(calls[0].includes('-i'), '第一次应携带 -i 镜像参数');
    assert.ok(!calls[1].includes('-i'), '回退默认源时应去掉 -i 参数');

    // 场景 B：镜像与回退都失败时，记录脱敏后源地址、firstStderrTail 与最终 stderrTail
    let attempt = 0;
    await assert.rejects(
      installDeps('python.exe', async () => {
        attempt++;
        const err = new Error(attempt === 1 ? 'mirror timeout' : 'network down');
        err.stderrTail = attempt === 1 ? 'FIRST_ERR_TAIL' : 'FINAL_ERR_TAIL';
        throw err;
      }),
      /network down/
    );

    const logLines = fs.readFileSync(logFilePath(), 'utf8').trim().split('\n');
    const last = JSON.parse(logLines[logLines.length - 1]);
    assert.strictEqual(last.event, 'runtime.install.failed');
    assert.strictEqual(last.detail.fallbackTried, true);
    assert.strictEqual(last.detail.pipIndex, 'https://***@pypi.internal.local/simple');
    assert.strictEqual(last.detail.firstError, 'mirror timeout');
    assert.strictEqual(last.detail.firstStderrTail, 'FIRST_ERR_TAIL');
    assert.strictEqual(last.detail.stderrTail, 'FINAL_ERR_TAIL');

    // 场景 C：未展开占位符会被忽略，仅按默认源执行 1 次
    process.env.ZWCAD_MCP_PIP_INDEX = '${ZWCAD_MCP_PIP_INDEX}';
    const noPlaceholderCalls = [];
    await installDeps('python.exe', async (_exe, args) => {
      noPlaceholderCalls.push(args);
    });
    assert.strictEqual(noPlaceholderCalls.length, 1);
    assert.ok(!noPlaceholderCalls[0].includes('-i'), '未展开占位符不应传 -i');
  } finally {
    if (prev === undefined) delete process.env.ZWCAD_MCP_PIP_INDEX;
    else process.env.ZWCAD_MCP_PIP_INDEX = prev;
  }
}

async function testRunStreamingBehavior() {
  // 1. 正常退出
  await runStreaming(process.execPath, ['-e', 'console.log("stream-ok")'], '正常命令', 5000);

  // 2. 非零退出码附带 stderrTail 与末行信息
  await assert.rejects(
    runStreaming(
      process.execPath,
      ['-e', 'console.error("line-1"); console.error("line-last-中文"); process.exit(2);'],
      '非零测试',
      5000
    ),
    (err) => {
      assert.ok(err.message.includes('非零测试 失败（退出码 2）：line-last-中文'));
      assert.ok(err.stderrTail && err.stderrTail.includes('line-1'));
      return true;
    }
  );

  // 3. 不存在的可执行文件
  await assert.rejects(
    runStreaming('definitely-nonexistent-exe-zwcad-test', [], '缺失命令', 5000),
    /缺失命令 无法启动/
  );

  // 4. 超时保护
  await assert.rejects(
    runStreaming(process.execPath, ['-e', 'setTimeout(() => {}, 10000)'], '超时测试', 150),
    /超时测试 超时/
  );
}

function runProxySession(hostScript, runner) {
  return new Promise((resolve, reject) => {
    const proc = spawn(process.execPath, ['-e', hostScript], {
      env: { ...process.env, ZWCAD_MCP_LOG_DIR: tmpLogDir },
      stdio: ['pipe', 'pipe', 'pipe'],
    });

    let stdoutBuf = '';
    let stderrBuf = '';
    const pending = new Map();
    const stderrWaiters = [];

    const timer = setTimeout(() => {
      proc.kill();
      reject(new Error('proxy recovery test timed out\nstderr:\n' + stderrBuf));
    }, 10000);

    proc.stderr.on('data', (d) => {
      stderrBuf += d.toString('utf8');
      for (let i = stderrWaiters.length - 1; i >= 0; i--) {
        if (stderrBuf.includes(stderrWaiters[i].needle)) {
          const w = stderrWaiters.splice(i, 1)[0];
          w.resolve();
        }
      }
    });

    proc.stdout.on('data', (d) => {
      stdoutBuf += d.toString('utf8');
      let idx;
      while ((idx = stdoutBuf.indexOf('\n')) !== -1) {
        const line = stdoutBuf.slice(0, idx).trim();
        stdoutBuf = stdoutBuf.slice(idx + 1);
        if (!line) continue;
        const msg = JSON.parse(line);
        if (msg.id !== undefined && pending.has(msg.id)) {
          const cb = pending.get(msg.id);
          pending.delete(msg.id);
          cb(msg);
        }
      }
    });

    function rpc(id, method, params) {
      return new Promise((res) => {
        pending.set(id, res);
        proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
      });
    }

    function waitStderr(needle) {
      if (stderrBuf.includes(needle)) return Promise.resolve();
      return new Promise((res) => stderrWaiters.push({ needle, resolve: res }));
    }

    async function closeCleanly() {
      clearTimeout(timer);
      await new Promise((res) => {
        if (proc.exitCode !== null || proc.killed) {
          res();
          return;
        }
        const killFallback = setTimeout(() => {
          try {
            proc.kill();
          } catch {
            /* 忽略 */
          }
          res();
        }, 1000);
        proc.once('close', () => {
          clearTimeout(killFallback);
          res();
        });
        try {
          proc.stdin.end();
        } catch {
          clearTimeout(killFallback);
          res();
        }
      });
    }

    runner({ rpc, waitStderr })
      .then(async () => {
        await closeCleanly();
        resolve();
      })
      .catch(async (err) => {
        await closeCleanly();
        err.message += '\nproxy stderr:\n' + stderrBuf;
        reject(err);
      });
  });
}

async function testProxyRecoveryScenarios() {
  const repoRoot = path.resolve(__dirname, '..');

  const childMockScript = `
    let buf = '';
    process.stdin.on('data', (d) => {
      buf += d.toString('utf8');
      let idx;
      while ((idx = buf.indexOf('\\n')) !== -1) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!line) continue;
        const msg = JSON.parse(line);
        if (msg.method === 'initialize') {
          process.stdout.write(JSON.stringify({
            jsonrpc: '2.0', id: msg.id,
            result: { protocolVersion: '2024-11-05', capabilities: {}, serverInfo: { name: 'mock', version: '1' } }
          }) + '\\n');
        } else if (msg.method === 'tools/call') {
          process.stdout.write(JSON.stringify({
            jsonrpc: '2.0', id: msg.id,
            result: { content: [{ type: 'text', text: 'MOCK_OK:' + msg.params.name }], isError: false }
          }) + '\\n');
        }
      }
    });
  `;

  // 场景 1：ensureRuntime 第 1 次抛错 -> 调 zwcad_wait_ready 原地重试并恢复
  const ensureFailHost = `
    const { createProxy } = require(${JSON.stringify(path.join(repoRoot, 'lib', 'proxy'))});
    let attempts = 0;
    createProxy({
      cwd: ${JSON.stringify(repoRoot)},
      version: '1.3.2',
      childArgs: ['-e', ${JSON.stringify(childMockScript)}],
      log: (m) => process.stderr.write('[test-log] ' + m + '\\n'),
      ensureRuntime: async () => {
        attempts++;
        if (attempts === 1) throw new Error('simulated first failure');
        return process.execPath;
      },
    });
  `;

  await runProxySession(ensureFailHost, async ({ rpc, waitStderr }) => {
    const initRes = await rpc(1, 'initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'test-client', version: '1.0.0' },
    });
    assert.strictEqual(initRes.result.serverInfo.name, 'ZWCAD MCP Server');

    await waitStderr('运行时准备失败：simulated first failure');

    const failCall = await rpc(2, 'tools/call', { name: 'zwcad_get_capabilities', arguments: {} });
    assert.strictEqual(failCall.result.isError, true);
    assert.ok(failCall.result.content[0].text.includes('simulated first failure'));

    const retryRes = await rpc(3, 'tools/call', {
      name: 'zwcad_wait_ready',
      arguments: { timeout_seconds: 5 },
    });
    assert.strictEqual(retryRes.result.isError, false, '原地重试后应就绪');
    assert.ok(retryRes.result.content[0].text.includes('服务已就绪'));

    const okCall = await rpc(4, 'tools/call', { name: 'zwcad_get_capabilities', arguments: {} });
    assert.strictEqual(okCall.result.isError, false);
    assert.strictEqual(okCall.result.content[0].text, 'MOCK_OK:zwcad_get_capabilities');
  });

  // 场景 2：子进程握手前直接非 0 退出（python.exited）-> 代理不退出，zwcad_wait_ready 原地拉起新子进程恢复
  const crashWithEnvSwitchHost = `
    const { createProxy } = require(${JSON.stringify(path.join(repoRoot, 'lib', 'proxy'))});
    let attempts = 0;
    const dynamicBoot = \`
      const fs = require('fs');
      if (process.env.CRASH_ONCE === '1') {
        console.error('BOOT_CRASH_ERR');
        process.exit(1);
      }
    \` + ${JSON.stringify(childMockScript)};
    createProxy({
      cwd: ${JSON.stringify(repoRoot)},
      version: '1.3.2',
      childArgs: ['-e', dynamicBoot],
      log: (m) => process.stderr.write('[test-log] ' + m + '\\n'),
      extraEnv: { get CRASH_ONCE() { return attempts === 1 ? '1' : '0'; } },
      ensureRuntime: async () => {
        attempts++;
        return process.execPath;
      },
    });
  `;

  await runProxySession(crashWithEnvSwitchHost, async ({ rpc, waitStderr }) => {
    await rpc(1, 'initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'test-client', version: '1.0.0' },
    });

    await waitStderr('MCP Server 退出，code=1');

    // 确认 proxy 仍存活，调 zwcad_diagnose 能看到崩溃状态与日志
    const diagRes = await rpc(2, 'tools/call', {
      name: 'zwcad_diagnose',
      arguments: { probe_cad: false },
    });
    assert.strictEqual(diagRes.result.isError, false);
    assert.ok(diagRes.result.content[0].text.includes('BOOT_CRASH_ERR'));

    // 修好后调 zwcad_wait_ready 原地恢复
    const retryRes = await rpc(3, 'tools/call', {
      name: 'zwcad_wait_ready',
      arguments: { timeout_seconds: 5 },
    });
    assert.strictEqual(retryRes.result.isError, false, '握手前崩溃后应支持原地拉起恢复');

    const okCall = await rpc(4, 'tools/call', { name: 'zwcad_get_capabilities', arguments: {} });
    assert.strictEqual(okCall.result.content[0].text, 'MOCK_OK:zwcad_get_capabilities');
  });

  // 场景 3：非 Windows（如 macOS darwin）允许秒连握手与 tools/list，但调任何工具均返回清晰人话提示且不调用 ensureRuntime
  const macHost = `
    const { createProxy } = require(${JSON.stringify(path.join(repoRoot, 'lib', 'proxy'))});
    let attempts = 0;
    createProxy({
      cwd: ${JSON.stringify(repoRoot)},
      version: '1.3.3',
      platform: 'darwin',
      childArgs: [],
      log: (m) => process.stderr.write('[test-log] ' + m + '\\n'),
      ensureRuntime: async () => {
        attempts++;
        throw new Error('should never run ensureRuntime on darwin');
      },
    });
  `;

  await runProxySession(macHost, async ({ rpc }) => {
    const initRes = await rpc(1, 'initialize', {
      protocolVersion: '2024-11-05',
      capabilities: {},
      clientInfo: { name: 'mac-client', version: '1.0.0' },
    });
    assert.strictEqual(initRes.result.serverInfo.name, 'ZWCAD MCP Server');

    const listRes = await rpc(2, 'tools/list', {});
    assert.ok(Array.isArray(listRes.result.tools) && listRes.result.tools.length > 0);

    const bizCall = await rpc(3, 'tools/call', { name: 'zwcad_get_capabilities', arguments: {} });
    assert.strictEqual(bizCall.result.isError, true);
    assert.ok(bizCall.result.content[0].text.includes('Windows'));
    assert.ok(bizCall.result.content[0].text.includes('macOS'));

    const waitCall = await rpc(4, 'tools/call', {
      name: 'zwcad_wait_ready',
      arguments: { timeout_seconds: 5 },
    });
    assert.strictEqual(waitCall.result.isError, true);
    assert.ok(waitCall.result.content[0].text.includes('Windows'));

    const diagCall = await rpc(5, 'tools/call', {
      name: 'zwcad_diagnose',
      arguments: { probe_cad: false },
    });
    assert.strictEqual(diagCall.result.isError, false);
    assert.ok(diagCall.result.content[0].text.includes('Windows'));
  });
}

(async () => {
  try {
    await testBridgePipIndexAndFallback();
    await testRunStreamingBehavior();
    await testProxyRecoveryScenarios();
    console.log('✅ runtime recovery 测试通过');
  } finally {
    fs.rmSync(tmpLogDir, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error('❌ runtime recovery 测试失败:', err);
  process.exit(1);
});
