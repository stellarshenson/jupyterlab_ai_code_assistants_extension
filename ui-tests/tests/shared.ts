/**
 * Shared fixtures for the Galata suite.
 *
 * The provider split mirrors `jupyter_server_test_config.py`: six assistants
 * have a stub binary on PATH, one deliberately has none. Specs assert against
 * these constants AND cross-check them against the server's own status
 * roster, so a change to the server config that the specs did not follow
 * fails loudly instead of quietly weakening an assertion.
 */

import * as path from 'path';

import { expect, galata, test } from '@jupyterlab/galata';

/** Providers whose stub binary is on PATH, so a panel is expected. In the
 * server's roster order, which is alphabetical by id. */
export const AVAILABLE = [
  'antigravity',
  'claude',
  'codex',
  'copilot',
  'deepseek',
  'kimi'
];

/** Providers with no binary on PATH, so no panel is expected. */
export const ABSENT = ['gemini'];

export const PLUGIN_ID =
  '@stellarshenson/jupyterlab-ai-code-assistants-extension:plugin';

export const STATUS_URL = '/jupyterlab-ai-code-assistants-extension/status';

/** Widget id of one provider's panel - also its sidebar tab id. */
export const panelId = (providerId: string): string =>
  `jupyterlab-ai-code-assistants-${providerId}`;

/** The left-sidebar tab that docks with one provider's panel. */
const tabSelector = (providerId: string): string =>
  `.lm-TabBar-tab[data-id="${panelId(providerId)}"]`;

/** How long a panel is given to dock. Generous: the first reconcile waits on
 * the server's status probe, which shells out to `which` per provider. */
const DOCK_TIMEOUT = 30000;

/**
 * Build-agnostic readiness check that also waits for this extension's panels.
 *
 * Galata's default `waitForApplication` calls `isInSimpleMode()`, which waits
 * on the status-bar single-document-mode toggle (`getByRole('switch', { name:
 * 'Simple' })`). Some JupyterLab builds do not render that toggle, so the
 * default check hangs and every test times out at `page.goto()`. Wait on the
 * splash teardown plus the lab shell instead - present in every build - so the
 * suite is robust to the toggle's absence.
 *
 * Neither check knows anything about panels, and the shell is up well before
 * the extension has docked any: activation fetches the provider status and
 * only then reconciles. Every spec that follows was therefore racing the dock
 * (DEF-48) - `openTab` threw when it lost, and a "no panel for this provider"
 * assertion PASSED when it lost, which is the worse half. Waiting for the
 * server's own roster to be on screen removes both.
 *
 * The expected set is the providers the server reports as available, i.e. with
 * a binary on PATH - the server-side half of the dock condition. The frontend
 * half is the per-provider `enabled` setting, which is true by default and so
 * holds for every provider on a freshly loaded page.
 */
export const waitForApplication = async (
  { baseURL }: { baseURL?: string },
  use: (ready: (page: any) => Promise<void>) => Promise<void>
): Promise<void> => {
  void baseURL;
  const waitIsReady = async (page: any): Promise<void> => {
    // Galata answers GET /api/terminals from a map of the terminals THIS page
    // created through the API, so a pty the extension's launch route creates
    // server-side is missing from the list JupyterLab's `terminal:open` reads.
    // It then starts a default shell under the same name, which the server
    // lets overwrite the launched entry - every launch spec was exercising a
    // plain login shell instead of the assistant (DEF-GUARD-230). The route
    // mock goes, and the page reads the server's own list.
    await page.unroute(galata.Routes.terminals);
    await page.locator('#jupyterlab-splash').waitFor({ state: 'detached' });
    await page.locator('.jp-LabShell').first().waitFor({ state: 'visible' });
    const status = await fetchStatus(page);
    for (const provider of status.providers.filter(p => p.available)) {
      await page
        .locator(tabSelector(provider.id))
        .waitFor({ state: 'attached', timeout: DOCK_TIMEOUT });
    }
    // JupyterLab adds its default Launcher only after the file browser's
    // first listing and activates it a frame later. Added after a spec has
    // begun, it takes the focus from what the spec acts on, and added while
    // a dialog is up it is never made current (DEF-GUARD-411-LAUNCHER-WAIT).
    // Wait until the main area has a current widget: the default Launcher on
    // a fresh page, a new default Launcher after a reload.
    await page.waitForFunction(
      () => (window as any).jupyterapp.shell.currentWidget !== null,
      undefined,
      { timeout: DOCK_TIMEOUT }
    );
  };
  await use(waitIsReady);
};

/**
 * Open one provider's sidebar tab and wait until its panel is on screen.
 *
 * Galata's `sidebar.openTab` reads the tab count ONCE - `Locator.count()` is a
 * single shot with no retry - and throws "Unable to find the tab" if the tab
 * is not there yet. Panels dock asynchronously, so that read races the
 * extension (DEF-48). Wait for the tab to attach before handing over, and for
 * the panel body afterwards, so a spec's first assertion is never made against
 * a panel that is still arriving.
 */
export async function openPanelTab(
  page: any,
  providerId: string
): Promise<void> {
  const id = panelId(providerId);
  await page
    .locator(tabSelector(providerId))
    .waitFor({ state: 'attached', timeout: DOCK_TIMEOUT });
  await page.sidebar.openTab(id);
  await page.locator(`#${id}`).waitFor({
    state: 'visible',
    timeout: DOCK_TIMEOUT
  });
}

