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
// next to the lockfile. packages.json, written to the output folder, lists the
// verified tarballs for upload-tarballs.py.
// Uses `npm pack`, so it respects your npm proxy, registry and cert settings.
// Every tarball is checked against the lockfile's integrity value and package
// name. Safe to re-run: files already downloaded are checked and skipped.
// npm-bundle.INCOMPLETE stays in the output folder until a run succeeds.
//
// To change the target, edit TARGET below.

const { execSync } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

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

function fail(message, details = []) {
  console.error([message, ...details.map(line => `  ${line}`)].join('\n'));
  process.exit(1);
}

function parseJson(text) {
  return JSON.parse(text.replace(/^\uFEFF/, '')); // tolerate a byte order mark
}

// "sha512-abc sha1-def" -> Map { sha512 => Set { abc }, sha1 => Set { def } }
function parseIntegrity(text) {
  const hashes = new Map();
  for (const token of String(text || '').split(/\s+/)) {
    const match = /^(sha512|sha384|sha256|sha1)-([A-Za-z0-9+/=]+)/.exec(token);
    if (!match) continue;
    if (!hashes.has(match[1])) hashes.set(match[1], new Set());
    hashes.get(match[1]).add(match[2]);
  }
  return hashes;
}

function integrityMatches(data, hashes) {
  // Like npm, only the strongest algorithm present counts.
  const algorithm = ['sha512', 'sha384', 'sha256', 'sha1'].find(name => hashes.has(name));
  return !algorithm ||
    hashes.get(algorithm).has(crypto.createHash(algorithm).update(data).digest('base64'));
}

// Reads <folder>/package.json from a .tgz. The folder is usually "package",
// but some packages (such as @types/*) use another name.
function readManifest(data) {
  const tar = zlib.gunzipSync(data);
  const text = (start, length) => tar.toString('utf8', start, start + length).split('\0')[0];
  for (let at = 0; at + 512 <= tar.length && tar[at] !== 0;) {
    const size = parseInt(text(at + 124, 12).trim() || '0', 8);
    const prefix = text(at + 257, 5) === 'ustar' ? text(at + 345, 155) : '';
    const name = (prefix ? `${prefix}/` : '') + text(at, 100);
    const isFile = tar[at + 156] === 0 || tar[at + 156] === 48; // "0"
    if (isFile && /^(\.\/)?[^/]+\/package\.json$/.test(name)) return parseJson(text(at + 512, size));
    if (!(size >= 0)) break;
    at += 512 + Math.ceil(size / 512) * 512;
  }
  throw new Error('no package.json found');
}

// Throws if the file is damaged or is not the locked package. Otherwise returns
// its packages.json record.
function verify(file, item) {
  const data = fs.readFileSync(file);
  if (!item.integrity.every(hashes => integrityMatches(data, hashes))) {
    throw new Error('does not match the integrity value in the lockfile');
  }
  let manifest;
  try {
    manifest = readManifest(data);
  } catch (error) {
    throw new Error(`is not a readable package (${error.message})`);
  }
  // Registries drop a leading "v" and "+build" from versions; tarballs may not.
  const plain = version => String(version).trim().replace(/^[v=]+/, '').replace(/\+.*$/, '');
  if (manifest.name !== item.name || plain(manifest.version) !== plain(item.version)) {
    throw new Error(`contains ${manifest.name}@${manifest.version}`);
  }
  return {
    name: manifest.name,
    version: manifest.version,
    tarball: item.file,
    integrity: `sha512-${crypto.createHash('sha512').update(data).digest('base64')}`,
  };
}

const lock = parseJson(fs.readFileSync(lockPath, 'utf8'));
if (!lock.packages) {
  console.error('This lockfile has no "packages" section. Regenerate it with npm 7 or newer.');
  process.exit(1);
}

const specs = new Map(); // spec -> { spec, name, version, integrity, npmFile, file }
const skipped = new Set();
const unsupported = new Set();
const conflicts = new Set();
for (const [key, pkg] of Object.entries(lock.packages)) {
  if (!key.includes('node_modules/') || pkg.link || !pkg.version) continue; // root, workspaces, links
  if (pkg.inBundle && !pkg.resolved) continue; // shipped inside its parent's tarball
  const name = pkg.name ||
    key.slice(key.lastIndexOf('node_modules/') + 'node_modules/'.length);
  const spec = `${name}@${pkg.version}`;
  if (!fitsTarget(name, pkg)) { skipped.add(spec); continue; }
  // Git/file deps aren't on the registry. Lockfiles may omit "resolved" for ones that are.
  if (pkg.resolved && !/^https?:/.test(pkg.resolved)) { unsupported.add(spec); continue; }
  if (!specs.has(spec)) {
    const npmFile = `${name.replace(/^@/, '').replace('/', '-')}-${pkg.version}.tgz`;
    specs.set(spec, { spec, name, version: pkg.version, integrity: [], npmFile, file: npmFile });
  }
  const { integrity } = specs.get(spec);
  const hashes = parseIntegrity(pkg.integrity);
  for (const other of integrity) {
    for (const [algorithm, values] of hashes) {
      if (other.has(algorithm) && ![...values].some(value => other.get(algorithm).has(value))) conflicts.add(spec);
    }
  }
  integrity.push(hashes);
}
if (conflicts.size) fail('The lockfile has conflicting integrity values for:', [...conflicts]);

