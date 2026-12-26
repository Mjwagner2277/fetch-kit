// download-tarballs.js
// Usage:
//   node download-tarballs.js [--lock <path>] [--out <dir>]
//
//   --lock  package-lock.json to read, or the folder containing it
//           (default: ./package-lock.json)
//   --out   folder to save the .tgz files in (default: ./tarballs)
//
// Example:
//   node download-tarballs.js --lock C:\npm-mirror\package-lock.json --out D:\npm-tarballs
//
// Downloads every package version in the lockfile that can install on the
// target platform (default: Linux x64 glibc) as .tgz files for upload to
// Artifactory. Packages built only for other platforms (win32, darwin, arm64,
// musl...) are skipped. package-list.txt and skipped-list.txt are written
// next to the lockfile.
// Uses `npm pack`, so it respects your npm proxy, registry and cert settings.
// Safe to re-run: files already downloaded are skipped.
//
// To change the target, edit TARGET below.

const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');

function getArg(flag, fallback) {
  const args = process.argv.slice(2);
  const i = args.indexOf(flag);
  if (i === -1) return fallback;
  if (!args[i + 1] || args[i + 1].startsWith('--')) {
    console.error(`Missing value after ${flag}`);
    process.exit(1);
  }
  return args[i + 1];
}

let lockPath = path.resolve(getArg('--lock', 'package-lock.json'));
if (fs.existsSync(lockPath) && fs.statSync(lockPath).isDirectory()) {
  lockPath = path.join(lockPath, 'package-lock.json');
}
if (!fs.existsSync(lockPath)) {
  console.error(`Lockfile not found: ${lockPath}`);
  process.exit(1);
}
const out = path.resolve(getArg('--out', 'tarballs'));
const listDir = path.dirname(lockPath);

const TARGET = { os: 'linux', cpu: 'x64', libc: 'glibc' };

// Same rules npm uses for "os"/"cpu"/"libc" fields: "!x" excludes x;
// if any positive entries exist, the target must be one of them.
function allowed(list, value) {
  if (!list) return true;
  const arr = Array.isArray(list) ? list : [list];
  if (arr.includes('!' + value)) return false;
  const positives = arr.filter(v => !v.startsWith('!'));
  return positives.length === 0 || positives.includes(value) || positives.includes('any');
}

function fitsTarget(name, pkg) {
  if (!allowed(pkg.os, TARGET.os)) return false;
  if (!allowed(pkg.cpu, TARGET.cpu)) return false;
  if (pkg.libc) return allowed(pkg.libc, TARGET.libc);
  // Older lockfiles may not record libc; fall back to the package name.
  if (TARGET.libc === 'glibc' && /musl/i.test(name)) return false;
  return true;
}

const lock = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
if (!lock.packages) {
  console.error('This lockfile has no "packages" section. Regenerate it with npm 7 or newer.');
  process.exit(1);
}

fs.mkdirSync(out, { recursive: true });

const specs = new Map(); // spec -> expected tarball file name
const skipped = new Set();
for (const [key, pkg] of Object.entries(lock.packages)) {
  if (!key || pkg.link || !pkg.version || !pkg.resolved) continue; // root, links, bundled deps
  if (!/^https?:/.test(pkg.resolved)) continue; // git/file deps aren't on the registry
  const name = pkg.name ||
    key.slice(key.lastIndexOf('node_modules/') + 'node_modules/'.length);
  const spec = `${name}@${pkg.version}`;
  if (!fitsTarget(name, pkg)) { skipped.add(spec); continue; }
  const file = `${name.replace(/^@/, '').replace('/', '-')}-${pkg.version}.tgz`;
  specs.set(spec, file);
}

fs.writeFileSync(path.join(listDir, 'package-list.txt'), [...specs.keys()].sort().join('\n') + '\n');
fs.writeFileSync(path.join(listDir, 'skipped-list.txt'), [...skipped].sort().join('\n') + '\n');

const todo = [...specs].filter(([, file]) => !fs.existsSync(path.join(out, file)))
  .map(([spec]) => spec);
console.log(`Lockfile: ${lockPath}`);
console.log(`Output:   ${out}`);
console.log(`Target:   ${TARGET.os} ${TARGET.cpu} ${TARGET.libc}`);
console.log(`${specs.size} packages to mirror (${skipped.size} other-platform packages skipped), ${todo.length} still to download.`);

const BATCH = 40;
for (let i = 0; i < todo.length; i += BATCH) {
  const batch = todo.slice(i, i + BATCH);
  console.log(`Downloading ${i + 1}-${i + batch.length} of ${todo.length}...`);
  execSync(
    `npm pack ${batch.map(s => `"${s}"`).join(' ')} --pack-destination "${out}" --silent`,
    { stdio: 'inherit' }
  );
}

console.log(`Done. Tarballs are in ${out}`);

