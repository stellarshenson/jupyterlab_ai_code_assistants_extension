import * as fs from 'fs';
import * as path from 'path';

import { expect, test } from '@jupyterlab/galata';

import {
  ABSENT,
  AVAILABLE,
  PLUGIN_ID,
  STATUS_URL,
  openPanelTab,
  panelId,
  setProviderEnabled,
  waitForApplication
} from './shared';

/**
 * Rendered proof for the panel defects whose claims a DOM tier cannot settle.
 *
 * Every assertion here was previously made under jsdom, which performs no
 * layout and paints nothing - so "the badge is a sibling of the text span"
 * could be proven while "the badge is visible to a user" could not, and
 * "the icon's class is jp-icon-warn0" could be proven while "it is not the
 * same grey as its neighbours" could not. Three agents in the round-5 fix
 * wave declined to claim the visual half rather than assert it, and this file
 * is where that half gets settled: real layout, real computed styles, in a
 * real browser.
 *
 * The unit tier is not replaced by any of this. `src/__tests__/panel.spec.ts`
 * still owns the structural claims and runs in seconds on every commit; these
 * cost a browser and a server, and each one earns that cost by asserting
 * something a DOM alone cannot see.
 */
test.use({ autoGoto: false, waitForApplication });

const PANEL = `#${panelId('claude')}`;
const MENU = '.lm-Menu.jp-AiAssistantsContextMenu';
const WIDE_NAME =
  'a-deliberately-very-long-project-name-that-overflows-the-sidebar';
const CLAUDE_ROUTES =
  '/jupyterlab-ai-code-assistants-extension/providers/claude';

/** Arm a launch mode through the settings registry, the way a user does. */
async function setLaunchMode(
  page: any,
  providerId: string,
  modeId: string,
  value: boolean | string
): Promise<void> {
  await page.evaluate(
    async (args: {
      pluginId: string;
      key: string;
      value: boolean | string;
    }) => {
      const registry = await (window as any).galata.getPlugin(
        '@jupyterlab/apputils-extension:settings'
      );
      await registry.set(args.pluginId, args.key, args.value);
    },
    {
      pluginId: PLUGIN_ID,
      key: `providers.${providerId}.${modeId}`,
      value
    }
  );
}

/** Right-click a row by the text it carries and return its context menu. */
async function openRowMenu(page: any, rowText: string) {
  const row = page
    .locator(PANEL)
    .locator('.jp-AiAssistantsPanel-row', { hasText: rowText })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });
  await row.click({ button: 'right' });
  const menu = page.locator(MENU);
  await expect(menu).toBeVisible();
  return menu;
}

test('DEF-41 - a name too wide for the sidebar does not clip its badges', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const row = page
    .locator(PANEL)
    .locator('.jp-AiAssistantsPanel-row', { hasText: WIDE_NAME })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });

  const badge = row.locator('.jp-AiAssistantsPanel-branchBadge');
  await expect(badge).toBeVisible();

  // Visible is necessary and not sufficient: an element clipped by an
  // ancestor's `overflow: hidden` still reports visible to Playwright, which
  // is precisely how this defect survived review. Compare boxes instead.
  const nameBox = await row.locator('.jp-AiAssistantsPanel-name').boundingBox();
  const badgeBox = await badge.boundingBox();
  const rowBox = await row.boundingBox();
  expect(nameBox).not.toBeNull();
  expect(badgeBox).not.toBeNull();
  expect(rowBox).not.toBeNull();

  // The whole badge sits inside the row it belongs to - the clipped state had
  // its left edge beyond the row's right edge.
  expect(badgeBox!.x).toBeGreaterThanOrEqual(rowBox!.x);
  expect(badgeBox!.x + badgeBox!.width).toBeLessThanOrEqual(
    rowBox!.x + rowBox!.width + 1
  );
  expect(badgeBox!.width).toBeGreaterThan(0);

  // ...and the name really is overflowing, so the test is not passing because
  // the fixture name happened to fit. Without this the assertion above is
  // vacuous on a wide sidebar.
  const overflowing = await row
    .locator('.jp-AiAssistantsPanel-nameText')
    .evaluate((el: HTMLElement) => el.scrollWidth > el.clientWidth);
  expect(overflowing).toBe(true);
});

test('DEF-88 - the background-agent chip renders inside its row', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  // The seeded roster owns exactly this project's current conversation, so the
  // chip belongs to this row and to no other.
  const row = page
    .locator(PANEL)
    .locator('.jp-AiAssistantsPanel-row', { hasText: WIDE_NAME })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });

  const chip = row.locator('.jp-AiAssistantsPanel-bgBadge');
  await expect(chip).toHaveText('bg');
  await expect(chip).toBeVisible();

  // Same box comparison as DEF-41 above, and for the same reason: the chip is
  // the SECOND badge on the name line, so it is the one an ellipsising name
  // pushes out of the row first.
  const chipBox = await chip.boundingBox();
  const rowBox = await row.boundingBox();
  expect(chipBox).not.toBeNull();
  expect(rowBox).not.toBeNull();
  expect(chipBox!.width).toBeGreaterThan(0);
  expect(chipBox!.x).toBeGreaterThanOrEqual(rowBox!.x);
  expect(chipBox!.x + chipBox!.width).toBeLessThanOrEqual(
    rowBox!.x + rowBox!.width + 1
  );
});

