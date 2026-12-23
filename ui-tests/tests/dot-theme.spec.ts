import * as childProcess from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { expect, test } from '@jupyterlab/galata';
import type { IJupyterLabPageFixture } from '@jupyterlab/galata';

import { openPanelTab, panelId, waitForApplication } from './shared';

/**
 * A session under remote control shows a brand-coloured dot, with no halo and
 * no glow, on both theme families: --jp-brand-color2 on dark, and
 * --jp-brand-color1 on light, where brand2 falls below the 3:1 the dot needs;
 * the live-process dot keeps its green fill and halo. The difference is
 * carried entirely by the stylesheet: the panel adds
 * `jp-AiAssistantsPanel-dotRemote` to the dot for the remote-control branch
 * only, and `style/base.css` repaints that class on both the dark and the
 * light rules (ACC-COLO-266-REMOTE-DOT).
 *
 * The dot is real, not a probe element. It is drawn for the seeded "branchy"
 * project, whose fixture carries a remote-control record - a live pid and a
 * bridge id - so the panel takes the same branch it takes in production. A
 * launched session cannot stand in for it: the suite's assistants are shell
 * stubs, and the record that marks a session remote-controlled is Claude's own
 * to write.
 *
 * The live-dot guard strips the remote class in the page and reads the same
 * element again: the green fill and the glow must come back unchanged, which
 * proves the remote overrides did not leak into the live-process styling and
 * that this spec can tell the two states apart.
 */
test.use({ autoGoto: false, waitForApplication });

const PANEL = `#${panelId('claude')}`;
const DOT = '.jp-AiAssistantsPanel-dot';
const REMOTE = 'jp-AiAssistantsPanel-dotRemote';

/** The wide project seeded by `jupyter_server_test_config.py`; a Claude row
 * that is NOT under remote control, so it must keep the placeholder. */
const WIDE_NAME =
  'a-deliberately-very-long-project-name-that-overflows-the-sidebar';

const CODEX_ROW = 'Codex branch';
const CODEX_SESSIONS =
  '/jupyterlab-ai-code-assistants-extension/providers/codex/sessions';

/** md-blue-300, --jp-brand-color2 on both stock themes. */
const BRAND = 'rgb(100, 181, 246)';
/** md-blue-700, --jp-brand-color1 on stock Light; the light fill reaches 3:1. */
const BRAND_LIGHT = 'rgb(25, 118, 210)';
/** md-green-500, the live dot's fill on both stock themes. */
const GREEN = 'rgb(76, 175, 80)';

const shotPath = (name: string): string =>
  path.join(test.info().project.outputDir, 'screenshots', `${name}.png`);

/** Dot centre minus the name text's CSS `middle` (baseline - x-height / 2)
 * and dot centre minus the row's centre, in px, read from the rendered row,
 * plus the name text's left edge and baseline inside the row. Two zero-width
 * probes in the name text give the baseline (a zero-height inline-block sits
 * on it) and the x-height (a 1ex-high one); both are removed again
 * (ACC-PANE-269-DOT-CENTRE).
 *
 * The dot is looked up in the same evaluate as the reading, and `live` strips
 * the remote class before the reading and adds it back after: a redraw
 * between two round trips would hand the reading a detached element, or a
 * new one with the class back (DEF-GUARD-414-THEME-REDRAW). */
const dotOffset = async (
  page: IJupyterLabPageFixture,
  selector: string,
  live: boolean
): Promise<{ text: number; row: number; name: number[] }> =>
  await page.evaluate(
    ({ selector, live, remote }) => {
      const el = document.querySelector(selector)!;
      if (live) {
        el.classList.remove(remote);
      }
      const row = el.closest('.jp-AiAssistantsPanel-row')!;
      const text = row.querySelector('.jp-AiAssistantsPanel-nameText')!;
      const rowBox = row.getBoundingClientRect();
      const nameBox = text.getBoundingClientRect();
      const probe = (height: string): DOMRect => {
        const span = document.createElement('span');
        span.style.cssText = `display:inline-block;width:0;height:${height}`;
        text.appendChild(span);
        const box = span.getBoundingClientRect();
        span.remove();
        return box;
      };
      const baseline = probe('0').bottom;
      const exHeight = probe('1ex').height;
      const svg = el.querySelector('svg')!.getBoundingClientRect();
      const centre = svg.top + svg.height / 2;
      if (live) {
        el.classList.add(remote);
      }
      return {
        text: centre - (baseline - exHeight / 2),
        row: centre - (rowBox.top + rowBox.height / 2),
        name: [nameBox.left - rowBox.left, baseline - rowBox.top]
      };
    },
    { selector, live, remote: REMOTE }
  );

