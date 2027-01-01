import * as fs from 'fs';
import * as path from 'path';

import { expect, test } from '@jupyterlab/galata';

import { openPanelTab, panelId, shotPath, waitForApplication } from './shared';

/**
 * The Clean Up Parallel Sessions confirmation, against the real stores.
 *
 * `jupyter_server_test_config.py` seeds two Claude projects for this spec
 * alone: `cleanup-newer` pins an older conversation as current while a newer
 * transcript sits beside it, so the confirmation must warn that a conversation
 * it removes was active after the one it keeps; `cleanup-older` holds an older
 * extra only, so it must not warn. Both use the suite's scratch HOME - no real
 * assistant store is read or written.
 *
 * The unit tier proves the same rule from a mocked provider; this file proves
 * the rendered modal - the warning box is a distinct element, its colour is the
 * theme's warning token, and the hint names every session the confirmation
 * removes by short id.
 */
test.use({ autoGoto: false, waitForApplication });

const PANEL = `#${panelId('claude')}`;
const MENU = '.lm-Menu.jp-AiAssistantsContextMenu';
const WARNING = '.jp-AiAssistantsPanel-cleanupWarning';
const HINT = '.jp-AiAssistantsPanel-cleanupHint';
interface SavedTranscript {
  file: string;
  content: Buffer;
  atime: Date;
  mtime: Date;
}

/** The seeded Claude project directory holding one fixture transcript. */
function projectDir(seeded: string): string {
  const projects = path.join(
    String(process.env.JLAB_TEST_SCRATCH),
    'home',
    '.claude',
    'projects'
  );
  for (const name of fs.readdirSync(projects)) {
    const directory = path.join(projects, name);
    if (fs.existsSync(path.join(directory, seeded))) {
      return directory;
    }
  }
  throw new Error(`no seeded project holding ${seeded}`);
}

/** Save a project's transcripts so the cleanup's deletions can be undone: the
 * suite shares one server and scratch store, so a repeated run (--repeat-each)
 * or a later spec must still find the fixtures seeded. */
function saveTranscripts(directory: string): SavedTranscript[] {
  return fs
    .readdirSync(directory)
    .filter(name => name.endsWith('.jsonl'))
    .map(name => {
      const file = path.join(directory, name);
      const stat = fs.statSync(file);
      return {
        file,
        content: fs.readFileSync(file),
        atime: stat.atime,
        mtime: stat.mtime
      };
    });
}

let savedTranscripts: SavedTranscript[] = [];

test.afterEach(() => {
  for (const entry of savedTranscripts) {
    fs.writeFileSync(entry.file, entry.content);
    fs.utimesSync(entry.file, entry.atime, entry.mtime);
  }
  savedTranscripts = [];
});

/** Right-click one project's row, open Clean Up, and return the modal with the
 * branch list its own fetch answered - the list its removal deletes. */
async function openCleanup(page: any, project: string) {
  const row = page
    .locator(PANEL)
    .locator('.jp-AiAssistantsPanel-row', { hasText: project })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });
  const nextListing = () =>
    page.waitForResponse((response: any) =>
      response.url().includes('/branches')
    );
  const menuListed = nextListing();
  await row.click({ button: 'right' });

  const menu = page.locator(MENU);
  await expect(menu).toBeVisible();
  // The menu fetches the branch list itself, and may open before it lands.
  // Wait for that fetch, so the `/branches` response awaited below is the
  // confirmation's own: the confirmation waits for its list before opening,
  // and the dialog that appears is built once from that response (warning,
  // hint and button label).
  await menuListed;

  const listed = nextListing();
  await menu
    .locator('.lm-Menu-item', { hasText: 'Clean Up Parallel Sessions' })
    .first()
    .click();
  const response = await listed;
  await response.finished();
  const fetched = (await response.json()) as {
    branches?: Array<{ session_id: string }>;
  };

  const dialog = page.locator('.jp-Dialog');
  await expect(dialog).toBeVisible({ timeout: 15000 });
  return { dialog, branches: fetched.branches ?? [] };
}

/** The hint names every session the confirmation fetched, by short id, and
 * states the disposal. This spec runs Claude, whose descriptor carries no
 * sessionIdPrefix, so the short id is the first eight characters. */
async function expectNamedHint(
  dialog: any,
  branches: Array<{ session_id: string }>
): Promise<void> {
  const hint = dialog.locator(HINT);
  await expect(hint).toBeVisible();
  // A live region carrying the short ids from creation
  // (DEF-PANE-374-HINT-ANNOUNCE).
  await expect(hint).toHaveAttribute('role', 'status');
  for (const branch of branches) {
    await expect(hint).toContainText(branch.session_id.slice(0, 8));
  }
  await expect(hint).toHaveText(/will be removed\.$/);
}