test('ACC-CLAU-96 - opening a background agent stops it and resumes the conversation', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  // The item names what the click does before it is made.
  const menu = await openRowMenu(page, WIDE_NAME);
  await expect(
    menu.locator('.lm-Menu-itemLabel', {
      hasText: /^Stop Background Agent and Resume$/
    })
  ).toBeVisible();
  await expect(
    menu.locator('.lm-Menu-itemLabel', {
      hasText: /^Stop Background Agent and Resume \(Skip Permissions\)$/
    })
  ).toBeVisible();
  await page.keyboard.press('Escape');

  // The server's answer for that same open, read without opening a JupyterLab
  // terminal. The stub obeys `stop bg-wide` only on a terminal, as Claude does,
  // so `--resume` means the stop ran on one and succeeded; a failed stop
  // answers `attach bg-wide`.
  const listed = await page.request.get(`${CLAUDE_ROUTES}/sessions`);
  expect(listed.ok()).toBe(true);
  const row = ((await listed.json()).sessions as any[]).find(
    s => s.session_id === 'wide-1'
  );
  expect(row?.bg_id).toBe('bg-wide');
  const answer = await page.request.post(`${CLAUDE_ROUTES}/launch-argv`, {
    data: {
      project_path: row.project_path,
      encoded_path: row.encoded_path,
      session_id: row.session_id
    }
  });
  expect(answer.ok()).toBe(true);
  const argv = (await answer.json()).argv as string[];
  expect(argv.slice(1)).toEqual(['--resume', 'wide-1']);
});

test('DEF-42 - submenus draw a caret', async ({ page }) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const menu = await openRowMenu(page, 'branchy');

  const submenuItem = menu
    .locator('.lm-Menu-item[data-type="submenu"]')
    .first();
  await expect(submenuItem).toBeVisible();

  // The marker cell exists in a plain Lumino Menu too - it is EMPTY there.
  // What MenuSvg adds is the glyph inside it, so assert the glyph and its box.
  const caret = submenuItem.locator('.lm-Menu-itemSubmenuIcon svg');
  await expect(caret).toHaveCount(1);
  const caretBox = await caret.boundingBox();
  expect(caretBox).not.toBeNull();
  expect(caretBox!.width).toBeGreaterThan(0);
  expect(caretBox!.height).toBeGreaterThan(0);

  await page.keyboard.press('Escape');
});

test('DEF-54 and DEF-112 - an approval-bypassing new-session button still wears +', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  // By position, not by title: the header builds "+", filter, refresh in that
  // order, and the "+" button's title is exactly what this test arms a mode to
  // change - so a title selector would stop matching at the moment it matters.
  const newButton = page
    .locator(`${PANEL} .jp-AiAssistantsPanel-header`)
    .locator('.jp-AiAssistantsPanel-iconButton')
    .first();

  // Neutral before the mode is armed: the add glyph's plus path.
  await expect(newButton.locator('svg')).toHaveCount(1);
  const plus = 'svg path[d^="M19 13h-6"]';
  await expect(newButton.locator(plus)).toHaveCount(1);

  await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', true);

  // DEF-112: arming a mode repaints the TITLE (DEF-36) but never the glyph -
  // the shield marks the menu entries that skip approval, not the button
  // that offers or launches. The mode is still named on the button.
  await expect(newButton).toHaveAttribute('title', /Skip Permissions/, {
    timeout: 10000
  });
  await expect(newButton.locator('svg')).toHaveCount(1);
  await expect(newButton.locator(plus)).toHaveCount(1);

  await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', false);
});

test('DEF-115 - an armed launch mode leaves the + with no menu at all', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const newButton = page
    .locator(`${PANEL} .jp-AiAssistantsPanel-header`)
    .locator('.jp-AiAssistantsPanel-iconButton')
    .first();

  // Unarmed, the same click drops the two-entry menu - which is what makes the
  // assertion below able to fail rather than pass by construction.
  await newButton.click();
  await expect(page.locator(MENU)).toBeVisible();
  // On the menu itself: a Lumino menu closes on a keydown on its own node, and
  // a page-level press reaches whatever holds focus (DEF-GUARD-284).
  await page.locator(MENU).press('Escape');
  await expect(page.locator(MENU)).toBeHidden();

  await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', true);
  // The title is the panel's own acknowledgement that the setting arrived, so
  // the click below cannot race the settings round-trip.
  await expect(newButton).toHaveAttribute('title', /Skip Permissions/, {
    timeout: 10000
  });

  await newButton.click();

  // With the mode on, both menu entries build the same launch, so the menu is
  // one choice pretending to be two - the button launches instead. Lumino
  // attaches an opened menu synchronously inside the click handler, so a menu
  // that is not in the DOM here was never opened.
  await expect(page.locator(MENU)).toHaveCount(0);
  await expect(page.locator('.jp-Terminal')).toBeVisible({ timeout: 30000 });

  await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', false);
});