test('the remote-control dot is the brand colour with no halo, and the live dot keeps its green glow', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const panel = page.locator(PANEL);
  await expect(panel).toBeVisible();
  // The cold-load veil clears within the refresh spin floor; wait it out so
  // the screenshots below show the settled panel rather than a dimmed one.
  await expect(panel.locator('.jp-AiAssistantsPanel-loading')).toBeHidden();

  const row = panel
    .locator('.jp-AiAssistantsPanel-row', { hasText: 'branchy' })
    .first();
  await expect(row).toBeVisible({ timeout: 15000 });
  const dot = row.locator(DOT).first();
  await expect(dot).toBeVisible({ timeout: 30000 });

  // The remote class is what separates this dot from the live-process one.
  await expect(dot).toHaveClass(/jp-AiAssistantsPanel-dotRemote/);
  // The halo circle is hidden, so it has no bounding box at all.
  const halo = dot.locator('.jp-AiAssistantsPanel-dotHalo');
  expect(await halo.boundingBox()).toBeNull();

  const read = async () =>
    await dot.evaluate(el => ({
      isLight: document.body.getAttribute('data-jp-theme-light'),
      filter: getComputedStyle(el).filter,
      fill: getComputedStyle(
        el.querySelector('.jp-AiAssistantsPanel-dotGlyph') as Element
      ).fill
    }));

  // The live-dot guard: drop the remote class, read the element, then put it
  // back so the next theme sees the remote dot again.
  const readAsLive = async () => {
    const live = await dot.evaluate(el => {
      el.classList.remove('jp-AiAssistantsPanel-dotRemote');
      return {
        filter: getComputedStyle(el).filter,
        fill: getComputedStyle(
          el.querySelector('.jp-AiAssistantsPanel-dotGlyph') as Element
        ).fill
      };
    });
    await dot.evaluate((el, cls) => el.classList.add(cls), REMOTE);
    return live;
  };

  await page.theme.setTheme('JupyterLab Dark');
  const dark = await read();
  expect(dark.isLight).toBe('false');
  // The brand colour is the same token on both stock themes, and there is no
  // glow in either.
  expect(dark.fill).toBe(BRAND);
  expect(dark.filter).toBe('none');
  await panel.screenshot({ path: shotPath('remote-dot-dark') });

  const darkLive = await readAsLive();
  expect(darkLive.fill).toBe(GREEN);
  // One pass, in the dot's own colour - the live dot is untouched.
  expect(darkLive.filter.match(/drop-shadow/g)).toHaveLength(1);
  expect(darkLive.filter).toContain(GREEN);

  await page.theme.setTheme('JupyterLab Light');
  const light = await read();
  expect(light.isLight).toBe('true');
  expect(light.fill).toBe(BRAND_LIGHT);
  expect(light.filter).toBe('none');
  await panel.screenshot({ path: shotPath('remote-dot-light') });

  const lightLive = await readAsLive();
  expect(lightLive.fill).toBe(GREEN);
  // Three mint passes: the live dot's light-theme glow is untouched too.
  expect(lightLive.filter.match(/drop-shadow/g)).toHaveLength(3);

  // The remote state belongs to the assistant's store, not to this page: a
  // frontend reload re-reads the same seeded record and must draw the same
  // mark. JupyterLab Light is the stock default, so the reloaded page is on
  // the light theme whether or not the in-run theme change was persisted.
  await page.reload();
  await page.locator('#jupyterlab-splash').waitFor({ state: 'detached' });
  await page.locator('.jp-LabShell').first().waitFor({ state: 'visible' });
  await expect(page.locator('body')).toHaveAttribute(
    'data-jp-theme-light',
    'true',
    { timeout: 30000 }
  );
  await openPanelTab(page, 'claude');
  await expect(panel).toBeVisible();
  await expect(panel.locator('.jp-AiAssistantsPanel-loading')).toBeHidden();
  await expect(row).toBeVisible({ timeout: 15000 });
  await expect(dot).toBeVisible({ timeout: 30000 });
  await expect(dot).toHaveClass(/jp-AiAssistantsPanel-dotRemote/);

  const reloaded = await read();
  expect(reloaded.isLight).toBe('true');
  expect(reloaded.fill).toBe(BRAND_LIGHT);
  expect(reloaded.filter).toBe('none');
  await panel.screenshot({ path: shotPath('remote-dot-reload-light') });
});