/** Save one of this extension's settings through the settings registry. */
export async function saveSetting(
  page: any,
  key: string,
  value: unknown
): Promise<void> {
  await page.evaluate(
    async (args: { pluginId: string; key: string; value: unknown }) => {
      const registry = await (window as any).galata.getPlugin(
        '@jupyterlab/apputils-extension:settings'
      );
      await registry.set(args.pluginId, args.key, args.value);
    },
    { pluginId: PLUGIN_ID, key, value }
  );
}

/**
 * Turn one provider on or off the way a user does - through the settings
 * registry - so the extension's own `settings.changed` path is what docks or
 * undocks the panel, not a reload.
 */
export async function setProviderEnabled(
  page: any,
  providerId: string,
  enabled: boolean
): Promise<void> {
  await saveSetting(page, `providers.${providerId}.enabled`, enabled);
}

/** The server's provider roster: which assistants it knows and which of their
 * binaries it can see. */
export async function fetchStatus(page: any): Promise<{
  root_dir: string;
  providers: Array<{
    id: string;
    label: string;
    enabled: boolean;
    cli_path: string | null;
    available: boolean;
  }>;
}> {
  const response = await page.request.get(STATUS_URL);
  if (!response.ok()) {
    throw new Error(`status probe failed: ${response.status()}`);
  }
  return response.json();
}

/** How many terminals the server is running. */
export async function terminalCount(page: any): Promise<number> {
  const running = (await (
    await page.request.get('/api/terminals')
  ).json()) as unknown[];
  return running.length;
}

/** Shut down every terminal the server holds. The suite shares one server and
 * its seeded conversations, and a launch answers a terminal already on the
 * conversation (DEF-SERV-388-CLOSED-TAB), so a spec that counts the terminals
 * a click starts begins each test with none. */
export async function shutdownTerminals(page: any): Promise<void> {
  const running = (await (
    await page.request.get('/api/terminals')
  ).json()) as Array<{ name: string }>;
  for (const { name } of running) {
    await page.request.delete(`/api/terminals/${name}`);
  }
}

/** Screenshots land beside the run's other artefacts, in the port-keyed
 * `test-results/<port>` the config already owns and sweeps. */
export const shotPath = (name: string): string =>
  path.join(test.info().project.outputDir, 'screenshots', `${name}.png`);

/** The terminal name of the current main-area widget, or null when the
 * current widget is not a terminal. */
export async function currentTerminalName(page: any): Promise<string | null> {
  return page.evaluate(() => {
    const widget: any = (window as any).jupyterapp.shell.currentWidget;
    if (!widget || !widget.node.querySelector('.jp-Terminal')) {
      return null;
    }
    return widget.content?.session?.name ?? null;
  });
}

/**
 * Empty the main area and hand back the Launcher JupyterLab opens in its
 * place.
 *
 * Deliberately not `launcher:create`: the launcher-extension re-runs that
 * command itself whenever the main area empties, so disposing everything
 * yields exactly one Launcher, and it is the application's own - with the file
 * browser's path as its `cwd`, which is the value a tile click carries.
 */
export async function resetToLauncher(page: any): Promise<void> {
  await page.evaluate(() => {
    const app = (window as any).jupyterapp;
    for (const widget of Array.from(app.shell.widgets('main')) as any[]) {
      widget.dispose();
    }
  });
  await page.locator('.jp-Launcher').waitFor({ state: 'visible' });
}

/** The Claude panel's row whose name LINE reads exactly `name`. The name node
 * carries the name alone - badges are siblings - and the anchor keeps "Native
 * branch" from also selecting "Native branch_2". */
export function row(page: any, name: string) {
  return page
    .locator(`#${panelId('claude')}`)
    .locator('.jp-AiAssistantsPanel-row', {
      has: page.locator('.jp-AiAssistantsPanel-nameText', {
        hasText: new RegExp(`^${name}$`)
      })
    })
    .first();
}

/** Right-click a panel row by the text it carries and return its context
 * menu. */
export async function openRowMenu(page: any, rowText: string) {
  const target = page
    .locator(`#${panelId('claude')}`)
    .locator('.jp-AiAssistantsPanel-row', { hasText: rowText })
    .first();
  await expect(target).toBeVisible({ timeout: 15000 });
  await target.click({ button: 'right' });
  const menu = page.locator('.lm-Menu.jp-AiAssistantsContextMenu').first();
  await expect(menu).toBeVisible({ timeout: 15000 });
  return menu;
}

/** Click Branch Session on the named Claude row.
 *
 * The branch item has two positions. Claude renders one launch mode (`Skip
 * Permissions`), so the item normally sits in the "Branch Session" submenu,
 * where the parent's title names the verb and the item names the mode - with
 * no mode in force, "Normal". A mode left on in settings is applied to the
 * plain item too, which suppresses the variant and flattens the item to the
 * top level wearing the full title; both layouts are handled. */
export async function branchRow(page: any, name: string): Promise<void> {
  const target = row(page, name);
  await expect(target).toBeVisible({ timeout: 15000 });
  await target.click({ button: 'right' });

  const menu = page.locator('.lm-Menu.jp-AiAssistantsContextMenu').first();
  await expect(menu).toBeVisible({ timeout: 15000 });
  const flat = menu.locator('.lm-Menu-item[data-type="command"]', {
    hasText: /^Branch Session$/
  });
  if (await flat.count()) {
    await flat.click();
    return;
  }
  await menu
    .locator('.lm-Menu-itemLabel', { hasText: /^Branch Session$/ })
    .hover();
  const item = page
    .locator('.lm-Menu')
    .last()
    .locator('.lm-Menu-item[data-type="command"]', { hasText: /^Normal$/ });
  await expect(item).toBeVisible({ timeout: 10000 });
  await item.click();
}