test('DEF-40 and DEF-112 - the shield marks the skip-permissions menu entry', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  // The shield's rendered home is the menu entry, at its siblings' size -
  // identified by its path data ("M12 1L3 5..." - the Material shield)
  // because it paints in the same neutral `jp-icon3` as every other icon.
  const menu = await openRowMenu(page, 'branchy');
  const item = menu
    .locator('.lm-Menu-item', { hasText: 'Resume (Skip Permissions)' })
    .first();
  await expect(item).toBeVisible();
  const shield = item.locator('.lm-Menu-itemIcon svg path[d^="M12 1L3 5"]');
  await expect(shield).toHaveCount(1);

  // ...and at the size of its siblings, not smaller (DEF-40's size half).
  // Measured against a LIVE sibling in the same menu rather than a constant:
  // an absolute pixel floor is satisfied by the very 13x13 glyph this defect
  // was about, and the assertion could not fail.
  const glyphBox = await item.locator('.lm-Menu-itemIcon svg').boundingBox();
  const siblingBox = await menu
    .locator('.lm-Menu-item', { hasText: 'Open Terminal' })
    .first()
    .locator('.lm-Menu-itemIcon svg')
    .boundingBox();
  expect(glyphBox).not.toBeNull();
  expect(siblingBox).not.toBeNull();
  expect(glyphBox!.width).toBeGreaterThanOrEqual(siblingBox!.width);
  expect(glyphBox!.height).toBeGreaterThanOrEqual(siblingBox!.height);

  await page.keyboard.press('Escape');
});

test('DEF-45 - both destructive context-menu entries carry a glyph', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const menu = await openRowMenu(page, 'branchy');

  for (const label of ['Clean Up Parallel Sessions', 'Remove from']) {
    const item = menu.locator('.lm-Menu-item', { hasText: label }).first();
    await expect(item).toBeVisible();
    const glyph = item.locator('.lm-Menu-itemIcon svg');
    await expect(glyph).toHaveCount(1);
    const glyphBox = await glyph.boundingBox();
    expect(glyphBox).not.toBeNull();
    expect(glyphBox!.width).toBeGreaterThan(0);
  }

  await page.keyboard.press('Escape');
});

test('ACC-PANE-218 - the history-deleting entries have a red label and icon and an ordinary selection background', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  for (const theme of ['JupyterLab Light', 'JupyterLab Dark']) {
    await page.theme.setTheme(theme);
    const menu = await openRowMenu(page, 'branchy');
    // The token as the browser paints it, so the theme's hex and the
    // computed rgb() compare equal.
    const error = await page.evaluate(() => {
      const probe = document.createElement('span');
      probe.style.color = 'var(--jp-error-color1)';
      document.body.appendChild(probe);
      const value = getComputedStyle(probe).color;
      probe.remove();
      return value;
    });
    const item = (label: string) =>
      menu.locator('.lm-Menu-item', { hasText: label }).first();
    const paint = (label: string) =>
      item(label).evaluate((el: HTMLElement) => ({
        background: getComputedStyle(el).backgroundColor,
        label: getComputedStyle(el.querySelector('.lm-Menu-itemLabel')!).color,
        icon: getComputedStyle(el.querySelector('.lm-Menu-itemIcon path')!).fill
      }));

    // Ordinary entries whose label or icon path carries the error colour;
    // the two history-deleting entries are excluded by label.
    const redOrdinary = () =>
      menu.evaluate(
        (m: HTMLElement, red: string) =>
          [...m.querySelectorAll('.lm-Menu-item')]
            .map(el => {
              const label = el.querySelector('.lm-Menu-itemLabel');
              return {
                label: label?.textContent ?? '',
                labelColour: label ? getComputedStyle(label).color : '',
                fills: [...el.querySelectorAll('.lm-Menu-itemIcon path')].map(
                  p => getComputedStyle(p).fill
                )
              };
            })
            .filter(
              e =>
                !/^(Clean Up Parallel Sessions|Remove from)/.test(e.label) &&
                (e.labelColour === red || e.fills.includes(red))
            )
            .map(e => e.label),
        error
      );

    // The reference entry is Show in File Browser: its folder glyph is a
    // jp-icon3 path like the danger entries' glyphs, so a jp-icon3 rule that
    // is not limited to the danger class turns it red (Open Terminal's
    // terminal glyph has no jp-icon3 path and cannot show that).
    // At rest: the reference keeps the theme's label colour, a non-red icon
    // and its background; both danger entries carry the error colour on the
    // label and on the icon, on the same background.
    const plain = await paint('Show in File Browser');
    expect(plain.label).not.toBe(error);
    expect(plain.icon).not.toBe(error);
    expect(await redOrdinary()).toEqual([]);
    const danger = { background: plain.background, label: error, icon: error };
    expect(await paint('Clean Up Parallel Sessions')).toEqual(danger);
    expect(await paint('Remove from Claude Code')).toEqual(danger);

    // Selected under the keyboard (ArrowUp from no selection takes the last
    // entry): the label and icon stay red, and the other danger entry stays
    // at rest.
    await menu.press('ArrowUp');
    await expect(item('Remove from Claude Code')).toHaveClass(/lm-mod-active/);
    const removeActive = await paint('Remove from Claude Code');
    expect(removeActive.label).toBe(error);
    expect(removeActive.icon).toBe(error);
    expect(await paint('Clean Up Parallel Sessions')).toEqual(danger);

    // The ordinary entry under the pointer is the selected reference: its
    // background is the one the selected danger entry must carry, and its
    // label keeps the theme's colour (JupyterLab never turns a selected
    // label inverse).
    await item('Show in File Browser').hover();
    await expect(item('Show in File Browser')).toHaveClass(/lm-mod-active/);
    const plainActive = await paint('Show in File Browser');
    expect(plainActive.background).not.toBe(plain.background);
    expect(plainActive.label).toBe(plain.label);
    expect(removeActive.background).toBe(plainActive.background);

    // Selected under the pointer: the same claims for the other danger entry.
    await item('Clean Up Parallel Sessions').hover();
    await expect(item('Clean Up Parallel Sessions')).toHaveClass(
      /lm-mod-active/
    );
    const cleanupActive = await paint('Clean Up Parallel Sessions');
    expect(cleanupActive.label).toBe(error);
    expect(cleanupActive.icon).toBe(error);
    expect(cleanupActive.background).toBe(plainActive.background);
    expect(await paint('Remove from Claude Code')).toEqual(danger);
    expect(await redOrdinary()).toEqual([]);

    await menu.press('Escape');
    await expect(menu).toBeHidden();
  }
  await page.theme.setTheme('JupyterLab Light');
});