/**
 * The remote control dot sits on the centre of its 24px row cell; the
 * live-process dot sits on the name text's CSS `middle`, the point
 * `vertical-align: middle` aligns to, which lies below the row centre by an
 * amount that changes with the font (ACC-PANE-269-DOT-CENTRE). The remote dot
 * is measured as drawn and the live-process styling by stripping the remote
 * class from the same element, on both theme families, at the default UI font
 * size and two steps up through JupyterLab's own increase-UI-font-size
 * command.
 */
test('ACC-PANE-269-DOT-CENTRE - the remote dot is on the row centre and the live dot on the name text at both themes and font sizes', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const panel = page.locator(PANEL);
  await expect(panel).toBeVisible();
  await expect(panel.locator('.jp-AiAssistantsPanel-loading')).toBeHidden();
  const row = panel
    .locator('.jp-AiAssistantsPanel-row')
    .filter({
      has: page.locator('.jp-AiAssistantsPanel-nameText', {
        hasText: /^branchy$/
      })
    })
    .first();
  const dot = row.locator(DOT).first();
  await expect(dot).toHaveClass(/jp-AiAssistantsPanel-dotRemote/, {
    timeout: 30000
  });
  // The row's identity across a redraw, for the page-side reads below.
  const dotSelector = `${PANEL} .jp-AiAssistantsPanel-row[data-encoded-path="${await row.getAttribute('data-encoded-path')}"] ${DOT}`;

  // Every theme load hides and shows the app (apputils thememanager.js), and
  // the show refreshes this panel, which redraws every row when the listing
  // answers and none when it fails. The Refresh button spins until then, so
  // each step waits for that spin, watched from before the step, to end
  // (DEF-GUARD-414-THEME-REDRAW).
  const refresh = panel.locator('button[title="Refresh"]');
  const settle = async (step: () => Promise<unknown>) => {
    await expect(refresh).not.toHaveClass(/jp-mod-spinning/);
    const spin = await refresh.evaluateHandle(button => ({
      done: new Promise<void>(resolve => {
        new MutationObserver((records, observer) => {
          if (
            records.some(r => r.oldValue?.includes('jp-mod-spinning')) &&
            !button.classList.contains('jp-mod-spinning')
          ) {
            observer.disconnect();
            resolve();
          }
        }).observe(button, {
          attributeFilter: ['class'],
          attributeOldValue: true
        });
      })
    }));
    await step();
    await spin.evaluate(s => s.done);
  };

  const uiFontSize = async () =>
    parseFloat(
      await page.evaluate(() =>
        getComputedStyle(document.documentElement).getPropertyValue(
          '--jp-ui-font-size1'
        )
      )
    );
  // Both boxes in one evaluate, for the reason dotOffset gives; `live` keeps
  // the remote class off for the screenshot.
  const crop = async (name: string, live: boolean) => {
    const clip = await page.evaluate(
      ({ selector, live, remote }) => {
        const el = document.querySelector(selector)!;
        if (live) {
          el.classList.remove(remote);
        }
        const box = el.getBoundingClientRect();
        const rowBox = el
          .closest('.jp-AiAssistantsPanel-row')!
          .getBoundingClientRect();
        return { x: box.x - 4, y: rowBox.y, width: 48, height: rowBox.height };
      },
      { selector: dotSelector, live, remote: REMOTE }
    );
    await page.screenshot({ path: shotPath(name), clip });
    if (live) {
      await dot.evaluate((el, cls) => el.classList.add(cls), REMOTE);
    }
  };

  const results: Record<string, { text: number; row: number; name: number[] }> =
    {};
  for (const step of [0, 2]) {
    for (let i = 0; i < step; i++) {
      const before = await uiFontSize();
      await settle(() =>
        page.evaluate(async () => {
          await (window as any).jupyterapp.commands.execute(
            'apputils:incr-font-size',
            { key: 'ui-font-size1' }
          );
        })
      );
      await expect.poll(uiFontSize).toBe(before + 1);
    }
    for (const theme of ['JupyterLab Dark', 'JupyterLab Light']) {
      await settle(() => page.theme.setTheme(theme));
      const at = `${theme} ${await uiFontSize()}px`;
      results[`remote ${at}`] = await dotOffset(page, dotSelector, false);
      if (step === 0) {
        await crop(`align-remote-${theme.split(' ')[1].toLowerCase()}`, false);
      }
      results[`live ${at}`] = await dotOffset(page, dotSelector, true);
      if (step === 0) {
        await crop(`align-live-${theme.split(' ')[1].toLowerCase()}`, true);
      }
    }
  }
  console.log(`ACC-PANE-269-DOT-CENTRE ${JSON.stringify(results)}`);
  for (const [at, { text, row: cell }] of Object.entries(results)) {
    // Each dot against its own reference: remote the row, live the text.
    const offset = at.startsWith('remote ') ? cell : text;
    expect(Math.abs(offset), at).toBeLessThanOrEqual(0.5);
  }
});