// npm gives @a/b and a-b the same file name, and some disks ignore case. Keep
// npm's name for one of them (the unscoped one) and add a suffix to the others.
const taken = new Set();
for (const item of [...specs.values()].sort((a, b) =>
  a.name.startsWith('@') - b.name.startsWith('@') || (a.spec < b.spec ? -1 : 1))) {
  if (taken.has(item.npmFile.toLowerCase())) {
    const suffix = crypto.createHash('sha256').update(item.spec).digest('hex').slice(0, 8);
    item.file = item.npmFile.replace(/\.tgz$/, `-${suffix}.tgz`);
  }
  taken.add(item.file.toLowerCase());
}

fs.mkdirSync(out, { recursive: true });
const incomplete = path.join(out, 'npm-bundle.INCOMPLETE');
fs.writeFileSync(incomplete, 'Download not finished. Run download-tarballs.js again.\n');

fs.writeFileSync(path.join(listDir, 'package-list.txt'), [...specs.keys()].sort().join('\n') + '\n');
fs.writeFileSync(path.join(listDir, 'skipped-list.txt'), [
  ...skipped,
  ...[...unsupported].map(spec => `${spec} (git or file dependency)`),
].sort().join('\n') + '\n');

const verified = new Map(); // spec -> packages.json record
let todo = [];
for (const item of specs.values()) {
  const file = path.join(out, item.file);
  if (fs.existsSync(file)) {
    try {
      verified.set(item.spec, verify(file, item));
      continue;
    } catch (error) {
      console.log(`Downloading ${item.file} again: it ${error.message}`);
    }
  }
  todo.push(item);
}
console.log(`Lockfile: ${lockPath}`);
console.log(`Output:   ${out}`);
console.log(`Target:   ${TARGET.os} ${TARGET.cpu} ${TARGET.libc}`);
console.log(`${specs.size} packages to mirror (${skipped.size} other-platform packages skipped), ${todo.length} still to download.`);

const BATCH = 40;
const total = todo.length;
const partial = path.join(out, '.partial'); // npm writes here; only verified files are moved out
const failures = [];
for (let done = 0; todo.length;) {
  // Two packages with the same npm file name must not share a batch.
  const batch = [];
  const later = [];
  const names = new Set();
  for (const item of todo) {
    const name = item.npmFile.toLowerCase();
    if (batch.length < BATCH && !names.has(name)) {
      names.add(name);
      batch.push(item);
    } else {
      later.push(item);
    }
  }
  todo = later;
  console.log(`Downloading ${done + 1}-${done + batch.length} of ${total}...`);
  done += batch.length;
  fs.rmSync(partial, { recursive: true, force: true });
  fs.mkdirSync(partial);
  execSync(
    `npm pack ${batch.map(item => `"${item.spec}"`).join(' ')} --pack-destination "${partial}" --silent`,
    { stdio: 'inherit' }
  );
  for (const item of batch) {
    const file = path.join(partial, item.npmFile);
    try {
      if (!fs.existsSync(file)) throw new Error('was not created by npm pack');
      verified.set(item.spec, verify(file, item));
      fs.renameSync(file, path.join(out, item.file));
    } catch (error) {
      failures.push(`${item.spec}: tarball ${error.message}`);
    }
  }
}
fs.rmSync(partial, { recursive: true, force: true });
if (failures.length) fail('These packages failed verification and were not saved:', failures);

fs.writeFileSync(path.join(out, 'packages.json'),
  JSON.stringify([...specs.keys()].sort().map(spec => verified.get(spec)), null, 2) + '\n');
fs.rmSync(incomplete);

if (unsupported.size) {
  console.warn('WARNING: git and file dependencies are not on the registry and were not downloaded:');
  for (const spec of [...unsupported].sort()) console.warn(`  ${spec}`);
}
console.log(`Done. Tarballs are in ${out}`);
