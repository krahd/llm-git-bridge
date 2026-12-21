/** Execute a validated plan in a fresh browser context.
 *
 * The supervisor supplies the pinned Playwright browser and enrolled origin.
 * Its execution policy must separately constrain the browser process. The
 * Playwright routes here constrain application traffic, including redirects.
 */
export async function runVisualCheck(browser, origin, plan) {
  const local = new URL(origin);
  if (local.origin !== origin || local.protocol !== 'http:' ||
      local.hostname !== '127.0.0.1' || !local.port) {
    throw new Error('Browser worker requires one enrolled numeric loopback origin');
  }
  const context = await browser.newContext({
    acceptDownloads: false,
    serviceWorkers: 'block',
    viewport: {width: 1440, height: 900},
  });
  const captures = [];
  const errors = [];
  let totalBytes = 0;
  let blockedRequests = 0;
  let closing = false;
  const deadline = performance.now() + 115_000;
  const timeout = () => {
    const remaining = deadline - performance.now();
    if (remaining <= 0) throw new Error('Browser visual check exceeded its deadline');
    return Math.min(15_000, Math.ceil(remaining));
  };
  const recordError = message => {
    if (errors.length < 25) errors.push(message.slice(0, 512));
  };
  try {
    await context.route('**/*', async route => {
      try {
        const requestUrl = new URL(route.request().url());
        const block = () => {
          blockedRequests += 1;
          return route.abort('blockedbyclient');
        };
        if (closing || requestUrl.origin !== origin) return await block();
        const response = await route.fetch({maxRedirects: 0, maxRetries: 0, timeout: timeout()});
        try {
          const location = response.headers().location;
          if (response.status() >= 300 && response.status() < 400 && location &&
              new URL(location, requestUrl).origin !== origin) {
            return await block();
          }
          return await route.fulfill({response});
        } finally {
          await response.dispose();
        }
      } catch (error) {
        if (closing) return;
        recordError(String(error));
        try {
          await route.abort('failed');
        } catch (abortError) {
          if (!closing) recordError(String(abortError));
        }
      }
    });
    const wsOrigin = 'ws://' + local.host;
    await context.routeWebSocket('**/*', route => {
      if (new URL(route.url()).origin === wsOrigin) {
        route.connectToServer();
      } else {
        blockedRequests += 1;
        route.close();
      }
    });
    const page = await context.newPage();
    context.on('page', other => {
      if (other !== page) other.close().catch(() => {});
    });
    page.on('pageerror', error => recordError(error.message));
    page.on('console', message => {
      if (message.type() === 'error') recordError(message.text());
    });
    for (const step of plan.steps) {
      switch (step.kind) {
        case 'open': {
          const url = new URL(step.path, origin);
          if (url.origin !== origin) throw new Error('Navigation leaves the enrolled origin');
          const response = await page.goto(url.href, {waitUntil: 'load', timeout: timeout()});
          if (!response?.ok()) throw new Error('The enrolled application returned an error');
          break;
        }
        case 'click-role':
          await page.getByRole(step.role, {name: step.name, exact: true}).click({timeout: timeout()});
          break;
        case 'expect-visible':
          await page.getByRole(step.role, {name: step.name, exact: true})
            .waitFor({state: 'visible', timeout: timeout()});
          break;
        case 'press-key':
          await page.locator('body').press(step.key, {timeout: timeout()});
          break;
        case 'capture': {
          const png = await page.screenshot({timeout: timeout()});
          totalBytes += png.byteLength;
          if (totalBytes > 16 * 1024 * 1024) throw new Error('Browser capture budget exceeded');
          captures.push(png);
          break;
        }
        default:
          throw new Error('Unknown prepared browser action');
      }
      if (new URL(page.url()).origin !== origin) throw new Error('Application left the enrolled origin');
    }
    return {captures, errors, blockedRequests};
  } finally {
    closing = true;
    await context.close();
  }
}


// Artifact publication is a separate local-supervisor action, not mailbox authority.
// The supervisor must first create and pin an empty private output directory
// inside its independently approved artifact root and contain the browser.
import { createHash } from 'node:crypto';
import { constants as fsConstants } from 'node:fs';
import { lstat, open, readdir, realpath, unlink } from 'node:fs/promises';
import { isAbsolute, join } from 'node:path';

const _pngMagic = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
const _captureLimit = 16 * 1024 * 1024;
const _sha256 = data => createHash('sha256').update(data).digest('hex');

function _captureMetadata(value) {
  if (!(value instanceof Uint8Array) || value.byteLength < 33 ||
      value.byteLength > _captureLimit) {
    throw new Error('Invalid bounded browser capture');
  }
  const png = Buffer.from(value);
  if (!png.subarray(0, 8).equals(_pngMagic) || png.readUInt32BE(8) !== 13 ||
      png.toString('ascii', 12, 16) !== 'IHDR') {
    throw new Error('Browser capture does not have a PNG IHDR');
  }
  const width = png.readUInt32BE(16);
  const height = png.readUInt32BE(20);
  if (width < 1 || height < 1 || width > 8192 || height > 8192) {
    throw new Error('Browser screenshot dimensions are invalid');
  }
  return { bytes: png, width, height, sha256: _sha256(png) };
}