/**
 * The remote mark belongs to the project Claude reports as remote-controlled,
 * not to the Claude panel as a whole. The panel can draw one project in more
 * than one section (Recent, then All), so every copy of that project's row is
 * checked and no page-wide count is asserted; the wide project, which the
 * fixture leaves alone, must keep the placeholder that reserves the dot's
 * column.
 */
test('the remote mark is drawn on the remote project rows only', async ({
  page
}) => {
  await page.goto();
  await openPanelTab(page, 'claude');

  const panel = page.locator(PANEL);
  await expect(panel).toBeVisible();

  const branchyRows = panel.locator('.jp-AiAssistantsPanel-row').filter({
    has: page.locator('.jp-AiAssistantsPanel-nameText', {
      hasText: /^branchy$/
    })
  });
  await expect(branchyRows.first()).toBeVisible({ timeout: 15000 });
  const branchyCount = await branchyRows.count();
  expect(branchyCount).toBeGreaterThan(0);
  for (let i = 0; i < branchyCount; i++) {
    await expect(branchyRows.nth(i).locator(DOT)).toHaveClass(
      /jp-AiAssistantsPanel-dotRemote/
    );
  }

  const wideRow = panel
    .locator('.jp-AiAssistantsPanel-row')
    .filter({
      has: page.locator('.jp-AiAssistantsPanel-nameText', {
        hasText: new RegExp(`^${WIDE_NAME}$`)
      })
    })
    .first();
  await expect(wideRow).toBeVisible({ timeout: 15000 });
  // The placeholder, not a dot: this project has no live process and no
  // remote-control record, and the two states are drawn by different classes.
  await expect(
    wideRow.locator('.jp-AiAssistantsPanel-dotPlaceholder')
  ).toBeVisible();
  await expect(wideRow.locator(DOT)).toHaveCount(0);
  await expect(wideRow.locator(`.${REMOTE}`)).toHaveCount(0);
});

/**
 * Codex is the one provider whose liveness is a real process check:
 * `live_cwds()` scans /proc for a process whose comm is "codex" and whose cwd
 * is the project. The suite's codex binary is a stub that `which` finds, not a
 * running conversation, so the test provides the process itself - a copy of
 * sleep under the name the scan matches - and then reads the dot the panel
 * draws for it.
 *
 * The dot is the live-process one on both theme families: green, with the
 * halo the remote dot hides and the glow the dark and light rules cast. The
 * spawned process is killed and its directory removed in a `finally` so a
 * failing assertion cannot leave a live-looking Codex row behind for the next
 * spec.
 */
