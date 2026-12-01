/**
 * 冒烟测试：在独立临时目录中验证 errorlog 模块的写入与容错行为，不触碰真实 ~/.workbuddy。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const expectDefaultDir = path.join(os.homedir(), '.workbuddy', 'zwcad-mcp-runtime', 'logs');
const prevLogDir = process.env.ZWCAD_MCP_LOG_DIR;
delete process.env.ZWCAD_MCP_LOG_DIR;

const { logError, logFilePath, resolveLogDir } = require('../lib/errorlog');
assert.strictEqual(resolveLogDir(), expectDefaultDir, '未覆盖环境变量时应解析到默认日志目录');

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'zwcad-errorlog-test-'));
process.env.ZWCAD_MCP_LOG_DIR = tmpDir;

try {
  console.log('临时测试日志目录:', resolveLogDir());
  console.log('日志文件路径    :', logFilePath());

  // 1. 基本写入
  logError('test.basic', { message: 'hello', count: 42 });

  // 2. 含 Error 对象
  logError('test.error_object', { error: new Error('模拟异常') });

  // 3. 超长字符串截断
  logError('test.long_string', { blob: 'x'.repeat(10000) });

  // 4. 循环引用（sanitize 深度保护）
  const circular = { name: 'root' };
  circular.self = circular;
  logError('test.circular', circular);

  // 5. 含 undefined / null
  logError('test.nullish', { a: null, b: undefined, c: false, d: 0 });

  const file = logFilePath();
  if (!fs.existsSync(file)) {
    console.error('❌ 日志文件未创建');
    process.exit(1);
  }

  const lines = fs.readFileSync(file, 'utf8').trim().split('\n');
  console.log('\n写入条数:', lines.length);

  let bad = 0;
  for (const line of lines) {
    try {
      const r = JSON.parse(line);
      if (!r.time || !r.event || !r.pid) {
        console.error('❌ 缺字段:', line.slice(0, 80));
        bad++;
      }
    } catch {
      console.error('❌ 非法 JSON:', line.slice(0, 80));
      bad++;
    }
  }

  const events = lines.map((l) => JSON.parse(l).event);
  console.log('事件列表:', events.join(', '));

  const expected = [
    'test.basic',
    'test.error_object',
    'test.long_string',
    'test.circular',
    'test.nullish',
  ];
  const allPresent = expected.every((e) => events.includes(e));

  console.log('\n全部事件已记录:', allPresent ? '是' : '否');
  console.log('格式错误条数    :', bad);

  if (allPresent && bad === 0) {
    console.log('\n✅ errorlog 冒烟测试通过');
  } else {
    console.log('\n❌ 测试未通过');
    process.exitCode = 1;
  }
} finally {
  if (prevLogDir === undefined) delete process.env.ZWCAD_MCP_LOG_DIR;
  else process.env.ZWCAD_MCP_LOG_DIR = prevLogDir;
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