test('ACC-PANE-219 - the copy entries show the copy icon', async ({ page }) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  for (const theme of ['JupyterLab Light', 'JupyterLab Dark']) {
    await page.theme.setTheme(theme);
    const menu = await openRowMenu(page, 'branchy');
    for (const label of ['Copy Path', 'Copy Session ID']) {
      const item = menu.locator('.lm-Menu-item', { hasText: label }).first();
      const glyph = item.locator(
        '.lm-Menu-itemIcon svg[data-icon="ui-components:copy"]'
      );
      await expect(glyph).toHaveCount(1);
      const box = await glyph.boundingBox();
      expect(box!.width).toBeGreaterThan(0);
    }
    await menu.press('Escape');
    await expect(menu).toBeHidden();
  }
  await page.theme.setTheme('JupyterLab Light');
});

interface SavedTranscript {
  file: string;
  content: Buffer;
  atime: Date;
  mtime: Date;
}

let savedBranchy: SavedTranscript[] = [];

/** Save the `branchy` fixture's transcripts so DEF-55's cleanup deletions are
 * undone: the suite shares one server and scratch store, so a repeated run
 * (--repeat-each) or a later spec must still find them seeded. */
function saveBranchyTranscripts(): void {
  const projects = path.join(
    String(process.env.JLAB_TEST_SCRATCH),
    'home',
    '.claude',
    'projects'
  );
  for (const name of fs.readdirSync(projects)) {
    const directory = path.join(projects, name);
    if (!fs.existsSync(path.join(directory, 'branch-0.jsonl'))) {
      continue;
    }
    for (const entry of fs.readdirSync(directory)) {
      if (!entry.endsWith('.jsonl')) {
        continue;
      }
      const file = path.join(directory, entry);
      const stat = fs.statSync(file);
      savedBranchy.push({
        file,
        content: fs.readFileSync(file),
        atime: stat.atime,
        mtime: stat.mtime
      });
    }
    return;
  }
  throw new Error('no seeded branchy project holding branch-0.jsonl');
}

test.afterEach(() => {
  for (const entry of savedBranchy) {
    fs.writeFileSync(entry.file, entry.content);
    fs.utimesSync(entry.file, entry.atime, entry.mtime);
  }
  savedBranchy = [];
});

test('DEF-55 - the cleanup dialog keeps a way out while the request is in flight', async ({
  page
}) => {
  saveBranchyTranscripts();
  await page.goto();
  await openPanelTab(page, 'claude');

  // Hold the DELETE open so the dialog is observed mid-flight rather than
  // after it has finished, which is the only state the defect existed in.
  let release: (() => void) | null = null;
  const held = new Promise<void>(resolve => {
    release = resolve;
  });
  // The `*` takes the `?<time>` cache buster the address ends in
  // (DEF-GUARD-410-DEF55-HOLD).
  await page.route('**/providers/claude/sessions*', async (route: any) => {
    if (route.request().method() !== 'DELETE') {
      await route.continue();
      return;
    }
    await held;
    await route.continue();
  });

  const menu = await openRowMenu(page, 'branchy');
  await menu
    .locator('.lm-Menu-item', { hasText: 'Clean Up Parallel Sessions' })
    .first()
    .click();

  const dialog = page.locator('.jp-Dialog');
  await expect(dialog).toBeVisible({ timeout: 15000 });

  // Confirm, so the removal is sent and held. Plain Remove means the branch
  // list landed with no newer conversation, so one click removes
  // (DEF-GUARD-410-DEF55-HOLD).
  const accept = dialog.locator('.jp-Dialog-button.jp-mod-accept');
  await expect(accept).toHaveText('Remove');
  const deleted = page.waitForResponse(
    (response: any) =>
      response.request().method() === 'DELETE' &&
      response.url().includes('/providers/claude/sessions')
  );
  await accept.click();

  // The defect: the footer was hidden for the duration, so a request that
  // never returned left a modal with no keyboard or mouse way out.
  const close = dialog.locator('.jp-Dialog-footer button');
  await expect(close.first()).toBeVisible();
  await expect(close.first()).toBeEnabled();

  release!();
  // Let the server finish the removal before the fixture is put back.
  const response = await deleted;
  await response.finished();

  // The dialog does NOT dismiss itself when the request lands - it swaps the
  // progress bar for the outcome and waits, which is why the button has to be
  // there. My first version of this test asserted it auto-hid; the run proved
  // otherwise, and the corrected assertion is the stronger one anyway: the way
  // out is only a way out if pressing it gets you out.
  await expect(dialog).toBeVisible();
  await close.first().click();
  await expect(dialog).toBeHidden({ timeout: 20000 });
});

