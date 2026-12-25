'use strict';

// DUMB_NODE_MODULES=/path/to/patched/global/node_modules node --test tests/node_tar_compat.test.cjs
// This suite only reads the tool installations; all CLI work is local, offline and disposable.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { Readable } = require('node:stream');
const { pipeline } = require('node:stream/promises');
const test = require('node:test');
const { install } = require('../scripts/install_node_tar.cjs');

const modules = process.env.DUMB_NODE_MODULES;
const needsTools = { skip: !modules && 'Set DUMB_NODE_MODULES to the patched npm/pnpm directory' };

function scratch(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'node-tar-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

function cli(root, cwd, script, ...args) {
  return execFileSync(process.execPath, [path.join(modules, script), ...args], {
    cwd, encoding: 'utf8', timeout: 30000, stdio: 'pipe',
    env: {
      PATH: process.env.PATH, HOME: root, TMPDIR: root, npm_config_offline: 'true',
      npm_config_cache: path.join(root, 'npm-cache'), npm_config_update_notifier: 'false',
    },
  });
}

test('installer replaces both tar 7 bundles and keeps the tar 8 library usable on repeat', t => {
  const root = scratch(t);
  const source = path.join(root, 'source');
  const main = './dist/commonjs/index.min.js';
  const bundles = ['npm', 'pnpm/dist'].map(tool => path.join(root, tool, 'node_modules/tar'));
  const previous = process.umask(0o077);
  try {
    fs.mkdirSync(path.join(source, 'dist/commonjs'), { recursive: true });
    fs.writeFileSync(path.join(source, 'package.json'), JSON.stringify({
      name: 'tar', version: '8.2.1', main, exports: { '.': { require: { default: main } } },
    }));
    fs.writeFileSync(path.join(source, 'LICENSE.md'), 'fixture');
    fs.writeFileSync(path.join(source, main), 'module.exports = { library: () => "upstream" };');
    for (const target of bundles) {
      fs.mkdirSync(target, { recursive: true });
      fs.writeFileSync(path.join(target, 'package.json'), '{"name":"tar","version":"7.5.22"}');
      fs.writeFileSync(path.join(target, 'obsolete.js'), '');
    }

    for (let pass = 0; pass < 2; pass++) {
      install(source, root);
      for (const target of bundles) {
        const pkg = JSON.parse(fs.readFileSync(path.join(target, 'package.json')));
        assert.equal(pkg.version, '8.2.1');
        assert.equal(pkg.main, './node_tar_compat.cjs');
        assert.equal(pkg.exports['.'].require.default, pkg.main);
        assert.equal(fs.existsSync(path.join(target, 'obsolete.js')), false);
        for (const name of ['', 'dist', 'dist/commonjs', main, pkg.main, 'LICENSE.md', 'package.json']) {
          const stat = fs.statSync(path.join(target, name));
          assert.equal(stat.mode & 0o777, stat.isDirectory() ? 0o755 : 0o644, name);
        }
        // A fresh module cache on each pass exercises the real package exports.
        execFileSync(process.execPath, ['-e', `
          const assert = require('node:assert/strict');
          const tar = require('tar');
          assert.equal(tar.library(), 'upstream');
          assert.equal(typeof tar.c, 'function');
          assert.equal(typeof tar.x, 'function');
          assert.equal(typeof tar.t, 'function');
        `], { cwd: path.resolve(target, '../..'), timeout: 5000 });
      }
    }
  } finally {
    process.umask(previous);
  }
});

test('installer preserves newer releases, rejects unexpected bundles and never follows a linked target', t => {
  const root = scratch(t);
  const target = path.join(root, 'npm/node_modules/tar');
  const source = path.join(root, 'source');
  fs.mkdirSync(target, { recursive: true });
  fs.mkdirSync(source);
  const write = (dir, version, name = 'tar') => fs.writeFileSync(path.join(dir, 'package.json'),
    JSON.stringify({ name, version, main: './dist/commonjs/index.min.js' }));
  write(source, '8.2.1');
  for (const version of ['8.0.2', '8.2.1', '9.0.0']) {
    write(target, version);
    install(source, root);
    assert.equal(JSON.parse(fs.readFileSync(path.join(target, 'package.json'))).version, version);
  }
  write(target, '7.5.22', 'not-tar');
  assert.throws(() => install(source, root), /metadata/);
  fs.renameSync(target, path.join(root, 'elsewhere'));
  fs.symlinkSync(path.join(root, 'elsewhere'), target);
  assert.throws(() => install(source, root), /linked/);
});

test('npm pack strips project-local patches, supports npm diff and both package managers install offline', needsTools, t => {
  const root = scratch(t);
  const pkg = path.join(root, 'package');
  fs.mkdirSync(pkg);
  fs.writeFileSync(path.join(pkg, 'package.json'), JSON.stringify({
    name: 'example-tool', version: '1.0.0', files: ['bin.js'], bin: { example: 'bin.js' },
    patchedDependencies: { example: 'unpublished.patch' },
  }));
  fs.writeFileSync(path.join(pkg, 'bin.js'), '#!/usr/bin/env node\n', { mode: 0o755 });
  fs.writeFileSync(path.join(pkg, 'excluded'), 'not in the package');
  const npm = 'npm/bin/npm-cli.js';
  const report = JSON.parse(cli(root, pkg, npm, 'pack', '--offline', '--ignore-scripts', '--json'));
  const packed = Object.values(report)[0];
  assert.deepEqual(packed.files.map(f => f.path), ['bin.js', 'package.json']);
  const archive = path.join(pkg, packed.filename);
  const item = fs.readFileSync(archive);
  const tar = require(path.join(modules, 'npm/node_modules/tar'));
  let manifest;
  tar.t({ onentry(entry) {
    if (entry.path !== 'package/package.json') return entry.resume();
    const chunks = [];
    entry.on('data', chunk => chunks.push(chunk));
    entry.on('end', () => { manifest = JSON.parse(Buffer.concat(chunks)); });
  } }).end(item);
  assert.equal(manifest.name, 'example-tool');
  assert.equal('patchedDependencies' in manifest, false);
  assert.ok(JSON.parse(fs.readFileSync(path.join(pkg, 'package.json'))).patchedDependencies);
  for (const tool of [npm, 'pnpm/bin/pnpm.cjs']) {
    const cwd = fs.mkdtempSync(path.join(root, 'consumer-'));
    fs.writeFileSync(path.join(cwd, 'package.json'), '{"name":"consumer","private":true}');
    const flags = tool === npm ? ['--no-fund', '--no-audit'] : ['--config.manage-package-manager-versions=false'];
    cli(root, cwd, tool, 'install', '--offline', '--ignore-scripts', ...flags, archive);
    fs.accessSync(path.join(cwd, 'node_modules/.bin/example'), fs.constants.X_OK);
  }
  const untar = require(path.join(modules, 'npm/node_modules/libnpmdiff/lib/untar.js'));
  return untar({ item, prefix: 'pkg/' }).then(({ refs }) => {
    assert.equal(refs.get('pkg/bin.js').content, '#!/usr/bin/env node\n');
  });
});

test('node-gyp header selection, completion and error propagation work for file and stream inputs', needsTools, async t => {
  const root = scratch(t);
  for (const base of ['npm/node_modules', 'pnpm/dist/node_modules']) {
    const tar = require(path.join(modules, base, 'tar'));
    const source = fs.mkdtempSync(path.join(root, 'src-'));
    fs.writeFileSync(path.join(source, 'header.h'), 'header');
    fs.writeFileSync(path.join(source, 'skip.txt'), 'ignore');
    const input = await tar.c({ cwd: source, prefix: 'node/', gzip: true }, ['header.h', 'skip.txt']).concat();
    const file = path.join(source, 'headers.tgz');
    fs.writeFileSync(file, input);
    const devDir = path.join(source, 'gyp');
    cli(root, source, base + '/node-gyp/bin/node-gyp.js', 'install',
      '--target=' + process.versions.node, '--tarball=' + file, '--devdir=' + devDir);
    const installed = path.join(devDir, process.versions.node);
    assert.equal(fs.readFileSync(path.join(installed, 'header.h'), 'utf8'), 'header');
    assert.equal(fs.existsSync(path.join(installed, 'skip.txt')), false);

    const cwd = fs.mkdtempSync(path.join(root, 'out-'));
    const options = { cwd, strip: 1, filter: name => name.endsWith('.h') };
    await pipeline(Readable.from([input]), tar.extract(options));
    assert.deepEqual(fs.readdirSync(cwd), ['header.h']);
    assert.equal(fs.readFileSync(path.join(cwd, 'header.h'), 'utf8'), 'header');
    await assert.rejects(pipeline(Readable.from([input.subarray(0, 20)]), tar.extract(options)));

    // An HTTP response can deliver archive EOF before its final chunks.
    // The sink must not abort those writes or swallow transport failures.
    async function* delayedBody(fail) {
      yield input;
      await new Promise(resolve => setTimeout(resolve, 50));
      yield Buffer.alloc(1024);
      await new Promise(resolve => setTimeout(resolve, 50));
      if (fail) throw new Error('late transport failure');
      yield Buffer.alloc(1024);
    }
    const delayed = fs.mkdtempSync(path.join(root, 'delayed-'));
    const sink = tar.extract({ ...options, cwd: delayed });
    let ended = false;
    sink.once('end', () => { ended = true; });
    await pipeline(Readable.from(delayedBody(false)), sink);
    assert.ok(ended);
    assert.equal(fs.readFileSync(path.join(delayed, 'header.h'), 'utf8'), 'header');
    const interrupted = fs.mkdtempSync(path.join(root, 'interrupted-'));
    await assert.rejects(pipeline(Readable.from(delayedBody(true)),
      tar.extract({ ...options, cwd: interrupted })), /late transport failure/);
  }
});
