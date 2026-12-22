import { afterEach, test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, chmod, lstat, realpath, readdir, readFile, symlink, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createHash } from 'node:crypto';
import { publishVisualEvidence } from '../browser_visual_worker.mjs';

const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y94d1kAAAAASUVORK5CYII=', 'base64');
const sha = data => createHash('sha256').update(data).digest('hex');
const roots = [];
async function root() {
  const outer = await mkdtemp(join(tmpdir(), 'browser-evidence-'));
  roots.push(outer);
  await chmod(outer, 0o700);
  return realpath(outer);
}
afterEach(async () => {
  for (const dir of roots.splice(0)) await rm(dir, {recursive: true, force: true});
});
const sample = () => ({
  captures: [png, png], errors: ['console error, retained locally'], blockedRequests: 1,
});

test('publishes exact capture digests and terminal receipt without leaking console text', async () => {
  const dir = await root();
  const out = await publishVisualEvidence(dir, sample());
  assert.equal(out.kind, 'browser_visual_evidence');
  assert.equal(out.captures.length, 2);
  assert.equal(out.captures[0].sha256, sha(png));
  assert.equal(out.captures[0].width, 1);
  assert.deepEqual((await readdir(dir)).sort(),
    ['capture-01.png', 'capture-02.png', 'diagnostics.json', 'receipt.json']);
  const raw = await readFile(join(dir, 'receipt.json'));
  assert.equal(sha(raw), out.receipt_sha256);
  const {receipt_sha256, ...receipt} = out;
  assert.deepEqual(JSON.parse(raw), receipt);
  assert.equal((await readFile(join(dir, 'capture-01.png'))).equals(png), true);
  assert.equal((await lstat(join(dir, 'receipt.json'))).mode & 0o077, 0);
  assert.doesNotMatch(raw.toString('utf8'), /console error|browser-evidence/);
  assert.match(await readFile(join(dir, 'diagnostics.json'), 'utf8'), /console error/);
});

test('rejects unsuitable output directories without modifying them', async () => {
  const dir = await root();
  await writeFile(join(dir, 'existing.txt'), 'preserve');
  await assert.rejects(publishVisualEvidence(dir, sample()), /empty and owner-private/);
  assert.deepEqual(await readdir(dir), ['existing.txt']);
  const linked = join(await root(), 'linked');
  await symlink(dir, linked);
  await assert.rejects(publishVisualEvidence(linked, sample()), /Canonical absolute/);
  const exposed = await root();
  await chmod(exposed, 0o755);
  await assert.rejects(publishVisualEvidence(exposed, sample()), /empty and owner-private/);
});

test('fails closed on malformed images, excessive captures and diagnostics', async () => {
  const dir = await root();
  const bad = [
    {...sample(), captures: [Buffer.from('not a PNG')]},
    {...sample(), captures: []},
    {...sample(), captures: Array(7).fill(png)},
    {...sample(), errors: [0]},
    {...sample(), errors: ['x'.repeat(513)]},
    {...sample(), blockedRequests: -1},
    {...sample(), captures: [Buffer.alloc(16 * 1024 * 1024 + 1)]},
  ];
  for (const input of bad) {
    await assert.rejects(publishVisualEvidence(dir, input));
    assert.deepEqual(await readdir(dir), []);
  }
});

test('cannot replace terminal receipt or reuse a nonempty evidence directory', async () => {
  const dir = await root();
  const first = await publishVisualEvidence(dir, sample());
  const before = await readFile(join(dir, 'receipt.json'));
  await assert.rejects(publishVisualEvidence(dir, sample()), /empty and owner-private/);
  assert.deepEqual(await readFile(join(dir, 'receipt.json')), before);
  assert.equal(first.receipt_sha256, sha(before));
});