test('DEF-57 - one tab stop per section, not one per row', async ({ page }) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const panel = page.locator(PANEL);
  await expect(panel.locator('.jp-AiAssistantsPanel-row').first()).toBeVisible({
    timeout: 15000
  });

  const rows = await panel.locator('.jp-AiAssistantsPanel-row').count();
  const stops = await panel
    .locator('.jp-AiAssistantsPanel-row[tabindex="0"]')
    .count();
  // Sections that actually RENDER rows. A collapsed or empty section has no
  // row to be the stop, so counting every section would fail on a state that
  // is correct - and the point of this test is the ratio, not the total.
  const populated = await panel
    .locator('.jp-AiAssistantsPanel-section')
    .filter({ has: page.locator('.jp-AiAssistantsPanel-row') })
    .count();

  expect(rows).toBeGreaterThan(0);
  expect(populated).toBeGreaterThan(0);
  // Roving tabindex: the section is one stop, the arrows move within it. The
  // defect had every row a stop, so one project reachable in three sections
  // was three stops.
  expect(stops).toBe(populated);
  expect(stops).toBeLessThanOrEqual(rows);
});

test('DEF-117 - each wake event re-probes status on its own', async ({
  page
}) => {
  // No timer re-probes status (ACC-PROV-230), so the only status probe a wake
  // test can see after the load is its listener's (DEF-GUARD-120).
  await page.goto();
  await openPanelTab(page, 'claude');

  // Counted only from here, after the panel is up, so the probes the page load
  // already made are not mistaken for a wake's.
  let probes = 0;
  page.on('request', (request: any) => {
    if (request.url().includes(STATUS_URL)) {
      probes += 1;
    }
  });

  // Separately, and this is the whole point: dispatched together, ONE listener
  // answering satisfies "something probed", so deleting the other would leave
  // this test green. Each dispatch is measured against the count taken
  // immediately before it, and each is asserted before the next goes out.
  const beforeVisible = probes;
  await page.evaluate(() => {
    document.dispatchEvent(new Event('visibilitychange'));
  });
  // The headless page is already `visible`, so the listener's state guard
  // passes rather than returning early.
  await expect
    .poll(() => probes, { timeout: 5000 })
    .toBeGreaterThan(beforeVisible);

  const beforeOnline = probes;
  await page.evaluate(() => {
    window.dispatchEvent(new Event('online'));
  });
  await expect
    .poll(() => probes, { timeout: 5000 })
    .toBeGreaterThan(beforeOnline);

  // How this fails: delete either listener and its poll runs out its five
  // seconds, for no timer probes in its place (ACC-PROV-230).
});