test('ACC-PANE-221, ACC-PANE-222, ACC-PANE-233 and ACC-PANE-236 - Clean Up warns of a newer removed conversation, names the sessions it removes, and arms Remove', async ({
  page
}) => {
  savedTranscripts = [
    ...saveTranscripts(projectDir('extra-new.jsonl')),
    ...saveTranscripts(projectDir('extra-old.jsonl'))
  ];
  await page.goto();
  await openPanelTab(page, 'claude');

  // A conversation the removal deletes was active after the current session:
  // the warning box is in the modal.
  const newer = await openCleanup(page, 'cleanup-newer');
  const dialog = newer.dialog;
  const warning = dialog.locator(WARNING);
  await expect(warning).toBeVisible();

  // Drawn with the theme's warning colour, not the body text colour.
  const colours = await warning.evaluate((el: HTMLElement) => {
    const probe = document.createElement('span');
    probe.style.color = 'var(--jp-warn-color1)';
    document.body.appendChild(probe);
    const token = getComputedStyle(probe).color;
    probe.remove();
    return { border: getComputedStyle(el).borderLeftColor, token };
  });
  expect(colours.border).toBe(colours.token);

  await expectNamedHint(dialog, newer.branches);

  // The whole confirmation as rendered, before any click.
  await dialog.screenshot({ path: shotPath('cleanup-dialog') });

  // The warning means one activation never removes: the first click arms the
  // button to its error-coloured confirming label and the dialog stays up.
  const remove = dialog.locator('.jp-Dialog-button.jp-mod-accept');
  await expect(remove).toHaveText('Remove (1)');
  await remove.click();
  await expect(dialog).toBeVisible();
  await expect(remove).toHaveText('Confirm remove 1');
  await expect(remove).toHaveClass(/jp-mod-armed/);

  // Cancel that arm, so the same project's branches are still there for the
  // keyboard proof below.
  await dialog.locator('.jp-Dialog-button.jp-mod-reject').click();
  await expect(dialog).toHaveCount(0);

  // A real Enter press, not a JS dispatch: the browser fires the focused
  // button's default activation click after the keydown unless the capture
  // handler consumes it, and that click would confirm in one press. The first
  // Enter must only arm.
  const reopened = await openCleanup(page, 'cleanup-newer');
  const keyboardRemove = reopened.dialog.locator(
    '.jp-Dialog-button.jp-mod-accept'
  );
  await expect(keyboardRemove).toHaveText('Remove (1)');
  await keyboardRemove.focus();
  await page.keyboard.press('Enter');
  await expect(reopened.dialog).toBeVisible();
  await expect(keyboardRemove).toHaveText('Confirm remove 1');
  await expect(keyboardRemove).toHaveClass(/jp-mod-armed/);

  // The second Enter confirms and issues the DELETE for the fetched ids.
  const deleting = page.waitForRequest(
    (request: any) =>
      request.method() === 'DELETE' && request.url().includes('/sessions')
  );
  await page.keyboard.press('Enter');
  const sent = JSON.parse((await deleting).postData() ?? '{}');
  expect(sent.session_ids).toEqual(
    reopened.branches.map(branch => branch.session_id)
  );
  // The confirmation closes and the progress dialog reports the removal; close
  // it so the next project's confirmation is the only dialog.
  const progress = page.locator('.jp-Dialog');
  await expect(progress).toContainText('Removed', { timeout: 15000 });
  // A clean removal states it plainly: a status line, no warning class.
  const plain = progress.locator('.jp-AiAssistantsPanel-cleanupMessage');
  await expect(plain).toHaveAttribute('role', 'status');
  await expect(plain).not.toHaveClass(/jp-AiAssistantsPanel-cleanupWarning/);
  await progress.locator('.jp-Dialog-button', { hasText: 'Close' }).click();
  await expect(progress).toHaveCount(0);

  // Every conversation it removes is older than the current session: no
  // warning box, and one click still removes with today's label.
  const older = await openCleanup(page, 'cleanup-older');
  await expect(older.dialog.locator(WARNING)).toHaveCount(0);
  await expectNamedHint(older.dialog, older.branches);
  const removeOlder = older.dialog.locator('.jp-Dialog-button.jp-mod-accept');
  await expect(removeOlder).toHaveText('Remove');
  const deletingOlder = page.waitForRequest(
    (request: any) =>
      request.method() === 'DELETE' && request.url().includes('/sessions')
  );
  await removeOlder.click();
  const sentOlder = JSON.parse((await deletingOlder).postData() ?? '{}');
  expect(sentOlder.session_ids).toEqual(
    older.branches.map(branch => branch.session_id)
  );
  await expect(page.locator('.jp-Dialog')).toContainText('Removed', {
    timeout: 15000
  });
});

test('the Clean Up outcome names the holder of a kept conversation', async ({
  page
}) => {
  savedTranscripts = saveTranscripts(projectDir('extra-old.jsonl'));
  await page.goto();
  await openPanelTab(page, 'claude');
  const opened = await openCleanup(page, 'cleanup-older');
  const kept = opened.branches[0].session_id;

  await page.route('**/providers/claude/sessions*', async (route: any) => {
    if (route.request().method() !== 'DELETE') {
      await route.continue();
      return;
    }
    const response = await route.fetch();
    const answer = await response.json();
    await route.fulfill({
      response,
      json: {
        ...answer,
        removed_count: 0,
        removed_ids: [],
        live_ids: [kept],
        live_holders: [
          {
            session_id: kept,
            pid: 1239625,
            where: 'tmux session flockware-chat-agent'
          }
        ]
      }
    });
  });

  const remove = opened.dialog.locator('.jp-Dialog-button.jp-mod-accept');
  await expect(remove).toHaveText('Remove');
  await remove.click();

  const progress = page.locator('.jp-Dialog');
  const message = progress.locator('.jp-AiAssistantsPanel-cleanupMessage');
  await expect(message).toHaveAttribute('role', 'alert', { timeout: 15000 });
  await expect(message).toHaveClass(/jp-AiAssistantsPanel-cleanupWarning/);
  await expect(message).toContainText(
    `${kept.slice(0, 8)} (pid 1239625, tmux session flockware-chat-agent)`
  );
  await expect(message).toContainText(
    'One conversation was kept, because a running process holds it:'
  );
  await progress.locator('.jp-Dialog-button', { hasText: 'Close' }).click();
  await expect(progress).toHaveCount(0);
});
