import * as fs from 'fs';
import * as path from 'path';

import { expect, test } from '@jupyterlab/galata';

import {
  fetchStatus,
  openPanelTab,
  panelId,
  waitForApplication
} from './shared';

/**
 * Installing or uninstalling an assistant CLI while JupyterLab runs adds or
 * drops that assistant's panel at once, with no page reload and no Refresh
 * command (ACC-PROV-267-INSTALL-WATCH). The server watches every PATH
 * directory with inotify and pushes a freshly probed roster as the `refresh`
 * message the events socket already carries.
 *
 * Gemini is the provider the fixture leaves without a stub binary - see the
 * STUBBED split in `jupyter_server_test_config.py` and `ABSENT` in
 * `shared.ts` - so writing one here cannot disturb another spec's roster. The
 * page marker proves no navigation happened: a reload would drop it.
 */
test.use({ autoGoto: false, waitForApplication });

const STUB_DIR = path.join(String(process.env.JLAB_TEST_SCRATCH), 'bin');
const GEMINI_STUB = path.join(STUB_DIR, 'gemini');
const GEMINI_TAB = `.lm-TabBar-tab[data-id="${panelId('gemini')}"]`;
const GEMINI_PANEL = `#${panelId('gemini')}`;
const REFRESH = '/jupyterlab-ai-code-assistants-extension/refresh';

/** A create or delete costs the debounce, one probe and the push; the
 * suite's dock budget is 30 s. */
const WATCH_TIMEOUT = 30000;

const MARKER = 'install-watch-marker';

const shotPath = (name: string): string =>
  path.join(test.info().project.outputDir, 'screenshots', `${name}.png`);

/**
 * Wait until the page's events socket is registered on the server. The
 * refresh route answers how many windows its push reached, so a count of one
 * says this page is listening; without it the install below could race the
 * socket's opening and the push would reach nobody. This refresh runs BEFORE
 * the stub is written, so it cannot be what docks the panel.
 */
async function waitForEventsSocket(page: any): Promise<void> {
  await expect
    .poll(
      async () => {
        const response = await page.request.post(REFRESH);
        return response.ok() ? (await response.json()).windows : 0;
      },
      { timeout: WATCH_TIMEOUT }
    )
    .toBeGreaterThan(0);
}

const geminiAvailable = async (page: any): Promise<boolean> => {
  const status = await fetchStatus(page);
  return (
    status.providers.find(provider => provider.id === 'gemini')?.available ===
    true
  );
};

test('installing the Gemini binary docks its panel and removing it drops the panel, with no reload', async ({
  page
}) => {
  await page.goto();
  await waitForEventsSocket(page);

  // The fixture's split, asserted rather than assumed: gemini is the one
  // provider with no binary on PATH, and no other spec writes this stub.
  expect(fs.existsSync(GEMINI_STUB)).toBe(false);
  expect(await geminiAvailable(page)).toBe(false);

  // A marker on the live window: it survives the whole test only if the page
  // never navigates, which is what "no page reload" means.
  await page.evaluate(marker => {
    (window as unknown as Record<string, unknown>).__installWatchMarker =
      marker;
  }, MARKER);

  await expect(page.locator(GEMINI_TAB)).toHaveCount(0);
  await page.screenshot({ path: shotPath('install-watch-before') });

  try {
    // A two-line stub: `which` only needs an executable file, and nothing in
    // this test launches it.
    fs.writeFileSync(GEMINI_STUB, '#!/bin/sh\necho "stub $0 running"\n', {
      mode: 0o755
    });

    // No reload and no Refresh click: the watcher's push is the only trigger.
    await expect(page.locator(GEMINI_TAB)).toHaveCount(1, {
      timeout: WATCH_TIMEOUT
    });
    await openPanelTab(page, 'gemini');
    await expect(page.locator(GEMINI_PANEL)).toBeVisible();
    expect(
      await page.evaluate(
        () =>
          (window as unknown as Record<string, unknown>).__installWatchMarker
      )
    ).toBe(MARKER);
    await expect
      .poll(() => geminiAvailable(page), { timeout: WATCH_TIMEOUT })
      .toBe(true);
    await page.screenshot({ path: shotPath('install-watch-after-install') });

    fs.unlinkSync(GEMINI_STUB);
    await expect(page.locator(GEMINI_TAB)).toHaveCount(0, {
      timeout: WATCH_TIMEOUT
    });
    expect(
      await page.evaluate(
        () =>
          (window as unknown as Record<string, unknown>).__installWatchMarker
      )
    ).toBe(MARKER);
    await expect
      .poll(() => geminiAvailable(page), { timeout: WATCH_TIMEOUT })
      .toBe(false);
    await page.screenshot({ path: shotPath('install-watch-after-uninstall') });
  } finally {
    // The directory was bare when the test began: leave it bare.
    fs.rmSync(GEMINI_STUB, { force: true });
  }
});