test('DEF-121 - a failed probe writes nothing, and the wake queued behind it answers after it', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const warnings: string[] = [];
  page.on('console', (message: any) => {
    if (message.text().includes('status probe failed')) {
      warnings.push(message.text());
    }
  });

  // The first probe from here on is held open, never answered. This is the
  // wedged wake probe: a probe can outlive one issued after it, so verdicts do
  // not arrive in the order they were asked for.
  let held: any = null;
  let seen = 0;
  await page.route(`**${STATUS_URL}*`, async (route: any) => {
    seen += 1;
    if (seen === 1) {
      held = route; // deliberately unanswered - released at the end
      return;
    }
    await route.continue();
  });

  await page.evaluate(() => {
    window.dispatchEvent(new Event('online'));
  });
  await expect.poll(() => seen, { timeout: 5000 }).toBe(1);

  // A wake while that probe is held is queued behind it, not sent beside it:
  // two probes in flight could answer out of order (DEF-117).
  await page.evaluate(() => {
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(1000);
  expect(seen).toBe(1);

  const tab = page.locator(`.lm-TabBar-tab[data-id="${panelId('claude')}"]`);
  await expect(tab).toBeVisible();

  // Now the wedged probe fails - the shape a client timeout takes. A failure
  // writes nothing, and the queued wake's probe follows it with the real
  // roster.
  await held.abort('failed');
  await expect
    .poll(() => warnings.length, { timeout: 10000 })
    .toBeGreaterThan(0);
  await expect.poll(() => seen, { timeout: 5000 }).toBe(2);
  // The catch always warns before `reconcile` runs, which is what makes it
  // usable as a settle signal here.
  await page.waitForTimeout(1000);

  await expect(tab).toBeVisible();
  await expect(page.locator(PANEL)).toBeVisible();

  // How this fails: let a failed probe write `status = null` again and
  // `reconcile` reads that as every provider unavailable - both assertions
  // above find nothing, panels undocked while the server is healthy. Send the
  // queued wake beside the held probe and `seen` is 2 before the abort; drop
  // it and `seen` never reaches 2.
});

test('DEF-132 - a failed activation probe does not cost the sidebar its panel', async ({
  page
}) => {
  // The first status probe of the page load fails - the shape a reload takes
  // while the server is still coming back. JupyterLab waits for activation
  // and then restores the sidebar tab it had open, but it does not wait for
  // a later probe: a panel that docks a minute late is one the layout has
  // already given up on, and the sidebar stays shut.
  let seen = 0;
  await page.route(`**${STATUS_URL}*`, async (route: any) => {
    seen += 1;
    if (seen === 1) {
      await route.abort('failed');
      return;
    }
    await route.continue();
  });

  await page.goto();
  await expect.poll(() => seen).toBeGreaterThan(0);

  // Unknown is not absent: with no roster yet, every enabled assistant is
  // docked at activation, well inside the 60 s the old code waited.
  for (const id of AVAILABLE) {
    await expect(
      page.locator(`.lm-TabBar-tab[data-id="${panelId(id)}"]`)
    ).toBeAttached({ timeout: 5000 });
  }
  // The honest cost, stated: an enabled assistant with no binary is docked
  // too, until the next probe answers and removes it.
  for (const id of ABSENT) {
    await expect(
      page.locator(`.lm-TabBar-tab[data-id="${panelId(id)}"]`)
    ).toBeAttached({ timeout: 5000 });
  }

  // How this fails: read a failed probe as "nothing installed" and nothing
  // docks - `0 of 6 assistant panel(s) docked`. The `waitForApplication`
  // fixture then reds inside `page.goto()` at 30 s waiting for the claude
  // tab; the ABSENT loop above is the only assertion the fixture does not
  // already make.
});

test('DEF-125 - the PATH warning re-arms once the binary comes back', async ({
  page
}) => {
  const id = ABSENT[0]; // gemini: no stub binary in jupyter_server_test_config.py
  const infos: string[] = [];
  page.on('console', (message: any) => {
    if (
      message.text().includes('was not found on the') &&
      message.text().includes(`"${id}"`)
    ) {
      infos.push(message.text());
    }
  });

  // The roster served to the page: the real one, with this provider's
  // availability under the test's control.
  let present = false;
  await page.route(`**${STATUS_URL}*`, async (route: any) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const provider of body.providers) {
      if (provider.id === id) {
        provider.available = present;
      }
    }
    await route.fulfill({ response, json: body });
  });

  await page.goto();

  // The line fires for every enabled provider whose binary is absent.
  await setProviderEnabled(page, id, true);
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect.poll(() => infos.length, { timeout: 10000 }).toBe(1);

  // The CLI is installed: the next roster reports it present, the panel docks.
  present = true;
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(
    page.locator(`.lm-TabBar-tab[data-id="${panelId(id)}"]`)
  ).toBeAttached({ timeout: 10000 });

  // And it is removed again. This is a NEW absence and must warn on its own.
  present = false;
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect.poll(() => infos.length, { timeout: 10000 }).toBe(2);

  // How this fails: delete the `warnedUnavailable.delete(id)` line in
  // `reconcile` and the set still holds the id from the first absence, so the
  // last poll runs its full ten seconds at infos=1 - which is the user
  // silently losing the only signal that a panel went because its binary did.
});

test('ACC-PANE-271 to ACC-PANE-274 - the banner names a lost connection and a refusal apart, and Refresh clears it', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const panel = page.locator(PANEL);
  const row = panel
    .locator('.jp-AiAssistantsPanel-row', { hasText: WIDE_NAME })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });
  const banner = panel.locator('.jp-AiAssistantsPanel-error');
  const refresh = panel.getByTitle('Refresh', { exact: true });

  // The server's own HTML 404. Without markup in it the NO-SOURCE step below
  // proves nothing.
  const refusal = new URL('/no-such-page', page.url()).href;
  expect(await (await page.request.get(refusal)).text()).toContain('<html');

  // No answer is invented: the list request fails, reaches the server, or is
  // sent to another address of the same server.
  const fails = (route: any) => route.abort();
  const reaches = (route: any) => route.continue();
  const sentTo = (url: string) => (route: any) => route.continue({ url });
  const lost = 'No connection to the server - retrying.';
  const steps: Array<[string, (route: any) => Promise<void>, string]> = [
    ['ACC-PANE-271-CONN-TEXT: the request fails', fails, lost],
    ['ACC-PANE-274-REFRESH-CONN: it fails again', fails, lost],
    ['ACC-PANE-274-REFRESH-CONN: the server answers', reaches, ''],
    [
      'ACC-PANE-271-CONN-TEXT: a page answers 200 in place of the server',
      sentTo(new URL('/lab', page.url()).href),
      lost
    ],
    [
      'ACC-PANE-272-NO-SOURCE, ACC-PANE-273-READ-REFUSED: the server refuses with a page',
      sentTo(refusal),
      'Could not read the sessions - retrying. HTTP 404'
    ]
  ];

  let sent = 0;
  let act = reaches;
  await page.route(/\/providers\/claude\/sessions\?/, async (route: any) => {
    if (route.request().method() !== 'GET') {
      await route.continue();
      return;
    }
    sent += 1;
    await act(route);
  });

  for (const [step, action, text] of steps) {
    act = action;
    const before = sent;
    await refresh.click();
    // The click's own request, and its end: the button stops turning only once
    // the read has settled. All of it is seconds after the panel opened, so
    // the 30 s poll has no part in it.
    await expect
      .poll(() => sent, 'ACC-PANE-274-REFRESH-CONN: a click asks the server')
      .toBeGreaterThan(before);
    await expect(refresh, step).not.toHaveClass(/jp-mod-spinning/);
    await expect(banner, step).toHaveText(text);
    await expect(banner, step).toBeVisible({ visible: text !== '' });
    await expect(row, step).toBeVisible();
  }
});