/**
 * Publish completed Playwright evidence with a final fsynced receipt.
 * Directory is a local supervisor supplied absolute, canonical, empty,
 * owner-private directory. Never take it from a mailbox request or webpage.
 * The digest receipt contains no local paths or console-message contents.
 * Browser process/network containment and local directory ancestry remain
 * separate obligations of the independently authorised supervisor.
 */
export async function publishVisualEvidence(directory, evidence) {
  if (typeof directory !== 'string' || !isAbsolute(directory) ||
      await realpath(directory) !== directory) {
    throw new Error('Canonical absolute browser artifact directory required');
  }
  const initial = await lstat(directory);
  if (!initial.isDirectory() || initial.isSymbolicLink() ||
      initial.uid !== process.getuid() || (initial.mode & 0o077) !== 0 ||
      (await readdir(directory)).length !== 0) {
    throw new Error('Browser artifact directory must be empty and owner-private');
  }
  if (!evidence || !Array.isArray(evidence.captures) ||
      evidence.captures.length < 1 || evidence.captures.length > 6 ||
      !Array.isArray(evidence.errors) || evidence.errors.length > 25 ||
      !evidence.errors.every(x => typeof x === 'string' && x.length <= 512) ||
      !Number.isSafeInteger(evidence.blockedRequests) || evidence.blockedRequests < 0) {
    throw new Error('Invalid bounded browser visual evidence');
  }
  // Validate everything before the first write. The screenshot header check
  // is not a PNG decoder; the producing Playwright context owns image validity.
  const captures = evidence.captures.map(_captureMetadata);
  if (captures.reduce((sum, item) => sum + item.bytes.length, 0) > _captureLimit) {
    throw new Error('Browser capture aggregate exceeds approved budget');
  }
  const diagnostics = Buffer.from(JSON.stringify({
    errors: evidence.errors, blocked_requests: evidence.blockedRequests,
  }) + '\n', 'utf8');
  if (diagnostics.length > 16 * 1024) {
    throw new Error('Browser diagnostics exceed approved budget');
  }

  const created = [];
  async function writeVerified(name, bytes) {
    const path = join(directory, name);
    const flags = fsConstants.O_WRONLY | fsConstants.O_CREAT |
                  fsConstants.O_EXCL | fsConstants.O_NOFOLLOW;
    const handle = await open(path, flags, 0o600);
    created.push(path);
    try {
      await handle.writeFile(bytes);
      await handle.sync();
    } finally {
      await handle.close();
    }
    // Reopen without following links; readFile(path) could otherwise follow a
    // substituted symlink between a path check and the digest verification.
    const verified = await open(path, fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW);
    try {
      const st = await verified.stat();
      const named = await lstat(path);
      const content = await verified.readFile();
      const end = await verified.stat();
      if (!st.isFile() || st.nlink !== 1 || st.uid !== process.getuid() ||
          (st.mode & 0o077) !== 0 || st.size !== bytes.length ||
          named.dev !== st.dev || named.ino !== st.ino ||
          end.dev !== st.dev || end.ino !== st.ino ||
          end.size !== st.size || end.mtimeMs !== st.mtimeMs ||
          _sha256(content) !== _sha256(bytes)) {
        throw new Error('Browser artifact write could not be verified');
      }
    } finally {
      await verified.close();
    }
  }

  try {
    const entries = [];
    for (const [index, capture] of captures.entries()) {
      const name = 'capture-' + String(index + 1).padStart(2, '0') + '.png';
      await writeVerified(name, capture.bytes);
      entries.push({name, bytes: capture.bytes.length, sha256: capture.sha256,
                    width: capture.width, height: capture.height});
    }
    await writeVerified('diagnostics.json', diagnostics);
    const receipt = {
      schema: 1, kind: 'browser_visual_evidence', captures: entries,
      diagnostics: {name: 'diagnostics.json', bytes: diagnostics.length,
                    sha256: _sha256(diagnostics), error_count: evidence.errors.length,
                    blocked_requests: evidence.blockedRequests},
    };
    const raw = Buffer.from(JSON.stringify(receipt) + '\n', 'utf8');
    const current = await lstat(directory);
    if (!current.isDirectory() || current.dev !== initial.dev ||
        current.ino !== initial.ino || current.uid !== initial.uid ||
        (current.mode & 0o077) !== 0) {
      throw new Error('Browser artifact directory changed before commit');
    }
    // This is the terminal receipt, written last. There is no claimed success
    // until the directory and its immutable artifact digests are sync'd.
    await writeVerified('receipt.json', raw);
    const dirHandle = await open(directory, fsConstants.O_RDONLY |
      fsConstants.O_DIRECTORY | fsConstants.O_NOFOLLOW);
    try { await dirHandle.sync(); } finally { await dirHandle.close(); }
    return {...receipt, receipt_sha256: _sha256(raw)};
  } catch (error) {
    // Only unlink files exclusively created by this call. Never erase a
    // pre-existing directory, another operator's artifact or journal state.
    for (const path of created.reverse()) {
      try { await unlink(path); } catch { /* retain uncertain file */ }
    }
    throw error;
  }
}

/** Run the pinned Playwright operation, then persist its local evidence. */
export async function runVisualCheckToArtifacts(browser, origin, plan, directory) {
  return publishVisualEvidence(directory, await runVisualCheck(browser, origin, plan));
}
