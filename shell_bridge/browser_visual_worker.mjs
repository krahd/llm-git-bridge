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