test('a live Codex process keeps the green dot and its halo on both themes', async ({
  page
}) => {
  await page.goto();

  // The fixture, asserted rather than assumed: this is the row the process
  // below will light.
  const listing = await page.request.get(CODEX_SESSIONS);
  expect(listing.ok()).toBe(true);
  const seeded = (
    (await listing.json()).sessions as Array<Record<string, any>>
  ).find(row => row.name === CODEX_ROW);
  expect(seeded).toBeTruthy();
  const projectPath = String(seeded!.project_path);
  expect(projectPath.endsWith('codex-branch')).toBe(true);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'galata-codex-'));
  const binary = path.join(dir, 'codex');
  fs.copyFileSync('/bin/sleep', binary);
  fs.chmodSync(binary, 0o755);
  const child = childProcess.spawn(binary, ['600'], {
    cwd: projectPath,
    stdio: 'ignore'
  });
  child.on('error', error => {
    console.error('the codex stub failed to spawn', error);
  });
  try {
    await expect
      .poll(
        async () => {
          const response = await page.request.get(CODEX_SESSIONS);
          if (!response.ok()) {
            return false;
          }
          const rows = (await response.json()).sessions as Array<
            Record<string, any>
          >;
          return rows.some(row => row.name === CODEX_ROW && row.live === true);
        },
        { timeout: 15000 }
      )
      .toBe(true);

    await openPanelTab(page, 'codex');
    const panel = page.locator('#' + panelId('codex'));
    await expect(panel).toBeVisible();
    await expect(panel.locator('.jp-AiAssistantsPanel-loading')).toBeHidden();
    // The panel's state may predate the spawned process; Refresh reads the
    // store again instead of waiting out the 30s poll.
    await panel.locator('button[title="Refresh"]').click();

    const row = panel
      .locator('.jp-AiAssistantsPanel-row')
      .filter({
        has: page.locator('.jp-AiAssistantsPanel-nameText', {
          hasText: new RegExp(`^${CODEX_ROW}$`)
        })
      })
      .first();
    await expect(row).toBeVisible({ timeout: 15000 });
    const dot = row.locator(DOT).first();
    await expect(dot).toBeVisible({ timeout: 40000 });

    // A live dot is never the remote-control one, and it announces which
    // assistant is running.
    await expect(dot).not.toHaveClass(/jp-AiAssistantsPanel-dotRemote/);
    await expect(dot).toHaveAttribute(
      'title',
      'A Codex session is active in this project'
    );
    await expect(dot).toHaveAttribute(
      'aria-label',
      'A Codex session is active in this project'
    );

    const read = async () =>
      await dot.evaluate(el => ({
        isLight: document.body.getAttribute('data-jp-theme-light'),
        filter: getComputedStyle(el).filter,
        fill: getComputedStyle(
          el.querySelector('.jp-AiAssistantsPanel-dotGlyph') as Element
        ).fill,
        halo: (() => {
          const box = (
            el.querySelector('.jp-AiAssistantsPanel-dotHalo') as Element
          ).getBoundingClientRect();
          return [Math.round(box.width), Math.round(box.height)];
        })()
      }));

    await page.theme.setTheme('JupyterLab Dark');
    const dark = await read();
    expect(dark.isLight).toBe('false');
    expect(dark.fill).toBe(GREEN);
    // One pass, in the dot's own colour - the live dot untouched.
    expect(dark.filter.match(/drop-shadow/g)).toHaveLength(1);
    expect(dark.filter).toContain(GREEN);
    // The 8px disc behind the 6px light is on screen, not hidden as it is on
    // the remote dot.
    expect(dark.halo).toEqual([8, 8]);
    await panel.screenshot({ path: shotPath('live-dot-dark') });

    await page.theme.setTheme('JupyterLab Light');
    const light = await read();
    expect(light.isLight).toBe('true');
    expect(light.fill).toBe(GREEN);
    // Three mint passes: the light theme's glow, also untouched.
    expect(light.filter.match(/drop-shadow/g)).toHaveLength(3);
    expect(light.filter).toContain('rgb(165, 214, 167)');
    expect(light.halo).toEqual([8, 8]);
    await panel.screenshot({ path: shotPath('live-dot-light') });
  } finally {
    child.kill('SIGKILL');
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
