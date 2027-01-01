'use strict';

// Build-stage only. The Dockerfile verifies the upstream archive digest
// before extraction. Never touch project dependencies or unrelated globals.
const fs = require('node:fs');
const path = require('node:path');

const manifest = dir => JSON.parse(fs.readFileSync(path.join(dir, 'package.json'), 'utf8'));

function install(source, root) {
  const upstream = manifest(source);
  if (upstream.name !== 'tar' || upstream.version !== '8.2.1' ||
      upstream.main !== './dist/commonjs/index.min.js') {
    throw new Error('Unexpected node-tar distribution');
  }
  const modules = fs.realpathSync(root);
  for (const bundle of ['npm/node_modules/tar', 'pnpm/dist/node_modules/tar']) {
    const target = path.join(modules, bundle);
    if (!fs.existsSync(target)) continue;
    if (fs.realpathSync(target) !== target) throw new Error('Unexpected linked tar bundle');
    const pkg = manifest(target);
    const match = /^(\d+)\.(\d+)\.(\d+)$/.exec(pkg.version);
    if (pkg.name !== 'tar' || !match) throw new Error('Unexpected bundled tar metadata');
    const [, major, minor, patch] = match.map(Number);
    if (major > 8 || (major === 8 && (minor > 0 || patch >= 2))) continue;
    if (major !== 7 && major !== 8) throw new Error('Unsupported bundled tar major');

    const data = structuredClone(upstream);
    const staged = fs.mkdtempSync(path.join(path.dirname(target), '.tar-'));
    try {
      fs.cpSync(path.join(source, 'dist'), path.join(staged, 'dist'), { recursive: true });
      fs.copyFileSync(path.join(source, 'LICENSE.md'), path.join(staged, 'LICENSE.md'));
      if (major === 7) {
        fs.copyFileSync(path.join(__dirname, 'node_tar_compat.cjs'), path.join(staged, 'node_tar_compat.cjs'));
        data.main = data.exports['.'].require.default = './node_tar_compat.cjs';
      }
      fs.writeFileSync(path.join(staged, 'package.json'), JSON.stringify(data, null, 2) + '\n');
      // Global tools must remain usable by the unprivileged runtime even
      // when the build stage unpacked the verified archive with umask 077.
      for (const name of ['', ...fs.readdirSync(staged, { recursive: true })]) {
        const entry = path.join(staged, name);
        const stat = fs.lstatSync(entry);
        if (!stat.isDirectory() && !stat.isFile()) throw new Error('Unexpected tar package entry');
        fs.chmodSync(entry, stat.isDirectory() ? 0o755 : 0o644);
      }
      // The old bundle may be a read-only lower layer: renaming such a
      // directory can fail with EXDEV. Only the fully prepared replacement
      // is renamed; any failure discards the build layer.
      fs.rmSync(target, { recursive: true });
      fs.renameSync(staged, target);
      console.log(`Updated ${bundle}: ${pkg.version} -> ${upstream.version}`);
    } finally {
      fs.rmSync(staged, { recursive: true, force: true });
    }
  }
}

if (require.main === module) {
  const [, , source, root] = process.argv;
  if (!source || !root) throw new Error('Expected verified tar source and global Node modules directory');
  install(source, root);
}

module.exports = { install };
