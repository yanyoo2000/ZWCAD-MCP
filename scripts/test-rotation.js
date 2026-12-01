/**
 * 轮转测试：在独立临时目录中写入超过 1MB 后，应生成 .1 备份并重置主文件。
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');

const prevLogDir = process.env.ZWCAD_MCP_LOG_DIR;
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'zwcad-rotation-test-'));
process.env.ZWCAD_MCP_LOG_DIR = tmpDir;

const { logError, logFilePath, resolveLogDir } = require('../lib/errorlog');

try {
  const file = logFilePath();
  const dir = resolveLogDir();

  console.log('临时测试目录:', dir);
  console.log('起始状态: 无日志');

  // 每条约 1KB，写 1200 条 => 约 1.2MB，必然触发轮转
  const payload = 'y'.repeat(900);
  const N = 1200;
  for (let i = 0; i < N; i++) {
    logError('test.rotate', { seq: i, payload });
  }

  const files = fs.readdirSync(dir).filter((x) => x.startsWith('error.log')).sort();
  console.log('\n轮转后的文件:');
  for (const f of files) {
    const st = fs.statSync(path.join(dir, f));
    console.log(`  ${f}  ${(st.size / 1024).toFixed(1)} KB`);
  }

  const mainSize = fs.statSync(file).size;
  const hasBackup = files.some((f) => f === 'error.log.1');

  console.log('\n主文件大小      :', (mainSize / 1024).toFixed(1), 'KB（应 < 1024）');
  console.log('存在 .1 备份    :', hasBackup ? '是' : '否');
  console.log('总文件数        :', files.length, '（应 <= 4）');

  const ok = mainSize <= 1024 * 1024 && hasBackup && files.length <= 4;
  console.log('\n' + (ok ? '✅ 轮转机制正常' : '❌ 轮转异常'));
  if (!ok) process.exitCode = 1;
} finally {
  if (prevLogDir === undefined) delete process.env.ZWCAD_MCP_LOG_DIR;
  else process.env.ZWCAD_MCP_LOG_DIR = prevLogDir;
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