test('DEF-PANE-426-REFRESH-SPIN - the Refresh icon turns on a click and not when the panel is shown', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');
  const panel = page.locator(PANEL);
  await expect(panel.locator('.jp-AiAssistantsPanel-loading')).toBeHidden();
  const refresh = panel.getByTitle('Refresh', { exact: true });
  const icon = refresh.locator('svg');

  // Every class the button takes from here on, its present one included.
  const classes = await refresh.evaluateHandle(button => {
    const seen = [button.className];
    new MutationObserver(() => seen.push(button.className)).observe(button, {
      attributeFilter: ['class']
    });
    return seen;
  });
  // A neighbour in the same sidebar, which shows one panel at a time.
  await openPanelTab(page, 'codex');
  await expect(panel).toBeHidden();
  const answer = page.waitForResponse(/\/providers\/claude\/sessions\?/);
  await openPanelTab(page, 'claude');
  await (await answer).finished();
  expect((await classes.jsonValue()).join(' ')).not.toContain(
    'jp-mod-spinning'
  );

  // The click's own request is held, so the icon is read while it is out.
  let release!: () => void;
  const held = new Promise<void>(resolve => (release = resolve));
  await page.route(/\/providers\/claude\/sessions\?/, async (route: any) => {
    await held;
    await route.continue();
  });
  await refresh.click();
  await expect(icon).toHaveCSS('animation-name', 'jp-ai-assistants-spin');
  release();
  await expect(icon).toHaveCSS('animation-name', 'none');
});

test("ACC-PANE-276-LAB-CONN - Open Terminal names a lost connection when JupyterLab's own request gets no answer", async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  // JupyterLab's request to start the terminal fails; no answer is invented.
  // Then a sign-in page answers it with 200.
  let posted = 0;
  await page.route('**/api/terminals*', async (route: any) => {
    if (route.request().method() !== 'POST') {
      await route.continue();
      return;
    }
    posted += 1;
    if (posted === 1) {
      await route.abort();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'text/html',
      body: '<!DOCTYPE html><html><body>Sign in</body></html>'
    });
  });

  const banner = page.locator(PANEL).locator('.jp-AiAssistantsPanel-error');
  for (const answer of ['no answer', 'a 200 HTML page']) {
    // An answered Refresh clears the banner, so each case is read afresh.
    await page.locator(PANEL).getByTitle('Refresh', { exact: true }).click();
    await expect(banner, answer).toHaveText('');
    const before = posted;
    const menu = await openRowMenu(page, 'branchy');
    await menu
      .locator('.lm-Menu-item', { hasText: 'Open Terminal' })
      .first()
      .click();

    await expect.poll(() => posted, answer).toBe(before + 1);
    await expect(banner, answer).toHaveText(
      'Could not open a terminal for this session - try again. No connection to the server'
    );
    await expect(banner, answer).toBeVisible();
  }
});

test('DEF-PANE-419-FB-OUTAGE - Show in File Browser names a lost connection', async ({
  page
}) => {
  await page.goto();
  // Shut, so the file browser opening is seen.
  await page.sidebar.close('left');
  await openPanelTab(page, 'claude');

  // A folder the server reports missing opens the file browser as before;
  // then JupyterLab's read of the folder fails and no answer is invented.
  let lost = false;
  let missing = 0;
  let read = 0;
  await page.route('**/api/contents/branchy*', async (route: any) => {
    if (lost) {
      read += 1;
      await route.abort();
      return;
    }
    missing += 1;
    await route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({
        message: 'file or directory does not exist: branchy',
        reason: null
      })
    });
  });

  const banner = page.locator(PANEL).locator('.jp-AiAssistantsPanel-error');
  let menu = await openRowMenu(page, 'branchy');
  await menu
    .locator('.lm-Menu-item', { hasText: 'Show in File Browser' })
    .first()
    .click();

  await expect.poll(() => missing).toBeGreaterThan(0);
  await expect(page.locator('#filebrowser')).toBeVisible();
  await expect(banner).toBeHidden();

  lost = true;
  menu = await openRowMenu(page, 'branchy');
  await menu
    .locator('.lm-Menu-item', { hasText: 'Show in File Browser' })
    .first()
    .click();

  await expect.poll(() => read).toBeGreaterThan(0);
  await expect(banner).toHaveText(
    'Could not open the project folder - try again. No connection to the server'
  );
  await expect(banner).toBeVisible();
});

