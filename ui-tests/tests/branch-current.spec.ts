import * as fs from 'fs';
import * as path from 'path';

import { expect, test } from '@jupyterlab/galata';

import { openPanelTab, panelId, waitForApplication } from './shared';

test.use({ autoGoto: false, waitForApplication });

const shotPath = (name: string): string =>
  path.join(test.info().project.outputDir, 'screenshots', `${name}.png`);

const PANEL = `#${panelId('claude')}`;
const MENU = '.lm-Menu.jp-AiAssistantsContextMenu';
const ROUTES = '/jupyterlab-ai-code-assistants-extension/providers/claude/';
const WARNING = 'That conversation could not be made the current one.';
/** Where Claude keeps `sessions/<pid>.json`, the record the store reads to
 * decide which conversation a running terminal is on. */
const RECORDS = path.join(
  String(process.env.JLAB_TEST_SCRATCH),
  'home',
  '.claude',
  'sessions'
);

/**
 * DEF-PANE-402-BRANCH-CURRENT: Branch Session on a Claude row whose source
 * conversation runs in a terminal opened the branch, then warned "That
 * conversation could not be made the current one." The store ranked the live
 * terminal's conversation above the pin the branch had just written, so the
 * switch route answered the source as current.
 *
 * The owner's steps: the source conversation is open in a terminal, the row is
 * branched from its context menu. The stub `claude` writes a pid file naming
 * the conversation only; real Claude also writes the pid, the cwd and
 * `updatedAt`, and the store needs all three to count the terminal as live. So
 * the spec completes the stub's own record with the fields real Claude writes,
 * for the stub's own running pid - the identity check reads that process's
 * comm, which the stub sets to `claude`.
 *
 * The fixture owns the `branch-current` project (`jupyter_server_test_config.py`):
 * one conversation titled `Branch current`, so the branch is `Branch current_1`.
 */
test('a branch made while its source runs in a terminal becomes the current conversation', async ({
  page
}) => {
  test.setTimeout(120000);
  await page.goto();
  await openPanelTab(page, 'claude');

  const source = await sessionRow(page);
  expect(source?.name).toBe('Branch current');

  // A row click opens the conversation in a terminal and makes it current.
  const opened = page.waitForResponse(isPost('switch'));
  await row(page, 'Branch current').click();
  expect((await (await opened).json()).current).toBe(source?.session_id);

  const pid = await stubPid(source?.session_id);
  fs.writeFileSync(
    path.join(RECORDS, `${pid}.json`),
    JSON.stringify({
      pid,
      sessionId: source?.session_id,
      cwd: source?.project_path,
      startedAt: Date.now(),
      updatedAt: Date.now(),
      kind: 'interactive',
      entrypoint: 'cli',
      status: 'busy'
    })
  );
  await page.screenshot({ path: shotPath('branch-current-before') });

  const branched = page.waitForResponse(isPost('branch'));
  const switched = page.waitForResponse(isPost('switch'));
  await branchRow(page, 'Branch current');
  const fork = (await (await branched).json()).session_id;
  const answer = await (await switched).json();

  // The warning is raised as the switch answer is read, before the refresh
  // that follows it; the window covers both.
  await page.waitForTimeout(2000);
  const messages = (await page.notifications).map(n => n.message);
  expect(messages).not.toContain(WARNING);
  expect(answer.requested).toBe(fork);
  expect(answer.current).toBe(answer.requested);
  await expect
    .poll(() => sessionRow(page).then(found => found?.session_id))
    .toBe(fork);
  await expect(row(page, 'Branch current_1')).toBeVisible({ timeout: 30000 });
  // The source still runs in its terminal and is listed beside the branch
  // (owner ruling 2026-12-07), so the row counts both conversations.
  await expect(
    row(page, 'Branch current_1').locator('.jp-AiAssistantsPanel-branchBadge')
  ).toHaveText('2', { timeout: 30000 });
  await page.screenshot({ path: shotPath('branch-current-after') });
});

/** A predicate for the POST answer of one provider route. */
function isPost(route: string) {
  return (response: any) =>
    response.url().includes(ROUTES + route) &&
    response.request().method() === 'POST';
}

/** The row whose name line reads exactly `name`. */
function row(page: any, name: string) {
  return page
    .locator(PANEL)
    .locator('.jp-AiAssistantsPanel-row', {
      has: page.locator('.jp-AiAssistantsPanel-nameText', {
        hasText: new RegExp(`^${name}$`)
      })
    })
    .first();
}

/** The fixture project's row off the listing route the panel itself reads. */
async function sessionRow(page: any): Promise<Record<string, any> | undefined> {
  const response = await page.request.get(ROUTES + 'sessions');
  expect(response.ok()).toBe(true);
  const payload = await response.json();
  return (payload.sessions as Array<Record<string, any>>).find(entry =>
    String(entry.project_path).endsWith('/branch-current')
  );
}

/** The pid of the stub terminal running `sessionId`, read off the pid file
 * the stub writes once it has started. */
async function stubPid(sessionId: string | undefined): Promise<number> {
  let pid = 0;
  await expect
    .poll(
      () => {
        for (const file of fs.readdirSync(RECORDS)) {
          const match = /^(\d+)\.json$/.exec(file);
          if (!match) {
            continue;
          }
          const record = JSON.parse(
            fs.readFileSync(path.join(RECORDS, file), 'utf-8')
          );
          if (record.sessionId === sessionId) {
            pid = Number(match[1]);
          }
        }
        return pid;
      },
      { timeout: 30000 }
    )
    .toBeGreaterThan(0);
  return pid;
}

/** Branch the named row through its context menu: the flat item when a
 * launch mode is in force, else the "Normal" entry of the submenu. Claude's
 * branch asks for no name, so no dialog renders. */
async function branchRow(page: any, name: string) {
  const target = row(page, name);
  await expect(target).toBeVisible({ timeout: 15000 });
  await target.click({ button: 'right' });

  const menu = page.locator(MENU).first();
  await expect(menu).toBeVisible({ timeout: 15000 });
  const flat = menu.locator('.lm-Menu-item[data-type="command"]', {
    hasText: /^Branch Session$/
  });
  if (await flat.count()) {
    await flat.click();
  } else {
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

  await expect(page.locator('.jp-Dialog')).toHaveCount(0);
}