test('DEF-PANE-420-POST-PAGE - the Launcher tile names a lost connection when only the launch POST gets a page', async ({
  page
}) => {
  await page.goto();

  // Only the sibling's launch request is answered here; every other request
  // reaches the server, so the sibling's check of the running terminals
  // answers.
  const lost = 'No connection to the server';
  const answers: Array<[string, number, string, string, string]> = [
    [
      'a 200 HTML page',
      200,
      'text/html',
      '<!DOCTYPE html><html><body>Sign in</body></html>',
      lost
    ],
    ['a 200 answer that is not JSON', 200, 'text/plain', 'Sign in', lost],
    [
      'a 530 HTML page',
      530,
      'text/html',
      '<!DOCTYPE html><html><body>Error 1033</body></html>',
      lost
    ],
    [
      "the sibling's 503 code, kept",
      503,
      'application/json',
      '{"error":"terminal_service_unavailable"}',
      'terminal_service_unavailable'
    ],
    [
      "DEF-PANE-421-PLAIN-TEXT: Cloudflare's plain 530 body",
      530,
      'text/plain',
      'error code: 1033',
      lost
    ],
    [
      'DEF-PANE-421-PLAIN-TEXT: a 530 page with no html tag',
      530,
      'text/html',
      '<h1>Origin Unreachable</h1>',
      lost
    ],
    [
      'DEF-PANE-421-PLAIN-TEXT: a 503 JSON message, kept',
      503,
      'application/json',
      '{"message":"Jupyter terminals are disabled on this server"}',
      'Jupyter terminals are disabled on this server'
    ]
  ];
  let answer = answers[0];
  let posted = 0;
  await page.route(
    '**/jupyterlab-basic-terminal-extension/launch-terminal*',
    async (route: any) => {
      posted += 1;
      const [, status, contentType, body] = answer;
      await route.fulfill({ status, contentType, body });
    }
  );

  const toast = page.locator('.jp-Notification-Toast-error');
  for (answer of answers) {
    const [step, , , , text] = answer;
    await page.evaluate(() => {
      const app = (window as any).jupyterapp;
      for (const widget of Array.from(app.shell.widgets('main')) as any[]) {
        widget.dispose();
      }
    });
    const before = posted;
    await page
      .locator('.jp-LauncherCard[data-category="AI Assistants"]')
      .filter({ hasText: 'Claude Code' })
      .first()
      .click();

    await expect.poll(() => posted, step).toBe(before + 1);
    await expect(toast, step).toHaveText(
      `Could not open a terminal for this folder: ${text}`,
      { timeout: 15000 }
    );
    // The toast closes after 4 s; the next step reads its own.
    await expect(toast, step).toHaveCount(0, { timeout: 15000 });
  }
});

test.describe('DEF-PANE-282 - a save made from another window', () => {
  // The server's copy, not Galata's in-page mock: the defect is two windows
  // sharing one settings file.
  test.use({ mockSettings: false });

  const SETTINGS_URL = `/lab/api/settings/${PLUGIN_ID}`;
  const KEY = 'providers.claude.dangerouslySkipPermissions';

  const raw = async (page: any): Promise<string> =>
    (await (await page.request.get(SETTINGS_URL)).json()).raw ?? '';

  const saved = async (page: any): Promise<string | undefined> =>
    /"providers\.claude\.dangerouslySkipPermissions":\s*(true|false)/.exec(
      await raw(page)
    )?.[1];

  /** The key as this window's own copy of the settings holds it. */
  const held = (page: any): Promise<unknown> =>
    page.evaluate(
      async (args: { pluginId: string; key: string }) => {
        const registry = await (window as any).galata.getPlugin(
          '@jupyterlab/apputils-extension:settings'
        );
        return (await registry.get(args.pluginId, args.key)).composite;
      },
      { pluginId: PLUGIN_ID, key: KEY }
    );

  test('from another browser or device, survives this window focusing and saving another setting', async ({
    page
  }) => {
    await page.goto();
    const original = await raw(page);

    try {
      await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', false);
      // The other device turns it on, with the same request its save sends.
      const next = (await raw(page)).replace(
        `"${KEY}": false`,
        `"${KEY}": true`
      );
      await page.request.put(SETTINGS_URL, { data: { raw: next } });
      expect(await saved(page)).toBe('true');

      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      await expect.poll(() => held(page)).toBe(true);

      // This window saves an unrelated setting, which writes its whole copy.
      await setProviderEnabled(page, 'gemini', true);
      expect(await saved(page)).toBe('true');
    } finally {
      await page.request.put(SETTINGS_URL, { data: { raw: original } });
    }
  });

  test('from another window of this browser, survives this window saving another setting', async ({
    page
  }) => {
    await page.goto();
    const original = await raw(page);
    const other = await page.context().newPage();

    try {
      await setLaunchMode(page, 'claude', 'dangerouslySkipPermissions', false);

      // Its own workspace: a second window on this one's is redirected to a
      // new workspace while it loads, and a wait begun before the redirect
      // never settles.
      await other.goto(
        new URL('/lab/workspaces/def-pane-282', page.url()).href
      );
      await expect
        .poll(
          () =>
            other.evaluate(async () => {
              const app = (window as any).jupyterapp;
              if (typeof app !== 'object') {
                return false;
              }
              await app.started;
              // Galata's getPlugin reads the app this getter caches.
              return !!(window as any).galata.app;
            }),
          { timeout: 60000 }
        )
        .toBe(true);
      // An ordinary save in the other window; no focus event reaches this one.
      await setLaunchMode(other, 'claude', 'dangerouslySkipPermissions', true);
      expect(await saved(page)).toBe('true');

      await expect.poll(() => held(page)).toBe(true);

      // This window saves an unrelated setting, which writes its whole copy.
      await setProviderEnabled(page, 'gemini', true);
      expect(await saved(page)).toBe('true');
    } finally {
      await other.close();
      await page.request.put(SETTINGS_URL, { data: { raw: original } });
    }
  });
});
