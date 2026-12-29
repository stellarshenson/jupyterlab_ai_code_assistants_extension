import { JupyterFrontEnd } from '@jupyterlab/application';
import {
  Clipboard,
  Dialog,
  InputDialog,
  Notification
} from '@jupyterlab/apputils';
import { IDefaultFileBrowser } from '@jupyterlab/filebrowser';
import { ServerConnection } from '@jupyterlab/services';
import { ITerminalTracker } from '@jupyterlab/terminal';
import { IColourfulTabs } from '@stellarshenson/jupyterlab-colourful-tab-extension';
import {
  LabIcon,
  MenuSvg,
  closeIcon,
  copyIcon,
  editIcon,
  folderIcon,
  terminalIcon
} from '@jupyterlab/ui-components';
import { TranslationBundle, nullTranslator } from '@jupyterlab/translation';
import { CommandRegistry } from '@lumino/commands';
import { UUID } from '@lumino/coreutils';
import { Message } from '@lumino/messaging';
import { Menu, Widget } from '@lumino/widgets';

import { ColourStore } from './colour';
import { dialogRenderer } from './dialogs';
import { branchMenuLabel, shortSessionId } from './labels';
import {
  addIcon,
  branchIcon,
  cleanupIcon,
  filterIcon,
  providerIcon,
  refreshIcon,
  removeIcon,
  shieldIcon,
  starFilledIcon,
  statusDotIcon,
  switchIcon
} from './icons';
import {
  DEFAULT_RECENT_LIMIT,
  MAX_RECENT_LIMIT,
  MIN_RECENT_LIMIT
} from './limits';
import {
  IResolvedLaunchMode,
  resolveLaunchMode,
  resolvedLaunchModeEntry
} from './modes';
import { showManageSessionsPopup } from './popup';
import { LOG_PREFIX } from './registry';
import {
  NO_CONNECTION,
  errorMessage,
  isNetworkError,
  isRequestTimeout,
  isResponseStatus,
  requestProvider,
  withQuery
} from './request';
import { TerminalManager, beginSpinner, endSpinner } from './terminals';
import {
  IBranch,
  IBranchesResponse,
  ICleanupResponse,
  IDeleteSessionsResponse,
  IFavouriteResponse,
  IForkResponse,
  IRenameResponse,
  ILaunchArgvResponse,
  ILaunchMode,
  ILaunchRequest,
  IProviderDescriptor,
  IProviderHooks,
  IRemoveResponse,
  ISession,
  ISessionsListResponse,
  ISwitchResponse
} from './types';

// Rows refresh on this cadence. It is also what refreshes whatever roster the
// server caches for the context menu, so raising it past the server's cache
// horizon leaves that snapshot stale at every menu open.
const POLL_INTERVAL_MS = 30_000;
/** How long the context menu waits for fresh branch and colour state before
 * opening on what it already has.
 *
 * A right-click that shows nothing for longer than this reads as a lost click,
 * and the retry costs more than the wait: a second click supersedes the first,
 * so the menu never opens at all and the budget starts again. Listing branches
 * can spawn the assistant's own CLI, measured at ~320 ms, so this is roughly
 * 2.5x the honest work - and a fetch that loses is kept for the next open
 * rather than thrown away, so losing costs one degraded menu, not the branch
 * submenus for good. */
const MENU_STATE_BUDGET_MS = 800;
/** Minimum visible spin on a manual refresh. `_fetch` is filesystem-fast, so
 * without a floor the spinner shows for a frame and the click reads as
 * "nothing happened". */
const REFRESH_SPIN_FLOOR_MS = 500;
/** Conversations listed inline in a branch submenu before the popup takes over. */
const INLINE_BRANCH_LIMIT = 5;
/** Command id of the sibling extension that spawns a shell-less terminal on a
 * bare argv, with args `{argv, cwd}`. That string IS the coupling: the sibling
 * exports no token, so its absence is something to ask the command registry
 * about at click time rather than a build-time dependency (ACC-LNCH-155). */
const BASIC_TERMINAL_LAUNCH = 'basic-terminal:launch';

type SectionKey = 'favourites' | 'recent' | 'all';

/** What a delete says about the conversations the server kept because a live
 * terminal runs them (ACC-SESS-57); empty when it kept none. */
function keptCopy(liveIds: string[] | undefined): string {
  const kept = liveIds?.length ?? 0;
  if (kept === 0) {
    return '';
  }
  return kept === 1
    ? 'One conversation was kept, because a live terminal runs it.'
    : `${kept} conversations were kept, because live terminals run them.`;
}

/** The Clean Up outcome when the server kept conversations because a live
 * terminal runs them (ACC-SESS-270-LIVE-WARN): each kept conversation by its
 * short id, so the terminal that holds it can be found. */
function keptWarningCopy(liveIds: string[], prefix?: string): string {
  const shortIds = liveIds.map(id => shortSessionId(id, prefix)).join(', ');
  return liveIds.length === 1
    ? `One conversation was kept, because a live terminal runs it: ${shortIds}.`
    : `${liveIds.length} conversations were kept, because live terminals run them: ${shortIds}.`;
}

export type PresentationMode = 'name' | 'path';

export const DEFAULT_PRESENTATION_MODE: PresentationMode = 'name';

const SECTION_LABELS: Record<SectionKey, string> = {
  favourites: 'Favorites',
  recent: 'Recent',
  all: 'All'
};

const DEFAULT_EXPANDED: Record<SectionKey, boolean> = {
  favourites: true,
  recent: true,
  all: true
};

/** Widget id for one provider's panel - what the layout restorer keys on. */
export function panelWidgetId(providerId: string): string {
  return `jupyterlab-ai-code-assistants-${providerId}`;
}

/** Command id for one provider's action. Namespaced per provider, so two
 * panels never collide in a shared registry. */
export function commandId(providerId: string, action: string): string {
  return `ai-code-assistants:${providerId}:${action}`;
}

/** Command ids of the two items in a panel header's context menu. The plugin
 * registers them once, on the application registry, because the settings they
 * write are shared by every panel. */
export const SYNC_FILE_BROWSER_COMMAND =
  'ai-code-assistants:toggle-file-browser-sync';
export const MOVE_PANELS_COMMAND = 'ai-code-assistants:move-panels';

/** The file browser moves of every panel, one after another in the order
 * their opens finished. JupyterLab's command asks the server about a folder
 * before it changes to it, so two moves that overlapped were applied in the
 * order the answers arrived, and the file browser could end on the session
 * opened first. */
let fileBrowserMoves: Promise<void> = Promise.resolve();
/** The session opens of every panel, numbered in click order, and the number
 * of the newest one whose move ran. An open that finishes after the open of a
 * later click does not move the file browser, so it ends on the folder of the
 * newest click that opened (DEF-PANE-343). The same counter orders the writes
 * that decide a project's current conversation: a row click, an explicit
 * switch, a fork and a New Session (+) each take a number, and a row click
 * posts its deferred switch only while it is the newest (DEF-PANE-349,
 * DEF-PANE-355). */
let openClicks = 0;
let movedClick = 0;

function loadExpanded(storageKey: string): Record<SectionKey, boolean> {
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) {
      return { ...DEFAULT_EXPANDED };
    }
    const parsed = JSON.parse(raw);
    const read = (key: SectionKey): boolean =>
      typeof parsed?.[key] === 'boolean' ? parsed[key] : DEFAULT_EXPANDED[key];
    return {
      favourites: read('favourites'),
      recent: read('recent'),
      all: read('all')
    };
  } catch (_err) {
    return { ...DEFAULT_EXPANDED };
  }
}

function saveExpanded(
  storageKey: string,
  state: Record<SectionKey, boolean>
): void {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(state));
  } catch (_err) {
    // localStorage unavailable (private mode, quota) - ignore.
  }
}

/**
 * One assistant's sessions panel.
 *
 * Layout, filtering, polling, menus, the popup and the launch flow are shared
 * by every provider. Everything that differs enters through the descriptor's
 * capability flags or through the provider's hooks - this class never asks
 * which assistant it is rendering.
 */
export class AssistantSessionsPanel extends Widget {
  constructor(options: AssistantSessionsPanel.IOptions) {
    super();
    this._app = options.app;
    this._descriptor = options.descriptor;
    this._hooks = options.hooks ?? {};
    this._trans =
      options.trans ??
      nullTranslator.load('jupyterlab_ai_code_assistants_extension');
    this._serverSettings = options.app.serviceManager.serverSettings;
    this.setRoot(options.rootDir, options.deleteToTrash !== false);
    this._fileBrowser = options.fileBrowser ?? null;
    this._expandedKey = `jupyterlab_ai_code_assistants_extension:${this._descriptor.id}:expanded`;
    this._expanded = loadExpanded(this._expandedKey);

    this._colours = new ColourStore(this._descriptor.id, this._serverSettings);
    this._terminals = new TerminalManager({
      app: options.app,
      descriptor: this._descriptor,
      colourStore: this._colours,
      terminalTracker: options.terminalTracker ?? null,
      colourfulTabs: options.colourfulTabs ?? null,
      serverSettings: this._serverSettings,
      trans: this._trans
    });

    this.id = panelWidgetId(this._descriptor.id);
    this.title.icon = providerIcon(
      this._descriptor.iconName,
      this._descriptor.iconSvg
    );
    this.title.caption = this._descriptor.panelTitle;
    this.addClass('jp-AiAssistantsPanel');
    this.node.dataset.provider = this._descriptor.id;

    this._buildShell();
    this._setupCommands();
    // Tinting runs from startup, not from the first time the panel is shown -
    // the widget is constructed at activation whether or not the user ever
    // opens the panel.
    this._terminals.startColourLoop();
    void this._colours.load();
  }

  get descriptor(): IProviderDescriptor {
    return this._descriptor;
  }

  dispose(): void {
    document.removeEventListener('pointerup', this._onRelease, true);
    document.removeEventListener('pointercancel', this._onRelease, true);
    this._stopPolling();
    // Disabling a provider must leave its running terminals alive and only
    // drop the tint this panel applied.
    void this._terminals.clearColours();
    this._terminals.dispose();
    super.dispose();
  }

  /** Read the list again. Only a click on the Refresh button turns its icon
   * (DEF-PANE-426-REFRESH-SPIN). */
  refresh(clicked = false): void {
    // The veil covers the whole panel, header included, so raising it on a
    // re-show scrims rows that are already on screen and blocks the filter and
    // the refresh button for the length of the floor below. Only a COLD load
    // has nothing to show; every other refresh leaves the list live.
    if (this._sessions === null) {
      this._setLoading(true);
    }
    const click = clicked ? ++this._refreshClicks : 0;
    if (clicked) {
      this._setRefreshSpinning(true);
    }
    // The floor makes a quick answer visible as a turn.
    const minSpin = new Promise<void>(resolve =>
      window.setTimeout(resolve, REFRESH_SPIN_FLOOR_MS)
    );
    Promise.all([
      this._fetch().catch(err => this._showError(err)),
      minSpin
    ]).finally(() => {
      // Only the newest click stops the icon (DEF-PANE-427-REFRESH-TWICE).
      if (clicked && click === this._refreshClicks) {
        this._setRefreshSpinning(false);
      }
      this._setLoading(false);
    });
  }

  /** Label rows by name (the session name the assistant records) or by path. */
  setPresentationMode(mode: PresentationMode): void {
    if (this._presentationMode === mode) {
      return;
    }
    this._presentationMode = mode;
    this._render();
  }

  /** How many rows the Recent section displays. */
  setRecentLimit(n: number): void {
    const clamped = Math.max(
      MIN_RECENT_LIMIT,
      Math.min(MAX_RECENT_LIMIT, Math.floor(n))
    );
    if (this._recentLimit === clamped) {
      return;
    }
    this._recentLimit = clamped;
    this._render();
  }

  /** Current values of this provider's launch modes, read from settings. Each
   * key is an `ILaunchMode.id` in the assistant's own terminology. */
  setModes(modes: Record<string, boolean>): void {
    this._modes = { ...modes };
    // Menu labels are lazy and re-read this on every open; the button's title
    // is a written string, so it has to be rewritten here. The glyph needs no
    // such hook - it is always "+", whatever mode is armed (DEF-112).
    this._renameNewButton?.();
  }

  setColouredTabs(on: boolean): void {
    this._colouredTabs = on;
    this._terminals.setColouredTabs(on);
  }

  /** Whether opening a session moves the file browser to its project folder. */
  setSyncFileBrowser(on: boolean): void {
    this._syncFileBrowser = on;
  }

  protected onAfterShow(_msg: Message): void {
    this.refresh();
    this._startPolling();
  }

  protected onBeforeHide(_msg: Message): void {
    this._stopPolling();
  }

  protected onCloseRequest(msg: Message): void {
    this._stopPolling();
    super.onCloseRequest(msg);
  }

  // ------------------------------------------------------------------ shell

  private _buildShell(): void {
    const root = this.node;
    root.innerHTML = '';

    const header = document.createElement('div');
    header.className = 'jp-AiAssistantsPanel-header';

    const title = document.createElement('span');
    title.className = 'jp-AiAssistantsPanel-title';
    title.textContent = this._descriptor.panelTitle;
    header.appendChild(title);
    // The header has a context menu of its own, for the settings every panel
    // shares. It replaces the browser's menu here.
    header.addEventListener('contextmenu', e => {
      e.preventDefault();
      this._openHeaderMenu(e.clientX, e.clientY);
    });

    const newBtn = document.createElement('button');
    newBtn.className = 'jp-AiAssistantsPanel-iconButton';
    // The title is a static string - the folder is deliberately NOT named
    // (a path five levels deep makes a tooltip unreadable) and nor is the
    // provider (the panel's own tab says which assistant this is) - plus the
    // armed-mode suffix: with a mode in force the variants suppress themselves
    // and this button LAUNCHES on click instead of dropping a menu, so without
    // the suffix the one surface that starts an approval-free session is the
    // only one that never says so (DEF-36, DEF-113, DEF-114).
    // Disabled, not silent, while the server root is unknown (a panel docked
    // before the first status roster, DEF-132): a healthy-looking button that
    // does nothing on click cannot be diagnosed by the user. `setRoot` re-runs
    // this once the root lands, so the state is data-driven, not timed.
    const nameNewButton = (): void => {
      newBtn.disabled = !this._rootDir;
      newBtn.title = this._rootDir
        ? this._trans.__(
            'New session in current folder%1',
            this._variantSuffix()
          )
        : this._trans.__('Waiting for the server root');
    };
    // Focus as well as hover, or the icon-only button's accessible name is the
    // generic one for everybody not using a mouse.
    newBtn.addEventListener('pointerenter', nameNewButton);
    newBtn.addEventListener('focus', nameNewButton);
    // Held so `setModes` can re-title it. The shell is built before settings
    // arrive, so the title written here can only ever say "no mode in force";
    // a user who never hovers or focuses the button would keep reading that
    // after turning an approval-free mode on (DEF-38).
    this._renameNewButton = nameNewButton;
    nameNewButton();
    // The glyph is always "+", whatever mode is armed (DEF-112): the shield
    // marks the menu ENTRIES that skip approval, while the button that offers
    // or launches stays neutral - an armed mode is still named in the title
    // above, so the launch never goes unnamed.
    addIcon.element({ container: newBtn });
    newBtn.addEventListener('click', () => {
      // With a mode in force the variant items suppress themselves, leaving a
      // dropdown with one entry - two clicks for its only outcome. Do it.
      if (this._visibleVariantCount() === 0) {
        void this._newSession();
        return;
      }
      // Drop the menu just below the button, left-aligned with it.
      const rect = newBtn.getBoundingClientRect();
      this._newSessionMenu.open(rect.left, rect.bottom);
    });
    header.appendChild(newBtn);

    const filterBtn = document.createElement('button');
    filterBtn.className = 'jp-AiAssistantsPanel-iconButton';
    filterBtn.title = this._trans.__('Filter sessions');
    // The pressed state is drawn with a class, which says nothing to a screen
    // reader; the filter bar starts hidden, so this starts false.
    filterBtn.setAttribute('aria-pressed', 'false');
    filterIcon.element({ container: filterBtn });
    filterBtn.addEventListener('click', () => this._toggleFilterBar());
    header.appendChild(filterBtn);
    this._filterBtn = filterBtn;

    const refreshBtn = document.createElement('button');
    refreshBtn.className = 'jp-AiAssistantsPanel-iconButton';
    refreshBtn.title = this._trans.__('Refresh');
    refreshIcon.element({ container: refreshBtn });
    refreshBtn.addEventListener('click', () => this.refresh(true));
    header.appendChild(refreshBtn);
    this._refreshBtn = refreshBtn;

    // Input and its clear button share a wrapper so the button can sit inside
    // the field's right edge. The wrapper carries the hidden toggle, so the
    // button never outlives the input it belongs to.
    const searchWrap = document.createElement('div');
    searchWrap.className = 'jp-AiAssistantsPanel-searchWrap';
    // Hidden by default; the filter button reveals it. The `hidden` attribute
    // toggles `display: none` via the user-agent stylesheet, so the wrapper's
    // `display: flex` must not override it (see base.css).
    searchWrap.hidden = true;

    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'jp-AiAssistantsPanel-search';
    search.placeholder = this._trans.__('Filter sessions...');
    search.setAttribute('aria-label', this._trans.__('Filter sessions'));
    search.spellcheck = false;
    search.addEventListener('input', () => {
      this._filter = search.value;
      this._syncSearchClear();
      this._render();
    });
    this._searchEl = search;

    const searchClear = document.createElement('button');
    searchClear.className = 'jp-AiAssistantsPanel-searchClear';
    searchClear.title = this._trans.__('Clear filter');
    searchClear.hidden = true;
    closeIcon.element({ container: searchClear });
    searchClear.addEventListener('click', () => {
      this._filter = '';
      search.value = '';
      this._syncSearchClear();
      this._render();
      // Clearing is a step in filtering, not the end of it - keep the caret in
      // the field so the next query can be typed straight away.
      search.focus();
    });
    this._searchClearEl = searchClear;

    searchWrap.appendChild(search);
    searchWrap.appendChild(searchClear);
    this._searchWrapEl = searchWrap;

    const body = document.createElement('div');
    body.className = 'jp-AiAssistantsPanel-body';

    // Refresh veil, shown only during an explicit refresh. It lives on the
    // root (not the body) so `_render` - which wipes the body - never removes
    // it.
    const loading = document.createElement('div');
    loading.className = 'jp-AiAssistantsPanel-loading';
    loading.hidden = true;
    const loadingSpinner = document.createElement('div');
    loadingSpinner.className =
      'jp-aiAssistants-spinner jp-AiAssistantsPanel-loadingSpinner';
    loading.appendChild(loadingSpinner);

    // Inline error strip - a failed poll reports here and keeps retrying,
    // rather than tearing the panel down or raising a modal that would also
    // interrupt the other providers' panels.
    const error = document.createElement('div');
    error.className = 'jp-AiAssistantsPanel-error';
    // Announced politely, so a failure a sighted user reads in red is not
    // silent for a screen-reader user.
    error.setAttribute('role', 'status');
    error.hidden = true;

    root.appendChild(header);
    root.appendChild(searchWrap);
    root.appendChild(error);
    root.appendChild(body);
    root.appendChild(loading);

    this._bodyEl = body;
    this._loadingEl = loading;
    this._errorEl = error;

    // A row drawn again between the press and the release of a click loses
    // the click: the browser sends it to the list the two rows share, not to
    // the row (DEF-PANE-346). A redraw asked for while a button is pressed in
    // the list waits until that click has been sent.
    body.addEventListener('pointerdown', () => {
      this._pressed = true;
    });
    document.addEventListener('pointerup', this._onRelease, true);
    document.addEventListener('pointercancel', this._onRelease, true);
  }

  /** The press in the list has ended. The click it sends is dispatched in the
   * same task as this release, so the waiting redraw runs in the next one. */
  private _onRelease = (): void => {
    if (!this._pressed) {
      return;
    }
    this._pressed = false;
    window.setTimeout(() => {
      if (this._redrawWaits && !this.isDisposed) {
        this._render();
      }
    }, 0);
  };

  /** Show / hide the filter input. Hiding also clears the active filter, so
   * the user never returns to an "invisible" filter narrowing the rows. */
  private _toggleFilterBar(): void {
    if (!this._searchEl || !this._searchWrapEl) {
      return;
    }
    const show = this._searchWrapEl.hidden;
    this._searchWrapEl.hidden = !show;
    if (this._filterBtn) {
      this._filterBtn.classList.toggle('jp-mod-active', show);
      this._filterBtn.setAttribute('aria-pressed', String(show));
    }
    if (show) {
      this._searchEl.focus();
    } else if (this._filter) {
      this._filter = '';
      this._searchEl.value = '';
      this._syncSearchClear();
      this._render();
    }
  }

  /** Show the clear button only while the field has text - an "x" over an
   * empty box is noise, and there is nothing to clear. */
  private _syncSearchClear(): void {
    if (this._searchClearEl) {
      this._searchClearEl.hidden = !this._searchEl?.value;
    }
  }

  /** Normalise for filter comparison: NFD-decompose, strip combining marks,
   * lowercase, and collapse separators entirely - so "foo-bar", "foo_bar",
   * "foo bar" and "Foo Bar" all compare equal as "foobar". */
  private _normalize(s: string): string {
    return s
      .normalize('NFD')
      .replace(/[̀-ͯ]/g, '')
      .toLowerCase()
      .replace(/[\s\-_./]+/g, '');
  }

  /** Fuzzy match at a 95% threshold: substring on normalised strings, with up
   * to 5% Levenshtein tolerance. For short queries the budget rounds to zero,
   * so behaviour is substring-only there; the relaxation only reaches a full
   * edit at 10+ characters. */
  private _fuzzyMatch(haystack: string, needle: string): boolean {
    if (!needle) {
      return true;
    }
    const h = this._normalize(haystack);
    const n = this._normalize(needle);
    if (!n) {
      return true;
    }
    if (h.includes(n)) {
      return true;
    }
    const tol = Math.round(n.length * 0.05);
    if (tol === 0) {
      return false;
    }
    for (let len = n.length - tol; len <= n.length + tol; len += 1) {
      if (len <= 0) {
        continue;
      }
      for (let i = 0; i + len <= h.length; i += 1) {
        if (this._levenshtein(h.slice(i, i + len), n) <= tol) {
          return true;
        }
      }
    }
    return false;
  }

  private _levenshtein(a: string, b: string): number {
    const m = a.length;
    const n = b.length;
    if (m === 0) {
      return n;
    }
    if (n === 0) {
      return m;
    }
    const dp: number[] = new Array(n + 1);
    for (let j = 0; j <= n; j += 1) {
      dp[j] = j;
    }
    for (let i = 1; i <= m; i += 1) {
      let prev = dp[0];
      dp[0] = i;
      for (let j = 1; j <= n; j += 1) {
        const tmp = dp[j];
        dp[j] =
          a[i - 1] === b[j - 1] ? prev : 1 + Math.min(prev, dp[j], dp[j - 1]);
        prev = tmp;
      }
    }
    return dp[n];
  }

  private _matchesFilter(s: ISession): boolean {
    const q = this._filter.trim();
    if (!q) {
      return true;
    }
    return (
      this._fuzzyMatch(s.name, q) || this._fuzzyMatch(this._lookupName(s), q)
    );
  }

  /** Raise or clear the full-panel refresh veil. Only the explicit refresh
   * path calls this; the background poll fetches silently so the panel never
   * flashes a spinner on its own. */
  private _setLoading(on: boolean): void {
    if (this._loadingEl) {
      this._loadingEl.hidden = !on;
    }
  }

  /** Inline, per-panel error. One provider's unreachable server must leave the
   * other panels alone, so nothing here is modal. */
  private _setInlineError(message: string | null): void {
    if (!this._errorEl) {
      return;
    }
    this._errorEl.textContent = message ?? '';
    this._errorEl.hidden = !message;
  }

  /** A polled or refreshed fetch failed. Only these two paths own a retry, so
   * only they may promise one. DEF-81: a client-side timeout means the server
   * was REACHED and did not answer in time, which is a different thing to
   * report than no connection or a refusal. */
  private _showError(err: unknown): void {
    const message = err instanceof Error ? err.message : String(err);
    this._logError(message);

    // DEF-138: the server ANSWERED, and its answer is that this assistant's
    // binary is not on the PATH the Jupyter server runs with. Blaming the
    // server names the wrong cause - the panel is docked only because no
    // roster has arrived yet, and the roster is what removes it (DEF-132).
    // The error code is matched as well as the status, because a 503 with
    // another code is NOT this.
    if (isResponseStatus(err, 503) && message === 'cli_not_found') {
      this._setInlineError(
        `\`${this._descriptor.cliBinary}\` was not found on the Jupyter ` +
          `server's PATH.`
      );
      return;
    }

    if (isNetworkError(err)) {
      this._setInlineError('No connection to the server - retrying.');
      return;
    }

    const copy = isRequestTimeout(err)
      ? 'The server is not answering - retrying.'
      : 'Could not read the sessions - retrying.';
    this._setInlineError(`${copy} ${message}`);
  }

  /** A one-shot action failed. Nothing retries it, so the copy names what did
   * not happen instead of promising a retry the poll loop alone performs. */
  private _showActionError(copy: string, err: unknown): void {
    const message = err instanceof Error ? err.message : String(err);
    this._logError(message);
    this._setInlineError(`${copy} ${errorMessage(err)}`);
  }

  /** A launch failed. This cannot go to the inline banner: most launch paths
   * refetch after a failure, and a successful `_fetch` clears the banner -
   * so the message would be painted and wiped within the same tick, leaving
   * the user with a flash. */
  private _notifyLaunchError(copy: string, err: unknown): void {
    const message = err instanceof Error ? err.message : String(err);
    this._logError(message);
    Notification.error(`${copy}: ${errorMessage(err)}`, { autoClose: 4000 });
  }

  private _logError(message: string): void {
    console.error(`${LOG_PREFIX}[${this._descriptor.id}]`, message);
  }

  // ------------------------------------------------------------------- data

  /** `keepSame`: an answer equal to what is drawn leaves the rows in place. */
  private async _fetch(keepSame = false): Promise<void> {
    // This request's place in the order. Requests answer in any order, and an
    // answer or a failure older than the answer already drawn is dropped
    // (DEF-PANE-344, DEF-PANE-407-LATE-ERROR).
    const request = ++this._fetchSent;
    // `cache: 'no-store'` so a manual refresh always re-reads the server's
    // view rather than a possibly stale browser-cached response.
    const data = await requestProvider<ISessionsListResponse>(
      this._descriptor.id,
      'sessions',
      this._serverSettings,
      { cache: 'no-store' }
    ).catch(err => {
      if (request < this._fetchDrawn) {
        return null;
      }
      throw err;
    });
    if (data === null || request < this._fetchDrawn) {
      return;
    }
    this._fetchDrawn = request;
    // A project removed at or after this listing was sent must not be drawn
    // back from the answer (DEF-PANE-351-WRITE-ORDER).
    const sessions = (data.sessions ?? []).filter(
      s => (this._removedAt.get(s.encoded_path) ?? 0) < request
    );
    this._setInlineError(null);
    // A redraw replaces every row, and the row a click is on with it
    // (DEF-PANE-370-OWN-PUSH).
    if (
      !keepSame ||
      JSON.stringify(sessions) !== JSON.stringify(this._sessions)
    ) {
      this._sessions = sessions;
      this._terminals.setSessions(this._sessions);
      this._render();
    }
    // Best-effort tinting; never let a colour failure break the fetch.
    void this._colours.load().then(() => this._terminals.reconcileColours());
  }

  private async _toggleFavourite(session: ISession): Promise<void> {
    const next = !session.favourite;
    session.favourite = next; // optimistic
    this._render();
    try {
      await requestProvider<IFavouriteResponse>(
        this._descriptor.id,
        'favourite',
        this._serverSettings,
        {
          method: 'POST',
          body: JSON.stringify({
            project_path: session.project_path,
            favourite: next
          })
        }
      );
      // A listing sent before the write may still be drawn, and a poll may
      // have replaced the row this wrote; this one is answered after the write
      // (DEF-PANE-351). When it answers what the star above drew, the rows
      // stay: the star is redrawn once.
      void this._fetch(true).catch(() => undefined);
    } catch (err) {
      session.favourite = !next; // roll back
      this._render();
      this._showActionError('Could not toggle favorite - try again.', err);
    }
  }

  private async _removeProject(session: ISession): Promise<void> {
    const name = this._lookupName(session);
    const title = `Remove from ${this._descriptor.label}`;
    // The consequence only, in two lines: the question and the outcome, then
    // the permanent-deletion refusal on its own caution line
    // (DEF-PANE-371-DIALOG-TEXT).
    const outcome = this._deleteToTrash
      ? `Remove "${name}"? Every conversation in it goes to the trash.`
      : `Remove "${name}"? Every conversation in it is deleted permanently.`;
    const caution = this._deleteToTrash
      ? 'A refused move deletes permanently.'
      : '';
    const body = new Widget();
    body.node.className = 'jp-AiAssistantsPanel-removeConfirm';
    const question = document.createElement('p');
    question.textContent = outcome;
    body.node.appendChild(question);
    if (caution) {
      const line = document.createElement('p');
      line.className = 'jp-AiAssistantsPanel-removeCaution';
      line.textContent = caution;
      body.node.appendChild(line);
    }
    const dialog = new Dialog<unknown>({
      title,
      body,
      buttons: [
        Dialog.cancelButton(),
        Dialog.warnButton({ label: this._trans.__('Remove') })
      ],
      // Cancel, explicitly. JupyterLab defaults `defaultButton` to the LAST
      // button and focuses it on attach, so omitting this handed the keyboard
      // to Remove - one Enter on a dialog that has just appeared and the
      // project history is gone (DEF-51). JupyterLab's own file browser sets
      // the same 0 on its delete, for the same reason.
      defaultButton: 0,
      renderer: dialogRenderer
    });
    // A Widget body leaves the Dialog no string to name itself from.
    dialog.node.setAttribute(
      'aria-label',
      [title, outcome, caution].filter(part => part).join(' ')
    );
    const confirm = await dialog.launch();
    if (!confirm.button.accept) {
      return;
    }

    this._removingPaths.add(session.encoded_path);
    this._render();
    try {
      await requestProvider<IRemoveResponse>(
        this._descriptor.id,
        'sessions',
        this._serverSettings,
        {
          method: 'DELETE',
          body: JSON.stringify({ encoded_path: session.encoded_path })
        }
      );
      // Drop locally; the next poll reconciles against disk.
      this._sessions = (this._sessions ?? []).filter(
        s => s.encoded_path !== session.encoded_path
      );
      // A listing sent before the delete may still be drawn (DEF-PANE-351),
      // and it carries the removed project: the number taken here marks the
      // answer for `_fetch` to drop (DEF-PANE-351-WRITE-ORDER).
      this._removedAt.set(session.encoded_path, this._fetchSent);
      void this._fetch().catch(() => undefined);
    } catch (err) {
      this._showActionError(`Could not remove "${name}" - try again.`, err);
    } finally {
      this._removingPaths.delete(session.encoded_path);
      this._render();
    }
  }

  private async _cleanupParallel(session: ISession): Promise<void> {
    // One cleanup per row at a time until its fetch, dialog and delete finish:
    // the row stays busy and unreachable, as while it is removed.
    if (this._removingPaths.has(session.encoded_path)) {
      return;
    }
    this._removingPaths.add(session.encoded_path);
    this._render();
    try {
      await this._cleanupParallelFlow(session);
    } finally {
      this._removingPaths.delete(session.encoded_path);
      this._render();
    }
  }

  private async _cleanupParallelFlow(session: ISession): Promise<void> {
    const name = this._lookupName(session);
    // Settle the branch list before the confirmation exists: the dialog is
    // built once from the list it will delete, so it never opens on the
    // polled row count and then restates, relabels or widens when the fetch
    // lands. While the fetch is pending nothing is shown. A failed fetch
    // leaves the list unknown: the row's count states the question, and the
    // removal re-reads the list when accepted.
    let fetched: IBranchesResponse | null = null;
    try {
      fetched = await this._fetchBranches(session);
    } catch {
      fetched = null;
    }
    const list = fetched?.branches ?? null;
    // The row is up to one poll old, and a second client may have cleaned the
    // project since (DEF-GUARD-96): a confirmation offering to remove zero
    // conversations, or a red Remove with zero targets, is a dead end. An
    // empty list skips the confirmation and states the empty outcome below
    // (DEF-PANE-365).
    const empty = list !== null && list.length === 0;
    const extra = list ? list.length : session.extra_sessions;
    const title = this._trans.__('Clean Up Parallel Sessions');

    if (!empty) {
      const confirmBody = new Widget();
      confirmBody.node.className = 'jp-AiAssistantsPanel-cleanupConfirm';
      const question = document.createElement('p');
      // Announced politely; the warning keeps role=alert for the case that
      // needs attention.
      question.setAttribute('role', 'status');
      question.textContent =
        `Remove ${extra} parallel session${extra === 1 ? '' : 's'} from ` +
        `"${name}"?`;
      confirmBody.node.appendChild(question);
      // The second line states what happens to the rest: the count, the short
      // ids when the branch list names them, and the disposal the setting
      // chose.
      const hint = document.createElement('p');
      hint.className = 'jp-AiAssistantsPanel-cleanupHint';
      // A live region from creation, carrying the short ids when known
      // (DEF-PANE-374-HINT-ANNOUNCE).
      hint.setAttribute('role', 'status');
      const shortIds = list?.map(branch =>
        shortSessionId(branch.session_id, this._descriptor.sessionIdPrefix)
      );
      hint.textContent =
        `Remaining ${extra} session${extra === 1 ? '' : 's'}` +
        (shortIds?.length ? ` ${shortIds.join(', ')}` : '') +
        (this._deleteToTrash
          ? ' will be removed.'
          : ' will be deleted permanently.');
      confirmBody.node.appendChild(hint);

      // A conversation newer than the kept one warns, drawn last so it reads
      // after the hint. Unknown newer state (a failed fetch) warns of nothing.
      const newer = (list ?? []).filter(
        branch => branch.file_mtime > session.file_mtime
      ).length;
      let warning: HTMLElement | null = null;
      if (newer > 0) {
        warning = document.createElement('div');
        warning.className = 'jp-AiAssistantsPanel-cleanupWarning';
        warning.setAttribute('role', 'alert');
        warning.textContent =
          `${newer} parallel session${newer === 1 ? ' was' : 's were'} ` +
          'active after the current session.';
        confirmBody.node.appendChild(warning);
      }

      const confirmDialog = new Dialog<unknown>({
        title,
        body: confirmBody,
        buttons: [
          Dialog.cancelButton(),
          Dialog.warnButton({ label: this._trans.__('Remove') })
        ],
        // Cancel, as above (DEF-51).
        defaultButton: 0,
        renderer: dialogRenderer
      });
      // Scopes the armed style in base.css to this one dialog.
      confirmDialog.addClass('jp-AiAssistantsPanel-cleanupDialog');
      // The Dialog names itself only when its body is a string, and this body
      // is a Widget: name it here, from the question, hint and warning it was
      // built with.
      confirmDialog.node.setAttribute(
        'aria-label',
        [
          title,
          question.textContent ?? '',
          hint.textContent ?? '',
          warning?.textContent ?? ''
        ]
          .filter(part => part)
          .join(' ')
      );

      // The house two-step destructive action (design-language.md, "Two-step
      // destructive action"; the branch popup's Delete is the shipped form):
      // while the newer state is unknown or newer, the accept button arms on
      // the first activation and removes on the second, the arm lapsing after
      // 4 s. A known older-only list removes in one click.
      const armRequired = list === null || newer > 0;
      let armed = false;
      let armTimer = 0;
      // The arming activation's event.timeStamp, which the confirming one is
      // measured against.
      let armedAt = 0;

      /** Find and relabel the accept button. The Dialog keeps its button nodes
       * private and puts the label in a child whose aria-label overrides its
       * text, so both are set. */
      const updateAccept = (): void => {
        const button =
          confirmDialog.node.querySelector<HTMLButtonElement>('.jp-mod-accept');
        const label = button?.querySelector('.jp-Dialog-buttonLabel');
        if (!button || !label) {
          return;
        }
        const text = armed
          ? this._trans.__('Confirm remove %1', extra)
          : armRequired
            ? this._trans.__('Remove (%1)', extra)
            : this._trans.__('Remove');
        label.textContent = text;
        label.setAttribute('aria-label', text);
        button.classList.toggle('jp-mod-armed', armed);
      };

      const disarm = (): void => {
        armed = false;
        window.clearTimeout(armTimer);
      };

      /** Consume one accept activation. True means it only armed, or was the
       * ignored half of a double-click, and the Dialog must not resolve; false
       * lets the Dialog's own handler resolve it. */
      const activate = (event: MouseEvent | KeyboardEvent): boolean => {
        if (!armRequired) {
          return false;
        }
        // The second click of a double-click is not a confirmation
        // (DEF-PANE-336): a multi-click within 600 ms of arming is ignored. A
        // later click confirms whatever its detail, since the OS double-click
        // interval can be longer than the user's pause (DEF-PANE-338).
        if (armed && event.detail > 1 && event.timeStamp - armedAt < 600) {
          return true;
        }
        if (!armed) {
          armed = true;
          armedAt = event.timeStamp;
          window.clearTimeout(armTimer);
          armTimer = window.setTimeout(() => {
            disarm();
            updateAccept();
          }, 4000);
          updateAccept();
          return true;
        }
        disarm();
        return false;
      };

      // Registered before launch(): the Dialog attaches its own capture
      // listeners on this same node when launch() attaches it, so these run
      // first and can swallow an activation that must only arm. Space arrives
      // as a click; Enter arrives as a keydown the Dialog would otherwise
      // resolve from, so both are intercepted here.
      confirmDialog.node.addEventListener(
        'click',
        event => {
          const button = confirmDialog.node.querySelector('.jp-mod-accept');
          if (!button || !button.contains(event.target as Node)) {
            return;
          }
          if (activate(event)) {
            event.stopImmediatePropagation();
            event.preventDefault();
          }
        },
        true
      );
      confirmDialog.node.addEventListener(
        'keydown',
        event => {
          if (event.key !== 'Enter') {
            return;
          }
          const accept = confirmDialog.node.querySelector('.jp-mod-accept');
          if (!accept || document.activeElement !== accept) {
            return;
          }
          // A held key's auto-repeat is not a second press (DEF-PANE-347): it
          // must neither confirm nor arm, and consuming it stops the Dialog's
          // own Enter handler from resolving the accept.
          if (event.repeat) {
            event.stopImmediatePropagation();
            event.preventDefault();
            return;
          }
          if (activate(event)) {
            event.stopImmediatePropagation();
            event.preventDefault();
          }
        },
        true
      );
      updateAccept();

      const confirm = await confirmDialog.launch();
      if (!confirm.button.accept) {
        return;
      }
    }

    const body = new Widget();
    body.node.className = 'jp-AiAssistantsPanel-cleanupBody';

    const message = document.createElement('div');
    message.className = 'jp-AiAssistantsPanel-cleanupMessage';
    message.setAttribute('role', 'status');
    message.textContent = `Removing ${extra} parallel session${
      extra === 1 ? '' : 's'
    }...`;
    body.node.appendChild(message);

    // No `value` attribute -> indeterminate (animated) while the request is in
    // flight; set to max on completion so the bar reads as finished.
    const bar = document.createElement('progress');
    bar.className = 'jp-AiAssistantsPanel-cleanupProgress';
    bar.max = 1;
    body.node.appendChild(bar);

    const dialog = new Dialog<unknown>({
      title,
      body,
      buttons: [Dialog.okButton({ label: this._trans.__('Close') })],
      renderer: dialogRenderer
    });
    dialog.node.setAttribute('aria-label', title);
    // Close stays live while the work runs. Hiding it took away the only exit
    // a keyboard user has: the dialog listens for Escape on its own node, it
    // puts focus on this button and nowhere else, and focusing a hidden button
    // is a no-op - so Escape never reached the dialog and the sole way out was
    // a click on the backdrop. Closing early cancels nothing (the request runs
    // on to its own 60s ceiling), and a modal that cannot be left is worse than
    // one dismissed before its outcome is read.
    void dialog.launch();

    try {
      // The extras ARE the branch list - the current conversation is not in
      // it - so cleaning up is deleting exactly those ids. Reuse the list the
      // confirmation was built from; only an unknown list re-reads here.
      const known =
        list !== null ? fetched : await this._fetchBranches(session);
      const ids = (known?.branches ?? []).map(b => b.session_id);
      if (ids.length === 0) {
        // A list already empty before the confirmation skipped it, and a
        // re-read of a failed fetch can also land empty once another tab
        // cleaned the project. Every store REFUSES an empty id list, so
        // sending it turned "nothing to do" into `remove_failed` under a
        // dialog that had just promised to remove N; state the empty outcome
        // instead (DEF-PANE-365, DEF-PANE-366).
        bar.remove();
        message.textContent = this._trans.__('Nothing left to clean up.');
        dialog.node.setAttribute(
          'aria-label',
          `${title}. ${message.textContent ?? ''}`
        );
        this._branchCache = null;
        // A failed read is not the cleanup's failure; the poll reports it.
        await this._fetch().catch(() => undefined);
        return;
      }
      const data = await requestProvider<ICleanupResponse>(
        this._descriptor.id,
        'sessions',
        this._serverSettings,
        {
          method: 'DELETE',
          body: JSON.stringify({
            encoded_path: session.encoded_path,
            session_ids: ids
          })
        }
      );
      // Only the conversations that ACTUALLY went lose their colour - one the
      // server could not delete keeps its tint.
      await this._colours.forget(data.removed_ids ?? ids);
      // The kept listing names conversations that may have just gone.
      this._branchCache = null;
      bar.value = 1;
      const liveIds = data.live_ids ?? [];
      // A kept conversation is the one outcome the cleanup must never state
      // silently (ACC-SESS-270-LIVE-WARN): name every kept id and announce the
      // line as a warning, while a clean removal stays a plain status.
      if (liveIds.length > 0) {
        message.classList.add('jp-AiAssistantsPanel-cleanupWarning');
        message.setAttribute('role', 'alert');
      }
      message.textContent = [
        `Removed ${data.removed_count} parallel session${
          data.removed_count === 1 ? '' : 's'
        }.`,
        liveIds.length > 0
          ? keptWarningCopy(liveIds, this._descriptor.sessionIdPrefix)
          : ''
      ]
        .filter(part => part)
        .join(' ');
      // Refresh so the row's conversation count and menu label update. The
      // removal is done, so a failed read does not change its outcome.
      await this._fetch().catch(() => undefined);
    } catch (err) {
      bar.remove();
      message.classList.add('jp-AiAssistantsPanel-cleanupError');
      message.textContent = `Cleanup failed: ${
        err instanceof Error ? err.message : String(err)
      }`;
    }
  }

  // ---------------------------------------------------------------- launch

  /** This provider's launch-mode token for one action - see
   * `resolveLaunchMode` for the precedence rule. */
  private _launchMode(force?: string): string | undefined {
    return resolveLaunchMode(this._descriptor.launchModes, this._modes, force);
  }

  private async _openSession(
    session: ISession,
    force?: string,
    sessionId?: string,
    makeCurrent = false
  ): Promise<void> {
    // The click's own feedback, raised before the terminal walk and the
    // launch - both can take seconds (DEF-PANE-318). The launch's title; the
    // launch joins this dialog through the token.
    const busy = beginSpinner(
      this._trans.__('Opening %1', this._descriptor.label),
      this._trans
    );
    const click = ++openClicks;
    const mode = this._launchMode(force);
    try {
      await this._terminals.inClickOrder(() =>
        this._terminals.openSession(session, mode, sessionId, busy)
      );
      if (makeCurrent) {
        // The row's own controls make that conversation the project's current
        // one - the pin and the `claude -c` mtime lead (DEF-PANE-349). Not
        // awaited: the open has succeeded, and the switch is not part of it.
        // It carries this click's number, so a switch or fork made after this
        // click wins even when this open finishes last. Other launches leave
        // `claude -c` alone.
        void this._switchBranch(session, session.session_id, click);
      }
      // Not awaited: the open has succeeded, and the sync is not part of it.
      fileBrowserMoves = fileBrowserMoves.then(() => {
        if (click < movedClick) {
          return;
        }
        movedClick = click;
        return this._moveFileBrowserTo(session);
      });
    } catch (err) {
      if (isResponseStatus(err, 404)) {
        Notification.error(
          'That conversation no longer exists - the list has been refreshed.',
          { autoClose: 4000 }
        );
      } else {
        this._notifyLaunchError('Could not open that conversation', err);
      }
    } finally {
      endSpinner(busy);
      // Reuse or fresh launch, either way the picture changed. Pull fresh
      // state; a poll tick retries if this one fails.
      void this._fetch().catch(() => undefined);
    }
  }

  /** Move the file browser to an opened session's project folder, when the
   * setting is on and the folder is under the server root. A folder the file
   * browser cannot address is left alone without a notification.
   *
   * `dontShowBrowser` stops JupyterLab activating the file browser tab, which
   * would hide an assistant panel docked in the same sidebar. A failed move
   * is one console line and never a failed open: JupyterLab's command logs a
   * folder it cannot reach, and the catch below logs a command that is
   * missing or rejects. */
  private async _moveFileBrowserTo(session: ISession): Promise<void> {
    if (!this._syncFileBrowser) {
      return;
    }
    const rel = this._pathUnderRoot(session.project_path);
    if (rel === null) {
      return;
    }
    try {
      await this._app.commands.execute('filebrowser:go-to-path', {
        path: rel,
        dontShowBrowser: true
      });
    } catch (err) {
      this._logError(
        `The file browser did not move to the project folder: ${
          err instanceof Error ? err.message : String(err)
        }`
      );
    }
  }

  /** The server root every path is shown and resolved against, plus
   * JupyterLab's move-to-trash setting. Settable because a panel docked before
   * the server has answered its first status probe is built without either
   * (DEF-132); the action paths read them lazily, so a late value applies on
   * the next click, and a root arriving after rows were drawn redraws them
   * once (DEF-136).
   *
   * Trailing slashes go, but never the root itself: serving JupyterLab at
   * `/` used to normalise to the empty string, which reads as "no root" -
   * the + button then did nothing at all, and Open Terminal and Show in File
   * Browser answered "outside the JupyterLab root" for every row inside it. */
  setRoot(rootDir: string, deleteToTrash: boolean): void {
    const root = (rootDir || '').replace(/\/+$/, '');
    const next = root || (rootDir ? '/' : '');
    const changed = next !== this._rootDir;
    this._rootDir = next;
    this._deleteToTrash = deleteToTrash;
    this._renameNewButton?.();
    // Guarded on the VALUE, not on the call: `reconcile` re-sends the same
    // root every status tick, so a changed-guard redraws exactly once, on the
    // '' -> root transition. `_sessions` stands in for "the shell is built and
    // rows are on screen" - it is null until the first `_fetch` answers, which
    // is what keeps the constructor's own `setRoot` from reaching `_render`
    // before `_buildShell` has created `_bodyEl`.
    if (changed && this._sessions !== null) {
      this._render();
    }
  }

  /** Absolute path of a folder given as a Contents-API path, defaulting to the
   * file browser's current folder; the server root when neither is available.
   *
   * `path` is passed by the Launcher tile, which carries the folder its click
   * happened in rather than whatever the browser shows now. An empty string is
   * the root, so the default applies only when nothing at all was given. */
  private _currentFolder(path?: string): string {
    // No roster yet (DEF-132): a relative folder joined to an empty root
    // would be an absolute path at the filesystem root.
    if (!this._rootDir) {
      return '';
    }
    const rel = (path ?? this._fileBrowser?.model?.path ?? '').replace(
      /^\/+/,
      ''
    );
    if (!rel) {
      return this._rootDir;
    }
    return this._rootDir === '/' ? `/${rel}` : `${this._rootDir}/${rel}`;
  }

  /**
   * Start or resume this assistant in `cwd`, and answer with the terminal
   * widget the sibling extension opened - the Launcher replaces its own tab
   * with whatever the command resolves to (ACC-LNCH-157).
   *
   * The tile's whole click path lives here rather than in `src/index.ts`
   * because every input it needs is already the panel's: the root join, the
   * listing fetch, the terminal reuse ladder and the settings-resolved launch
   * mode. Nothing here retries: a guard that refuses shows one notification
   * and launches nothing, and a request that fails writes nothing. Past the
   * guards the path waits for the tile launches of every assistant and the
   * launches of this panel clicked before it, and every launch of any panel
   * clicked after it waits for it (DEF-PANE-345).
   *
   * `cwd` is a Contents-API path, `''` for the root.
   */
  async launchHere(cwd?: string): Promise<any> {
    // No roster yet, so the root is unknown. Joining onto an empty one names a
    // folder at the filesystem root, which the server accepts whenever it
    // happens to exist (ACC-LNCH-148, DEF-132).
    if (!this._rootDir) {
      Notification.warning(
        'Waiting for the server root - nothing was launched.',
        { autoClose: 4000 }
      );
      return undefined;
    }
    // A registered drive (jupyter-fs, S3) is not assumed to map onto the
    // server filesystem, and its local path would resolve against the server's
    // own root - an unrelated directory of the same name (ACC-LNCH-149).
    if (
      typeof cwd === 'string' &&
      this._app.serviceManager.contents.driveName(cwd) !== ''
    ) {
      Notification.warning(
        'The file browser is on a drive that does not map onto the Jupyter ' +
          "server's filesystem, so nothing was launched.",
        { autoClose: 4000 }
      );
      return undefined;
    }
    if (!this._app.commands.hasCommand(BASIC_TERMINAL_LAUNCH)) {
      Notification.warning(
        'jupyterlab_basic_terminal_extension is not installed, and it owns ' +
          `the \`${BASIC_TERMINAL_LAUNCH}\` command this launch runs on.`,
        { autoClose: 4000 }
      );
      return undefined;
    }
    const folder = this._currentFolder(cwd);
    return this._terminals.tileInClickOrder(() => this._launchIn(folder));
  }

  /** The tile's click path past its guards, run after the tile launches of
   * every assistant and the launches of this panel clicked before it, and
   * before every launch clicked after it (DEF-PANE-345). */
  private async _launchIn(folder: string): Promise<any> {
    let argv: string[];
    // The conversation the new terminal runs, when its id is known here.
    let conversation: string | undefined;
    try {
      // Every click asks the server for the listing (ACC-LNCH-151). `_sessions`
      // is written by `_fetch` and by the optimistic remove in
      // `_removeProject`, and the poll that calls `_fetch` stops on
      // `onBeforeHide` - so a hidden panel's cache is as old as the moment it
      // was hidden, and reading it resumed a conversation that had since moved
      // or minted a second one for a folder that already had a row.
      await this._fetch();
      const rows = this._sessions ?? [];
      // A row for this folder means the folder has a conversation, which is
      // what makes this a resume rather than a new session (ACC-LNCH-151).
      const row = rows.find(s => s.project_path === folder) ?? null;
      if (row) {
        // A terminal already holding that conversation IS the answer: a second
        // process on one history is never what the click meant (ACC-LNCH-152).
        // The folder is required as well: a transcript re-homed into another
        // project keeps its id, and that terminal is not this folder's
        // (DEF-PANE-319).
        // The terminal a launch before this click opened for it counts too,
        // before the server can read the conversation off its process
        // (DEF-PANE-345).
        const found =
          (await this._terminals.cached(folder, row.session_id)) ??
          (await this._terminals.findForSession(row.session_id, folder))
            ?.widget;
        if (found) {
          this._terminals.focus(found);
          return found;
        }
      }
      const request: ILaunchRequest = {
        project_path: folder,
        encoded_path: row?.encoded_path,
        session_id: row?.session_id,
        // Minted here when the CLI takes an id, so the new conversation is
        // identifiable from its argv on the first poll (ACC-LNCH-153).
        new_session_id:
          row || !this._descriptor.mintsNewSessionId ? undefined : UUID.uuid4(),
        // No forced mode - the same default the + button launches under
        // (ACC-LNCH-147).
        mode: this._launchMode()
      };
      const answer = await requestProvider<ILaunchArgvResponse>(
        this._descriptor.id,
        'launch-argv',
        this._serverSettings,
        { method: 'POST', body: JSON.stringify(request) }
      );
      argv = answer.argv;
      conversation = request.session_id ?? request.new_session_id;
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      // The binary went away after the panel docked. Named, because the
      // symptom otherwise reads as a broken tile.
      if (isResponseStatus(err, 503) && message === 'cli_not_found') {
        Notification.warning(
          `\`${this._descriptor.cliBinary}\` was not found on the Jupyter ` +
            "server's PATH, so nothing was launched.",
          { autoClose: 4000 }
        );
        return undefined;
      }
      this._notifyLaunchError('Could not start a session in this folder', err);
      return undefined;
    }
    // The folder is already resolved against the server root, and the sibling
    // takes an absolute path (ACC-LNCH-154).
    //
    // Its own catch, because the cause is a different one: the block above
    // refuses before anything was spawned, this one refuses after the argv was
    // agreed. The Launcher shows a modal "Launcher Error" for any rejection
    // that escapes the command, so the refusal is reported as one notification
    // and the Launcher keeps its tab (ACC-LNCH-157 covers the success path
    // only).
    try {
      const widget = await this._app.commands.execute(BASIC_TERMINAL_LAUNCH, {
        argv,
        cwd: folder
      });
      if (widget?.id) {
        this._terminals.remember(folder, widget, conversation);
      }
      return widget;
    } catch (err) {
      this._notifyLaunchError('Could not open a terminal for this folder', err);
      return undefined;
    }
  }

  /** Start a brand-new conversation in the file browser's current folder. */
  private async _newSession(force?: string): Promise<void> {
    const projectPath = this._currentFolder();
    if (!projectPath) {
      return;
    }
    // Mint the id here when the assistant accepts one, so the terminal is
    // identifiable from its argv and a later click refocuses this exact
    // conversation instead of guessing from an unknown terminal.
    const newId = this._descriptor.mintsNewSessionId ? UUID.uuid4() : undefined;
    // A project that already has a row may carry a branch pin; sending its
    // store key lets the server clear that pin so the new conversation is not
    // shadowed by a stale one (DEF-9).
    const existing = (this._sessions ?? []).find(
      s => s.project_path === projectPath
    );
    if (existing) {
      // The + click is the project's newest decision: a row open still
      // finishing posts no switch over it (DEF-PANE-355). It has no id to post;
      // the launch route clears the pin.
      this._currentTokens.set(existing.encoded_path, {
        click: ++openClicks,
        sessionId: ''
      });
    }
    // Raised on the click, not by the launch: the launch waits for a tile
    // launch clicked before it (DEF-PANE-345).
    const busy = beginSpinner(
      this._trans.__('Opening %1', this._descriptor.label),
      this._trans
    );
    const request: ILaunchRequest = {
      project_path: projectPath,
      encoded_path: existing?.encoded_path,
      new_session_id: newId,
      mode: this._launchMode(force)
    };
    try {
      await this._terminals.inClickOrder(() =>
        this._terminals.launch(request, newId, busy)
      );
    } catch (err) {
      // Same shape as `_openSession` above - the `finally` refetches, so an
      // inline banner would not survive to be read.
      this._notifyLaunchError('Could not start a new session', err);
    } finally {
      endSpinner(busy);
      void this._fetch().catch(() => undefined);
    }
  }

  /** Branch the active row's current conversation. Every `forkStrategy` has
   * the server mint the fork, so this is the one path. */
  private async _branchSession(force?: string): Promise<void> {
    const session = this._activeSession;
    if (!session) {
      return;
    }
    // Raised on the click: the branch POST mints the fork server-side (for
    // Claude and Codex by running their own CLI) and can take seconds
    // (DEF-PANE-318). The menu that ran this command closed before running it,
    // so the dialog taking the focus closes nothing.
    const busy = beginSpinner(
      this._trans.__('Branching %1 session', this._descriptor.label),
      this._trans
    );
    const click = ++openClicks;
    try {
      await this._terminals.inClickOrder(() =>
        this._branchByServerCopy(session, undefined, force, busy, click)
      );
    } finally {
      endSpinner(busy);
    }
  }

  /** The server mints the new id and answers with it before the terminal
   * opens - `server-copy` copies the store entry, `server-native` drives the
   * assistant's own non-interactive fork path - so one refresh surfaces the
   * branch. `spinner` is the click's token, which the launch joins. */
  private async _branchByServerCopy(
    session: ISession,
    name: string | undefined,
    force: string | undefined,
    spinner: number,
    click = ++openClicks
  ): Promise<void> {
    // Let the parent's colour settle before the server reads it (DEF-74). The
    // server copies the store entry while minting the fork, so a colour picked
    // on the parent's tab moments earlier - still queued in this store's
    // request chain, unsent - is not in the server's store yet and the branch
    // is born wearing the PREVIOUS tint. A reload is a queued request like
    // every other of this store's (DEF-30), so it is not sent until the
    // capture ahead of it has been answered, and awaiting it is what makes the
    // server's read fresh. Only inside the capture window, so an ordinary fork
    // still costs no request.
    if (this._colours.isPending(session.session_id)) {
      await this._colours.load();
    }
    // Whether the POST below returned the minted fork. Past that point the
    // branch exists server-side - row, pin and colour - and only the launch
    // of its terminal can still fail, which is a different thing to report.
    let minted = false;
    try {
      const fork = await requestProvider<IForkResponse>(
        this._descriptor.id,
        'branch',
        this._serverSettings,
        {
          method: 'POST',
          body: JSON.stringify({
            encoded_path: session.encoded_path,
            session_id: session.session_id,
            name,
            base_name: session.name
          })
        }
      );
      minted = true;
      // The fork route has already written the child's pin, so a row click
      // still opening from before the Branch must not put the parent back
      // (DEF-PANE-349). The number is the Branch click's: a row clicked after
      // it outranks it and a row clicked before it stays suppressed. A newer
      // click has already switched the project, and the fork's own writes
      // landed after the user chose that conversation, so the correction is
      // queued on the project's chain - forced, because that decision may
      // already be marked posted - and it re-posts the newest decision after
      // the fork's writes. Otherwise the guard stops a fork that answers
      // after that later row's switch from lowering the recorded number.
      const recorded = this._currentTokens.get(session.encoded_path);
      if (recorded && recorded.click > click) {
        void this._enqueueSwitch(session, true);
      } else if (click > (recorded?.click ?? 0)) {
        this._currentTokens.set(session.encoded_path, {
          click,
          sessionId: fork.session_id
        });
        // A switch post dispatched before this fork can still land after the
        // fork route's pin write, so the fork is queued on the project's chain
        // behind it and written again once that post settles. The chain reads
        // the newest recorded decision when it runs, so a row clicked later
        // still wins.
        void this._enqueueSwitch(session, true);
      }
      // No colour write here. `BranchHandler` already inherited it while
      // minting this fork, from a read taken server-side at request time -
      // strictly fresher than the click-time read this would repeat, and the
      // frontend's value simply overwrote it on every server-copy fork.
      this._branchCache = null;
      await this._terminals.launch(
        {
          project_path: session.project_path,
          session_id: fork.session_id,
          mode: this._launchMode(force)
        },
        fork.session_id,
        spinner
      );
    } catch (err) {
      if (minted) {
        // The branch was created and only its terminal was refused - the
        // launch preflight's 409 carries words for the user. "Could not
        // branch this session" would be false, and the early return would
        // skip the refresh that surfaces the new row, so the refusal keeps
        // its own message and the list is re-read all the same.
        // Kept to 41 characters for the TOAST, not for taste: ": " plus the
        // longest message a store may raise (97, the DeepSeek refusal's
        // bound in tests/test_provider_stores.py) is 41 + 2 + 97 = 140 -
        // exactly the window before JupyterLab clips the rest.
        this._notifyLaunchError(
          'Branch created; its terminal did not open',
          err
        );
        await this._fetch().catch(() => undefined);
      } else if (isResponseStatus(err, 400)) {
        Notification.error(
          `${this._descriptor.label} cannot branch this conversation.`,
          { autoClose: 4000 }
        );
      } else {
        this._showActionError(
          'Could not branch this session - try again.',
          err
        );
      }
      return;
    }
    await this._fetch().catch(() => undefined);
  }

  /** Drop the hand-set colours of this project's conversations and re-tint
   * from the defaults at once, so nothing keeps showing a released colour
   * until the next reconcile tick. One request for the whole set, so a release
   * is never left half applied.
   *
   * The colourful-tab extension persists nothing for a tab this extension has
   * claimed, so it holds no record of the released colour to drop alongside
   * the store entry: dropping that entry and repainting is the whole of it.
   * Clearing the colour on the tab itself reaches the same place by the other
   * route - the
   * companion reports it as a choice with no colour and the handler forgets
   * the conversation - but only for a conversation whose terminal is open and
   * probes as this assistant's, which is why this path exists as well. */
  private async _resetColours(sessionIds: string[]): Promise<void> {
    if (!(await this._colours.forget(sessionIds))) {
      // No refresh afterwards: `_fetch` clears the inline error, and a failure
      // the user never sees reads as a reset that silently did nothing.
      this._setInlineError(
        sessionIds.length > 1
          ? 'Could not reset the tab colours - try again.'
          : 'Could not reset the tab colour - try again.'
      );
      return;
    }
    await this._terminals.reconcileColours();
    await this._fetch().catch(() => undefined);
  }

  /** Name the row's current conversation, in the assistant's own store.
   *
   * Only ever offered where the descriptor says the assistant keeps a name
   * this extension can write - see `canRename`. The field is seeded from the
   * conversation's OWN name and left empty otherwise: the row falls back to
   * the project folder when a conversation is unnamed, and seeding that would
   * have the user accept a dialog that silently names the conversation after
   * its directory.
   */
  private async _renameSession(session: ISession): Promise<void> {
    const named = await InputDialog.getText({
      title: this._trans.__('Rename Session'),
      label: this._trans.__(
        'Name for this %1 conversation',
        this._descriptor.label
      ),
      text: session.name_source === 'session' ? session.name : '',
      placeholder: this._lookupName(session),
      renderer: dialogRenderer
    });
    if (!named.button.accept) {
      return;
    }
    const name = (named.value ?? '').trim();
    if (!name) {
      // The placeholder shows the current name, which reads as "press Ok for
      // the default", so an empty Ok has to say that nothing happened.
      Notification.warning('Enter a name - nothing was renamed.', {
        autoClose: 4000
      });
      return;
    }
    try {
      const result = await requestProvider<IRenameResponse>(
        this._descriptor.id,
        'rename',
        this._serverSettings,
        {
          method: 'POST',
          body: JSON.stringify({
            encoded_path: session.encoded_path,
            session_id: session.session_id,
            name
          })
        }
      );
      // The stored name, never the typed one - a store may normalise what it
      // writes, and echoing the request would report a name that is not on
      // disk.
      Notification.success(`Renamed to ${result.name}`, { autoClose: 3000 });
    } catch (err) {
      Notification.error(this._renameError(err), { autoClose: 4000 });
    } finally {
      // The switcher submenu labels branches from this cache, so a stale one
      // would keep showing the old name next to the new row title.
      this._branchCache = null;
      await this._fetch().catch(() => undefined);
    }
  }

  /** What to tell the user about a refused rename. `rename_failed` is the one
   * refusal a correct request can still earn - an assistant that keeps names
   * per conversation may have none to rewrite yet - so it gets words rather
   * than the raw code. */
  private _renameError(err: unknown): string {
    if (isResponseStatus(err, 404)) {
      return 'That conversation no longer exists - the list has been refreshed.';
    }
    if ((err as Error)?.message === 'rename_failed') {
      return `${this._descriptor.label} would not store a name for this conversation.`;
    }
    return `Rename failed: ${err instanceof Error ? err.message : String(err)}`;
  }

  /** Make another conversation the row's current one. `click` is the number
   * of the action that asked: a row click carries the number it took when it
   * was pressed, so when its open resolves after a newer row click, an
   * explicit switch or a fork, it leaves that newer decision in place and
   * posts nothing (DEF-PANE-349). The decision is posted through the project's
   * chain, so its write lands after every switch enqueued before it. */
  private async _switchBranch(
    session: ISession,
    sessionId: string,
    click = ++openClicks
  ): Promise<void> {
    if (click <= (this._currentTokens.get(session.encoded_path)?.click ?? 0)) {
      return;
    }
    this._currentTokens.set(session.encoded_path, { click, sessionId });
    await this._enqueueSwitch(session);
  }

  /** Queue a switch post for `session`'s project behind every post already
   * queued for it, so the server receives the writes in the order the user
   * acted and the last one to land is the newest decision (DEF-PANE-349).
   *
   * A task reads the newest recorded decision when it runs: a row click's
   * task posts it only if no task has posted that click yet, so clicks that
   * queue behind one another collapse to the newest. A fork correction is
   * forced - the fork's own pin write landed after the last post, so the
   * newest decision has to be written again even when it is already marked
   * posted. A chain entry is removed when its last task settles. */
  private _enqueueSwitch(session: ISession, force = false): Promise<void> {
    const key = session.encoded_path;
    const run = (this._switchChains.get(key) ?? Promise.resolve()).then(
      async () => {
        const newest = this._currentTokens.get(key);
        // An empty id is a New Session (+) decision, which posts nothing.
        if (!newest?.sessionId) {
          return;
        }
        if (!force && this._postedClicks.get(key) === newest.click) {
          return;
        }
        this._postedClicks.set(key, newest.click);
        await this._postSwitch(session, newest.sessionId);
      }
    );
    this._switchChains.set(key, run);
    void run.then(() => {
      if (this._switchChains.get(key) === run) {
        this._switchChains.delete(key);
      }
    });
    return run;
  }

  /** Post `sessionId` as the project's current conversation and report the
   * outcome. Neither reads nor writes the project's token: the project's
   * chain chooses the id from the recorded decision - see `_enqueueSwitch`. */
  private async _postSwitch(
    session: ISession,
    sessionId: string
  ): Promise<void> {
    try {
      const result = await requestProvider<ISwitchResponse>(
        this._descriptor.id,
        'switch',
        this._serverSettings,
        {
          method: 'POST',
          body: JSON.stringify({
            encoded_path: session.encoded_path,
            session_id: sessionId
          })
        }
      );
      if (result.current !== result.requested) {
        Notification.warning(
          'That conversation could not be made the current one.',
          { autoClose: 4000 }
        );
      }
    } catch (err) {
      Notification.error(
        isResponseStatus(err, 404)
          ? 'That conversation no longer exists - the list has been refreshed.'
          : `Switch failed: ${err instanceof Error ? err.message : String(err)}`,
        { autoClose: 4000 }
      );
    } finally {
      // Best-effort refresh - never let a transient failure reject the switch:
      // the user action that asked for it is fire-and-forget.
      await this._fetch().catch(() => undefined);
    }
  }

  /** Delete conversations of the active row's project. Resolves with the
   * removed count, or null on a failure already reported to the user. */
  private async _deleteBranches(
    session: ISession,
    sessionIds: string[]
  ): Promise<number | null> {
    try {
      const result = await requestProvider<IDeleteSessionsResponse>(
        this._descriptor.id,
        'sessions',
        this._serverSettings,
        {
          method: 'DELETE',
          body: JSON.stringify({
            encoded_path: session.encoded_path,
            session_ids: sessionIds
          })
        }
      );
      // A deleted conversation leaves no colour entry behind - but only the
      // ids the server says it removed, so a refused delete keeps its tint.
      await this._colours.forget(result.removed_ids ?? sessionIds);
      // The kept listing names conversations that may have just gone.
      this._branchCache = null;
      const kept = keptCopy(result.live_ids);
      if (kept) {
        Notification.info(kept, { autoClose: 4000 });
      }
      return result.removed_count;
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      Notification.error(`Delete failed: ${message}`, { autoClose: 4000 });
      return null;
    } finally {
      await this._fetch().catch(() => undefined);
    }
  }

  private async _fetchBranches(session: ISession): Promise<IBranchesResponse> {
    const params: Record<string, string> = {
      encoded_path: session.encoded_path
    };
    // Providers whose conversations can be held by a live worker need that
    // resolved in the same round trip - the menu opens on this response. The
    // name is the server's own (`include_extras`); a core flag that spelled it
    // otherwise was dead on the wire.
    if (this._descriptor.hasBgAgents) {
      params.include_extras = '1';
    }
    return requestProvider<IBranchesResponse>(
      this._descriptor.id,
      withQuery('branches', params),
      this._serverSettings,
      { cache: 'no-store' }
    );
  }

  // -------------------------------------------------------------- rendering

  /** Apply the presentation-mode setting. Basename collisions in name mode are
   * resolved separately in `_disambiguate`. */
  private _displayName(s: ISession): string {
    const folder = this._basename(s.project_path) || s.encoded_path;
    if (this._presentationMode === 'path') {
      return this._displayPath(s.project_path) || folder;
    }
    // Honour the session name the assistant records (e.g. after a rename);
    // fall back to the folder basename when there is none.
    if (s.name_source === 'session' && s.name) {
      return s.name;
    }
    return folder;
  }

  private _basename(p: string): string {
    if (!p) {
      return '';
    }
    const parts = p.split('/').filter(Boolean);
    return parts[parts.length - 1] || '';
  }

  /** Walk path tails until every name in a colliding group is unique. Name-mode
   * labels are folder basenames, so two different projects can carry the same
   * label; each colliding label is extended with as much of its parent path as
   * it takes to tell them apart. */
  private _disambiguate(rows: ISession[]): Map<string, string> {
    const out = new Map<string, string>();
    const groups = new Map<string, ISession[]>();
    for (const r of rows) {
      const n = this._displayName(r);
      groups.set(n, (groups.get(n) ?? []).concat(r));
    }
    for (const [name, group] of groups.entries()) {
      if (group.length === 1) {
        out.set(group[0].project_path, name);
        continue;
      }
      const segs = group.map(r => r.project_path.split('/').filter(Boolean));
      const max = Math.max(...segs.map(s => s.length));
      let depth = 1;
      let resolved = false;
      while (depth <= max) {
        const tails = segs.map(s => s.slice(-depth).join('/'));
        if (new Set(tails).size === tails.length) {
          group.forEach((r, i) => out.set(r.project_path, tails[i]));
          resolved = true;
          break;
        }
        depth += 1;
      }
      if (!resolved) {
        // Identical project paths across rows should not happen, but if they
        // ever do, the absolute path keeps rows distinguishable.
        group.forEach(r => out.set(r.project_path, r.project_path));
      }
    }
    return out;
  }

  private _render(): void {
    if (this._pressed) {
      this._redrawWaits = true;
      return;
    }
    this._redrawWaits = false;
    const sessions = this._sessions ?? [];

    // Capture scrollTop per section so a polling refresh does not reset the
    // user's place. The body scrolls too in short windows - clearing innerHTML
    // clamps its scrollTop to 0, so it needs the same capture and restore.
    const bodyScroll = this._bodyEl.scrollTop;
    const scrolls = new Map<string, number>();
    this._bodyEl
      .querySelectorAll<HTMLElement>('.jp-AiAssistantsPanel-section')
      .forEach(sect => {
        const key = sect.dataset.section;
        const list = sect.querySelector<HTMLElement>(
          '.jp-AiAssistantsPanel-list'
        );
        if (key && list) {
          scrolls.set(key, list.scrollTop);
        }
      });

    // The focused row, so a 30s poll landing mid-keyboard-navigation does not
    // drop focus to <body> and make the user tab back from the top. The
    // scroll offsets a few lines up are saved for the same reason.
    const active =
      document.activeElement instanceof HTMLElement &&
      this._bodyEl.contains(document.activeElement)
        ? document.activeElement
        : null;
    // Section AND row: the same project renders into Favorites, Recent and All
    // at once, so the row key alone would restore focus to a different copy -
    // and scroll the list to it. Section headers have no row key, so they
    // carry their own.
    const focusedSection =
      active?.closest<HTMLElement>('.jp-AiAssistantsPanel-section')?.dataset
        .section ?? null;
    const focusedPath = active?.dataset.encodedPath ?? null;
    const focusedHeader = active?.classList.contains(
      'jp-AiAssistantsPanel-sectionHeader'
    );
    this._bodyEl.innerHTML = '';

    if (sessions.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'jp-AiAssistantsPanel-empty';
      empty.textContent = this._trans.__(
        'No %1 sessions found.',
        this._descriptor.label
      );
      this._bodyEl.appendChild(empty);
      // The first-run state has to name the next step - the header's + button
      // is the only way out of it.
      const hint = document.createElement('div');
      hint.className = 'jp-AiAssistantsPanel-empty';
      hint.textContent = this._trans.__(
        'Use + to start a session in the current folder.'
      );
      this._bodyEl.appendChild(hint);
      return;
    }

    // Disambiguated names are computed once per render against the FULL set,
    // so suffixes stay stable when a filter narrows the view.
    this._displayNames = this._disambiguate(sessions);

    const filtered = sessions.filter(s => this._matchesFilter(s));
    const favourites = filtered.filter(s => s.favourite);
    const recent = [...filtered]
      .sort((a, b) => b.file_mtime - a.file_mtime)
      .slice(0, this._recentLimit);
    const all = [...filtered].sort((a, b) =>
      this._lookupName(a).localeCompare(this._lookupName(b))
    );

    // Rendered whenever the user HAS favourites, not whenever the filter
    // matches one: dropping the heading leaves them unable to tell a filter
    // miss from lost stars, and makes the section's own empty state - which
    // the comment below documents as live - unreachable.
    if (favourites.length > 0 || this._sessions?.some(s => s.favourite)) {
      this._renderSection('favourites', favourites);
    }
    // Recent is a shortcut into the top of All, so it earns a heading only
    // while it is genuinely shorter: below the limit both sections list the
    // same projects under two headings, which is the default state for anyone
    // with fewer than `recentLimit` of them (DEF-44). Measured against the
    // UNFILTERED count for the reason Favorites is - a section that vanishes
    // while the user types cannot be told from one that lost its rows.
    if (sessions.length > this._recentLimit) {
      this._renderSection('recent', recent);
    }
    this._renderSection('all', all);

    this._bodyEl
      .querySelectorAll<HTMLElement>('.jp-AiAssistantsPanel-section')
      .forEach(sect => {
        const key = sect.dataset.section;
        const list = sect.querySelector<HTMLElement>(
          '.jp-AiAssistantsPanel-list'
        );
        const saved = key ? scrolls.get(key) : undefined;
        if (list && saved !== undefined) {
          list.scrollTop = saved;
        }
      });
    this._bodyEl.scrollTop = bodyScroll;
    if (focusedSection) {
      const section = this._bodyEl.querySelector<HTMLElement>(
        `.jp-AiAssistantsPanel-section[data-section="${CSS.escape(
          focusedSection
        )}"]`
      );
      const target = focusedHeader
        ? section?.querySelector<HTMLElement>(
            '.jp-AiAssistantsPanel-sectionHeader'
          )
        : focusedPath
          ? section?.querySelector<HTMLElement>(
              `.jp-AiAssistantsPanel-row[data-encoded-path="${CSS.escape(
                focusedPath
              )}"]`
            )
          : null;
      // preventScroll, or the restore undoes the offsets set two lines up.
      target?.focus({ preventScroll: true });
    }
  }

  private _renderSection(key: SectionKey, items: ISession[]): void {
    const section = document.createElement('div');
    section.className = 'jp-AiAssistantsPanel-section';
    section.dataset.section = key;
    const expanded = this._expanded[key];

    const header = document.createElement('button');
    header.className = 'jp-AiAssistantsPanel-sectionHeader';
    header.setAttribute('aria-expanded', String(expanded));

    const caret = document.createElement('span');
    caret.className = 'jp-AiAssistantsPanel-caret';
    caret.textContent = expanded ? '▾' : '▸';
    // Decorative - the state it draws is already on the header's aria-expanded.
    caret.setAttribute('aria-hidden', 'true');
    header.appendChild(caret);

    const label = document.createElement('span');
    label.className = 'jp-AiAssistantsPanel-sectionLabel';
    label.textContent = SECTION_LABELS[key];
    header.appendChild(label);

    const count = document.createElement('span');
    count.className = 'jp-AiAssistantsPanel-sectionCount';
    count.textContent = `(${items.length})`;
    header.appendChild(count);

    header.addEventListener('click', () => {
      this._expanded[key] = !this._expanded[key];
      saveExpanded(this._expandedKey, this._expanded);
      this._render();
    });
    section.appendChild(header);

    if (expanded) {
      const list = document.createElement('div');
      list.className = 'jp-AiAssistantsPanel-list';
      if (items.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'jp-AiAssistantsPanel-emptySection';
        // Only a filter can empty a section: the panel returns early when
        // there are no sessions at all, an empty filter matches every row,
        // and Recent's limit is clamped to at least one.
        empty.textContent = this._trans.__('No matches.');
        list.appendChild(empty);
      } else {
        // Roving tabindex: the section holds ONE tab stop, not one per row.
        // The same project renders into Favorites, Recent and All at once, so
        // a stop per row made Tab visit that project three times before it
        // left the panel. The remembered row survives a re-render; when it is
        // gone - filtered out, or never set - the stop falls to the first row.
        const stop =
          items.find(i => i.encoded_path === this._roving[key])?.encoded_path ??
          items[0].encoded_path;
        for (const item of items) {
          list.appendChild(
            this._renderRow(item, key, item.encoded_path === stop)
          );
        }
      }
      section.appendChild(list);
    }

    this._bodyEl.appendChild(section);
  }

  private _renderRow(
    session: ISession,
    sectionKey: SectionKey,
    isTabStop: boolean
  ): HTMLDivElement {
    const row = document.createElement('div');
    row.className = 'jp-AiAssistantsPanel-row';
    row.title = this._buildRowTooltip(session);
    // The row IS the primary control - without these it is reachable by mouse
    // only, and so is the context menu that carries every other action.
    row.setAttribute('role', 'button');
    // -1 is still focusable programmatically, which is what the arrow keys
    // below and the post-render focus restore both use.
    row.tabIndex = isTabStop ? 0 : -1;
    // Identity across a re-render, so the poll can put focus back where the
    // user left it.
    row.dataset.encodedPath = session.encoded_path;

    // Age emphasis: active within the last minute reads bright, idle over a
    // week dims; both decay or promote on the next refresh.
    if (session.file_mtime) {
      const age = Date.now() - session.file_mtime;
      if (age < 60_000) {
        row.classList.add('jp-mod-recentlyActive');
      } else if (age > 7 * 86_400_000) {
        row.classList.add('jp-mod-stale');
      }
    }

    const name = document.createElement('span');
    name.className = 'jp-AiAssistantsPanel-name';
    // The text ellipsises in a span of its own so the badges after it survive
    // truncation: appended into the ellipsising span they were clipped away
    // entirely at sidebar width, on exactly the long-named rows (DEF-41). Same
    // structure the Manage Sessions popup's branch rows already use.
    const nameText = document.createElement('span');
    nameText.className = 'jp-AiAssistantsPanel-nameText';
    nameText.textContent = this._lookupName(session);
    name.appendChild(nameText);
    // Branch icon plus total conversation count, only when the project holds
    // more than one. Inside the name span so it hugs the label text instead of
    // being flexed to the row's right edge.
    if (session.extra_sessions > 0) {
      const badge = document.createElement('span');
      badge.className = 'jp-AiAssistantsPanel-branchBadge';
      const icon = document.createElement('span');
      icon.className = 'jp-AiAssistantsPanel-branchBadgeIcon';
      branchIcon.element({ container: icon });
      badge.appendChild(icon);
      badge.appendChild(
        document.createTextNode(String(session.extra_sessions + 1))
      );
      name.appendChild(badge);
    }
    // A live worker owns this conversation, so a click stops it before
    // resuming. Marked so the difference is visible before the click, not a
    // surprise after it. No own title: a child title shadows the
    // row's, which would hide the path behind a two-character chip.
    if (this._descriptor.hasBgAgents && session.bg_id) {
      const bg = document.createElement('span');
      bg.className = 'jp-AiAssistantsPanel-bgBadge';
      bg.textContent = this._trans.__('bg');
      name.appendChild(bg);
    }
    row.appendChild(name);

    // The status dot (or the busy spinner in its place) leads the row
    // visually - CSS `order` puts it first - but follows the name in the DOM,
    // so a screen reader announces the project before its status sentence
    // rather than the same preamble ahead of every active row (DEF-PANE-183).
    const removing = this._removingPaths.has(session.encoded_path);
    if (removing) {
      row.classList.add('jp-mod-busy');
      row.setAttribute('aria-busy', 'true');
      const spinner = document.createElement('span');
      spinner.className = 'jp-AiAssistantsPanel-spinner';
      const busy = this._trans.__('Working...');
      spinner.title = busy;
      spinner.setAttribute('aria-label', busy);
      row.appendChild(spinner);
    } else {
      row.appendChild(this._renderIndicator(session));
    }

    // No star in the Favorites section - every row there is one by definition.
    // The star sits before the time so the minimum-width time column stays the
    // rightmost alignment anchor across all rows.
    if (session.favourite && sectionKey !== 'favourites') {
      // A marker, not a control. It carried a `title` that made it read as
      // one while a click fell through to the row and launched a terminal;
      // un-starring stays where every other row action lives, in the context
      // menu, rather than becoming a second hit target inside the row.
      const star = document.createElement('span');
      star.className = 'jp-AiAssistantsPanel-favStar';
      star.setAttribute('aria-label', this._trans.__('Favorite'));
      star.setAttribute('role', 'img');
      starFilledIcon.element({ container: star });
      row.appendChild(star);
    }

    // Always present (empty without an mtime) so the star column keeps the
    // same anchor across every row in the panel.
    const time = document.createElement('span');
    time.className = 'jp-AiAssistantsPanel-rowTime';
    time.textContent = session.file_mtime
      ? this._formatRelativeTime(session.file_mtime)
      : '';
    row.appendChild(time);

    row.addEventListener('click', () => {
      if (removing) {
        return;
      }
      // The row's own controls also make the conversation current, rather
      // than only opening it (DEF-PANE-349).
      void this._openSession(session, undefined, undefined, true);
    });
    row.addEventListener('contextmenu', e => {
      e.preventDefault();
      if (removing) {
        return;
      }
      this._activeSession = session;
      this._setActiveRow(row);
      void this._openContextMenu(session, e.clientX, e.clientY);
    });
    // The tab stop follows the focus, so tabbing out of the panel and back
    // returns to the row the user left rather than to the top of the section.
    // Focus arrives here from a click, an arrow key, or the post-render
    // restore, and all three should move the stop.
    row.addEventListener('focus', () => {
      this._roving[sectionKey] = session.encoded_path;
      for (const sibling of this._rowsBeside(row)) {
        sibling.tabIndex = sibling === row ? 0 : -1;
      }
    });
    row.addEventListener('keydown', e => {
      // Arrow keys move within the section - between sections is what the
      // section headers, which are tab stops of their own, are for. Live even
      // while the row is busy: moving the focus off a row being removed is
      // exactly what a user needs to be able to do.
      const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0;
      if (step !== 0 || e.key === 'Home' || e.key === 'End') {
        // Or the list scrolls under the moving focus.
        e.preventDefault();
        const rows = this._rowsBeside(row);
        const at = rows.indexOf(row);
        const to =
          e.key === 'Home'
            ? 0
            : e.key === 'End'
              ? rows.length - 1
              : // Clamped, not wrapped: at either end the arrow does nothing,
                // so the ends of the list stay findable by feel.
                Math.min(rows.length - 1, Math.max(0, at + step));
        rows[to]?.focus();
        return;
      }
      if (removing) {
        return;
      }
      if (e.key === 'Enter' || e.key === ' ') {
        // Space would scroll the list otherwise.
        e.preventDefault();
        // The keyboard's row click, so it makes the conversation current
        // exactly as the pointer's does (DEF-PANE-349).
        void this._openSession(session, undefined, undefined, true);
        return;
      }
      // The two keyboard routes to a context menu. Anchored on the row's own
      // rect, since there is no pointer to anchor on.
      if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
        e.preventDefault();
        this._activeSession = session;
        this._setActiveRow(row);
        const rect = row.getBoundingClientRect();
        void this._openContextMenu(session, rect.left, rect.bottom);
      }
    });

    return row;
  }

  /** The rows of one section, in render order - the row itself included. */
  private _rowsBeside(row: HTMLElement): HTMLElement[] {
    return Array.from(
      row.parentElement?.querySelectorAll<HTMLElement>(
        '.jp-AiAssistantsPanel-row'
      ) ?? []
    );
  }

  /** Leading status dot, or a placeholder that reserves its column. Which
   * states exist is a descriptor question, never an assistant question. */
  private _renderIndicator(session: ISession): HTMLElement {
    const dot = document.createElement('span');
    // A `title` alone is not announced by most screen readers, so the same
    // words go on an aria-label.
    if (this._descriptor.hasRemoteControl && session.remote_control) {
      dot.className = 'jp-AiAssistantsPanel-dot jp-AiAssistantsPanel-dotRemote';
      statusDotIcon.element({ container: dot });
      dot.title = this._trans.__('Remote control session is active');
      dot.setAttribute('aria-label', dot.title);
      return dot;
    }
    if (this._descriptor.hasLiveProcess && session.live) {
      dot.className = 'jp-AiAssistantsPanel-dot';
      statusDotIcon.element({ container: dot });
      dot.title = `A ${this._descriptor.label} session is active in this project`;
      dot.setAttribute('aria-label', dot.title);
      return dot;
    }
    dot.className = 'jp-AiAssistantsPanel-dotPlaceholder';
    return dot;
  }

  private _lookupName(s: ISession): string {
    return this._displayNames.get(s.project_path) ?? this._displayName(s);
  }

  private _buildRowTooltip(s: ISession): string {
    const lines: string[] = [this._lookupName(s)];
    lines.push(`Path: ${this._displayPath(s.project_path)}`);
    if (s.file_mtime) {
      // Absolute first: the tooltip is the one place an exact reference fits,
      // and the relative value is already on the row.
      lines.push(
        `Last activity: ${this._formatAbsoluteTime(
          s.file_mtime
        )} (${this._formatRelativeTime(s.file_mtime)})`
      );
    }
    if (s.message_count) {
      lines.push(`Messages: ${s.message_count}`);
    }
    if (s.extra_sessions > 0) {
      lines.push(`Conversations: ${s.extra_sessions + 1}`);
    }
    if (s.git_branch) {
      lines.push(`Branch: ${s.git_branch}`);
    }
    if (this._descriptor.hasRemoteControl && s.remote_control) {
      lines.push('Remote control: active');
    }
    if (this._descriptor.hasLiveProcess && s.live) {
      lines.push('Status: active');
    }
    if (this._descriptor.hasBgAgents && s.bg_id) {
      lines.push(
        `Background agent: ${s.bg_id} (click stops it and resumes here)`
      );
    }
    lines.push(...(this._hooks.tooltipLines?.(s) ?? []));
    const variant = this._resolvedVariant();
    if (variant) {
      // The row click launches with this, and the menu is the only other place
      // that says so.
      lines.push(`Launch mode: ${variant.label}`);
    }
    if (s.session_id) {
      lines.push(`Session id: ${s.session_id}`);
    }
    return lines.join('\n');
  }

  private _displayPath(absolute: string): string {
    if (!this._rootDir) {
      return absolute;
    }
    if (absolute === this._rootDir) {
      return '.';
    }
    if (absolute.startsWith(this._rootDir + '/')) {
      return absolute.slice(this._rootDir.length + 1);
    }
    return absolute;
  }

  /** Path relative to the JupyterLab server root (`''` for the root itself),
   * or null when the folder lies outside it - in which case the file browser
   * has no way to address it. */
  private _pathUnderRoot(absolute: string): string | null {
    if (!this._rootDir) {
      return null;
    }
    if (absolute === this._rootDir) {
      return '';
    }
    // `/` is its own separator, so the prefix must not gain a second one -
    // otherwise every path under a server rooted at `/` reads as outside it.
    const prefix = this._rootDir === '/' ? '/' : this._rootDir + '/';
    if (absolute.startsWith(prefix)) {
      return absolute.slice(prefix.length);
    }
    return null;
  }

  private _formatRelativeTime(epochMs: number): string {
    if (!epochMs) {
      return 'unknown';
    }
    const diff = Date.now() - epochMs;
    if (diff < 60_000) {
      return 'now';
    }
    if (diff < 3_600_000) {
      return `${Math.floor(diff / 60_000)}m ago`;
    }
    if (diff < 86_400_000) {
      return `${Math.floor(diff / 3_600_000)}h ago`;
    }
    if (diff < 30 * 86_400_000) {
      return `${Math.floor(diff / 86_400_000)}d ago`;
    }
    if (diff < 365 * 86_400_000) {
      return `${Math.floor(diff / (30 * 86_400_000))}mo ago`;
    }
    return `${Math.floor(diff / (365 * 86_400_000))}y ago`;
  }

  /** Local `YYYY-MM-DD HH:MM` - the absolute reference the relative label
   * cannot give. */
  private _formatAbsoluteTime(epochMs: number): string {
    const d = new Date(epochMs);
    const pad = (n: number): string => String(n).padStart(2, '0');
    return (
      `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
      `${pad(d.getHours())}:${pad(d.getMinutes())}`
    );
  }

  /** Branch entry display: conversation name plus short session id. Branches
   * share a project path, so the name and id are all that tell them apart. */
  private _branchDisplayName(b: IBranch): string {
    return branchMenuLabel(
      b.label,
      shortSessionId(b.session_id, this._descriptor.sessionIdPrefix)
    );
  }

  /** Menu-item label for a branch: display name, relative time, and a trailing
   * marker when a live worker owns the conversation. The marker lives in the
   * label rather than the icon, because both branch submenus need their icon
   * slot for their own intent, and words are what assistive tech reads. */
  private _branchMenuLabel(b: IBranch): string {
    const time = this._formatRelativeTime(b.file_mtime);
    const bg = this._descriptor.hasBgAgents && b.bg_id ? ' (bg)' : '';
    return `${this._branchDisplayName(b)} - ${time}${bg}`;
  }

  private _setRefreshSpinning(on: boolean): void {
    this._refreshBtn?.classList.toggle('jp-mod-spinning', on);
  }

  private _setActiveRow(row: HTMLElement | null): void {
    if (this._activeRowEl && this._activeRowEl !== row) {
      this._activeRowEl.classList.remove('jp-mod-active');
    }
    this._activeRowEl = row;
    row?.classList.add('jp-mod-active');
  }

  // --------------------------------------------------------------- commands

  private _cmd(action: string): string {
    return commandId(this._descriptor.id, action);
  }

  /** Launch modes that produce a menu variant - the assistant's own
   * skip-approval switch, under the assistant's own name. */
  private get _variantModes(): ILaunchMode[] {
    return this._descriptor.launchModes.filter(m => !!m.menuLabel);
  }

  /** The launch mode a PLAIN action resolves to right now, or null.
   *
   * Every marking below hangs off this rather than off `force`, because a mode
   * left on in settings is applied to the plain items too: marking only the
   * forced variant then puts the warning on the SAFER-looking of two entries
   * that build a byte-identical launch, and the unmarked one is the default
   * the user clicks. */
  private _resolvedVariant(): IResolvedLaunchMode | null {
    const resolved = resolvedLaunchModeEntry(
      this._descriptor.launchModes,
      this._modes
    );
    return resolved;
  }

  /** The variant suffix a plain item wears while that mode is in force. */
  private _variantSuffix(): string {
    const resolved = this._resolvedVariant();
    return resolved ? ` (${resolved.label})` : '';
  }

  /** Whether a forced variant would build the launch the plain item already
   * builds - a mode left on in settings makes the plain item carry it, so the
   * variant beside it would be a second entry for one outcome. */
  private _buildsSameLaunch(mode: ILaunchMode): boolean {
    const forced = resolveLaunchMode(
      this._descriptor.launchModes,
      this._modes,
      mode.id
    );
    return !!forced && forced === this._launchMode();
  }

  /** The glyph, only where the mode WIDENS what runs without asking. */
  private _variantIcon(): LabIcon | undefined {
    return this._resolvedVariant()?.unsafe ? shieldIcon : undefined;
  }

  /* These commands go on the private CommandRegistry built below, which only
     this panel's own row context menu reads. `describedBy` is metadata for
     the application registry's consumers - the palette, settings, other
     extensions - and none of them can see or invoke a command registered
     here. */
  private _setupCommands(): void {
    this._commands = new CommandRegistry();
    const active = (): ISession | null => this._activeSession;

    this._commands.addCommand(this._cmd('toggle-favourite'), {
      label: () =>
        active()?.favourite
          ? this._trans.__('Remove from Favorites')
          : this._trans.__('Add to Favorites'),
      icon: starFilledIcon,
      execute: () => {
        const s = active();
        if (s) {
          void this._toggleFavourite(s);
        }
      }
    });

    this._commands.addCommand(this._cmd('resume'), {
      // Resuming a conversation a live worker holds stops that worker first,
      // so a provider that has workers says which of the two this row gets.
      label: () => {
        const variant = this._resolvedVariant();
        const verb = this._hooks.resumeLabel?.(active()) ?? 'Resume';
        return variant ? `${verb} (${variant.label})` : verb;
      },
      icon: () => (this._resolvedVariant()?.unsafe ? shieldIcon : undefined),
      execute: () => {
        const s = active();
        if (s) {
          void this._openSession(s);
        }
      }
    });

    for (const mode of this._variantModes) {
      this._commands.addCommand(this._cmd(`resume-${mode.id}`), {
        // The same verb as the plain item, so a row a live worker holds says
        // here too that the worker is stopped first.
        label: () =>
          `${this._hooks.resumeLabel?.(active()) ?? 'Resume'} (${mode.menuLabel})`,
        icon: shieldIcon,
        // Absent while the plain item already resolves to this same mode - it
        // would be a second entry building an identical launch.
        isVisible: () => !this._buildsSameLaunch(mode),
        execute: () => {
          const s = active();
          if (s) {
            void this._openSession(s, mode.id);
          }
        }
      });
      this._commands.addCommand(this._cmd(`new-session-${mode.id}`), {
        label: `New session (${mode.menuLabel})`,
        icon: shieldIcon,
        isVisible: () => !this._buildsSameLaunch(mode),
        execute: () => void this._newSession(mode.id)
      });
      this._commands.addCommand(this._cmd(`branch-session-${mode.id}`), {
        label: mode.menuLabel as string,
        icon: shieldIcon,
        isVisible: () => !this._buildsSameLaunch(mode),
        execute: () => void this._branchSession(mode.id)
      });
    }

    this._commands.addCommand(this._cmd('open-terminal'), {
      label: this._trans.__('Open Terminal'),
      icon: terminalIcon,
      execute: () => {
        const s = active();
        if (!s) {
          return;
        }
        // JupyterLab's own command spawns a plain shell at the given cwd. That
        // cwd is interpreted relative to the contents manager root, not as an
        // absolute filesystem path, so it goes through _pathUnderRoot.
        const rel = this._pathUnderRoot(s.project_path);
        if (rel === null) {
          // A root the server has not sent yet is not a folder outside it
          // (DEF-134).
          Notification.warning(
            this._rootDir
              ? 'Folder is outside the JupyterLab root - cannot open a terminal there.'
              : 'Waiting for the server root - cannot open a terminal yet.',
            { autoClose: 4000 }
          );
          return;
        }
        this._app.commands
          .execute('terminal:create-new', { cwd: rel })
          .catch(err =>
            this._showActionError(
              'Could not open a terminal for this session - try again.',
              err
            )
          );
      }
    });

    this._commands.addCommand(this._cmd('show-in-filebrowser'), {
      label: this._trans.__('Show in File Browser'),
      icon: folderIcon,
      execute: () => {
        const s = active();
        if (!s) {
          return;
        }
        const rel = this._pathUnderRoot(s.project_path);
        if (rel === null) {
          // A root the server has not sent yet is not a folder outside it
          // (DEF-134).
          Notification.warning(
            this._rootDir
              ? 'Folder is outside the JupyterLab root - the file browser cannot show it.'
              : 'Waiting for the server root - the file browser cannot show it yet.',
            { autoClose: 4000 }
          );
          return;
        }
        // JupyterLab's go-to-path catches a failed read of the folder and
        // only logs it, so the folder is read here first (DEF-PANE-419-FB-OUTAGE).
        this._app.serviceManager.contents
          .get(rel, { content: false })
          .catch(err => {
            if (errorMessage(err) === NO_CONNECTION) {
              throw err;
            }
          })
          .then(() =>
            this._app.commands.execute('filebrowser:go-to-path', { path: rel })
          )
          .catch(err =>
            this._showActionError(
              'Could not open the project folder - try again.',
              err
            )
          );
      }
    });

    this._commands.addCommand(this._cmd('copy-path'), {
      label: this._trans.__('Copy Path'),
      icon: copyIcon,
      execute: () => {
        const s = active();
        if (s) {
          Clipboard.copyToSystem(s.project_path);
        }
      }
    });

    this._commands.addCommand(this._cmd('copy-session-id'), {
      label: this._trans.__('Copy Session ID'),
      icon: copyIcon,
      execute: () => {
        const id = active()?.session_id;
        if (id) {
          Clipboard.copyToSystem(id);
        }
      }
    });

    // The way back out of a hand-set tab colour for a conversation whose
    // terminal is not open. Clear on the tab itself is reported by the
    // colourful-tab extension as a choice with no colour and does drop the
    // override, but only for the conversation that terminal is running - so
    // without this item an override on a branch with no tab open would be
    // permanent on an assistant with no colour command, and on a native one
    // would hold until the next `/color` run in that conversation.
    //
    // It covers every conversation of the row, not just the current one: a
    // terminal opened on a branch files its colour under THAT branch, and this
    // row is the only surface offering the release. Absent while tab colouring
    // is off, where a reset would change nothing on screen. The count is on
    // the label because the conversations it reaches are not all on the row -
    // even at one, which may be a branch whose tab is not open - and every
    // other multi-target item in this menu names its number too.
    this._commands.addCommand(this._cmd('reset-colour'), {
      label: () => {
        const n = this._resettableColours.length;
        return n > 1 ? `Reset Tab Colours (${n})` : `Reset Tab Colour (${n})`;
      },
      isVisible: () => this._colouredTabs && this._resettableColours.length > 0,
      execute: () => void this._resetColours(this._resettableColours)
    });

    this._commands.addCommand(this._cmd('cleanup-parallel'), {
      label: () =>
        `Clean Up Parallel Sessions (${active()?.extra_sessions ?? 0})`,
      // Marked, like `Remove from ...` below it. The two share the group the
      // separator was added to protect, and both delete history that cannot be
      // recovered; leaving this one bare made the pair read as one dangerous
      // item beside an ordinary one (DEF-45). The sweep variant of the trash
      // glyph, because this one deletes several at once.
      icon: cleanupIcon,
      // Both history-deleting entries draw their icon in the error colour
      // (base.css).
      className: 'jp-AiAssistantsContextMenu-danger',
      isVisible: () => (active()?.extra_sessions ?? 0) > 0,
      execute: () => {
        const s = active();
        if (s) {
          void this._cleanupParallel(s);
        }
      }
    });

    this._commands.addCommand(this._cmd('switch-branch'), {
      label: args => String(args.label ?? ''),
      // The icon column carries the submenu's INTENT, never the row's state:
      // both branch submenus list the same conversations with the same labels,
      // so a state-driven icon would render them identically and a pointer
      // slip would switch the current conversation instead of opening one.
      icon: switchIcon,
      execute: args => {
        const s = active();
        const sessionId = String(args.session_id ?? '');
        if (s && sessionId) {
          void this._switchBranch(s, sessionId);
        }
      }
    });

    this._commands.addCommand(this._cmd('manage-sessions'), {
      label: () => `Manage Sessions... (${this._lastBranches.length})`,
      execute: () => this._openManagePopup('switch')
    });

    // The open submenu's copy of the item: same popup, but a row action
    // launches the conversation rather than making it current.
    this._commands.addCommand(this._cmd('manage-sessions-open'), {
      label: () => `Manage Sessions... (${this._lastBranches.length})`,
      execute: () => this._openManagePopup('open')
    });

    this._commands.addCommand(this._cmd('open-branch'), {
      // Names the mode the launch carries, like Resume, `+` and Branch Session
      // do - this item opens a terminal, so the mode in force applies to it and
      // this was the one launch surface that stayed silent about it.
      label: args => {
        const base = String(args.label ?? '');
        const variant = this._resolvedVariant();
        return variant ? `${base} (${variant.label})` : base;
      },
      // Intent glyph, not row state - see switch-branch above.
      icon: terminalIcon,
      execute: args => {
        const s = active();
        const sessionId = String(args.session_id ?? '');
        if (s && sessionId) {
          void this._openSession(s, undefined, sessionId);
        }
      }
    });

    this._commands.addCommand(this._cmd('branch-session'), {
      // Two positions, two identities. Inside the submenu the title already
      // says Branch Session, so the item only has to name WHICH launch it is.
      // Flattened to the top level - which happens exactly when every variant
      // suppresses itself - that title is gone with it, and an item reading
      // `Default (Bypass Approvals)`, or bare `Normal` on a row holding a
      // background agent, names no verb at all while sitting one row above the
      // entries that delete history (DEF-35).
      label: () =>
        this._visibleVariantCount() === 0
          ? this._trans.__('Branch Session%1', this._variantSuffix())
          : this._variantSuffix()
            ? this._trans.__('Default%1', this._variantSuffix())
            : this._trans.__('Normal'),
      // The suffix names the mode in words, but the icon slot is what marks
      // danger everywhere else in this menu - spending it on a branch glyph
      // left `Branch Session (Skip Permissions)` looking exactly as safe as
      // Show in File Browser while `Resume (Skip Permissions)` beside it wore
      // the shield. The branch glyph is the fallback, not the winner.
      icon: () =>
        this._variantIcon() ??
        (this._visibleVariantCount() === 0 ? branchIcon : undefined),
      execute: () => void this._branchSession()
    });

    this._commands.addCommand(this._cmd('rename-session'), {
      label: this._trans.__('Rename Session...'),
      icon: editIcon,
      // Absent, not disabled, for an assistant with no writable name: a
      // greyed item invites the user to find out why, and the answer is that
      // this assistant will never have one.
      isVisible: () => this._descriptor.canRename,
      execute: () => {
        const s = active();
        if (s) {
          void this._renameSession(s);
        }
      }
    });

    this._commands.addCommand(this._cmd('remove'), {
      label: `Remove from ${this._descriptor.label}`,
      icon: removeIcon,
      className: 'jp-AiAssistantsContextMenu-danger',
      execute: () => {
        const s = active();
        if (s) {
          void this._removeProject(s);
        }
      }
    });

    this._commands.addCommand(this._cmd('new-session'), {
      label: () => `New session${this._variantSuffix()}`,
      icon: () => this._variantIcon(),
      execute: () => void this._newSession()
    });

    this._buildMenus();
  }

  /** How many forced launch variants would actually render right now. Zero
   * means every variant builds the launch the plain item already builds, so a
   * menu offering both is a menu with one entry. */
  private _visibleVariantCount(): number {
    return this._variantModes.filter(m => !this._buildsSameLaunch(m)).length;
  }

  private _buildMenus(): void {
    // Dropdown for the header's plus button - same registry and styling as the
    // row context menu.
    this._newSessionMenu = this._menu();
    this._newSessionMenu.addItem({ command: this._cmd('new-session') });
    for (const mode of this._variantModes) {
      this._newSessionMenu.addItem({
        command: this._cmd(`new-session-${mode.id}`)
      });
    }

    // Lists the project's other conversations. Items are rebuilt on every
    // context-menu open from a fresh branches fetch.
    this._switchSubmenu = this._menu();
    this._switchSubmenu.title.label = this._trans.__(
      'Switch and Manage Sessions'
    );
    this._switchSubmenu.title.icon = switchIcon;

    // Opens a conversation directly in its own terminal, as opposed to the
    // switch submenu which only changes which one the row points at. Several
    // conversations can be open at once, independently.
    this._openBranchSubmenu = this._menu();
    this._openBranchSubmenu.title.label = this._trans.__(
      'Open Branched Conversation'
    );
    this._openBranchSubmenu.title.icon = terminalIcon;

    // Groups the branch launch modes.
    this._branchSessionMenu = this._menu();
    this._branchSessionMenu.title.label = this._trans.__('Branch Session');
    this._branchSessionMenu.title.icon = branchIcon;
    this._branchSessionMenu.addItem({ command: this._cmd('branch-session') });
    for (const mode of this._variantModes) {
      this._branchSessionMenu.addItem({
        command: this._cmd(`branch-session-${mode.id}`)
      });
    }

    this._contextMenu = this._menu();
    this._rebuildContextMenu(false);

    this._contextMenu.aboutToClose.connect(() => {
      // Only clear the visual highlight - do NOT null _activeSession. Lumino
      // fires aboutToClose BEFORE the activated item's command runs, so the
      // callback still needs to read it. The field is overwritten on the next
      // contextmenu open.
      this._setActiveRow(null);
      // A change pushed while the menu was open reads now. A microtask later,
      // because the menu is still attached while this signal fires.
      if (this._changeWaits) {
        queueMicrotask(() => this.sessionsChanged());
      }
    });
  }

  private _menu(commands: CommandRegistry = this._commands): Menu {
    // MenuSvg, not a plain Lumino Menu. Lumino's default renderer emits
    // `div.lm-Menu-itemSubmenuIcon` EMPTY, so every submenu here drew no caret
    // and `Branch Session`, which opens on hover, read exactly like the items
    // that act on click (DEF-42). MenuSvg's renderer is the one JupyterLab's
    // own menus use: it fills that div with the caret glyph, and otherwise
    // differs only in adding the stock menu-item icon sizing our items already
    // get from `base.css`.
    const menu = new MenuSvg({ commands });
    menu.addClass('jp-AiAssistantsContextMenu');
    return menu;
  }

  /** Open the header's context menu at the pointer. Its two commands are on
   * the application registry, where the plugin registers them once for every
   * panel. The menu is built on its first open and not with the menus above:
   * Lumino draws the items of a menu once they are added, and these two are
   * drawn from that registry. */
  private _openHeaderMenu(x: number, y: number): void {
    // A row menu that is still loading stands down, as it does for a newer
    // row menu, and its row loses the highlight.
    this._menuGeneration += 1;
    this._setActiveRow(null);
    if (!this._headerMenu) {
      this._headerMenu = this._menu(this._app.commands);
      this._headerMenu.addItem({ command: SYNC_FILE_BROWSER_COMMAND });
      this._headerMenu.addItem({
        command: MOVE_PANELS_COMMAND,
        args: { panel: this.id }
      });
    }
    this._headerMenu.open(x, y);
  }

  /** Rebuild the context menu's items. Lumino submenu items have no
   * `isVisible` hook, so the menu is rebuilt per open and a branch submenu is
   * inserted only when the row actually has branches - a capability the
   * provider lacks is absent, not shown and disabled. */
  private _rebuildContextMenu(withBranches: boolean): void {
    this._contextMenu.clearItems();
    const add = (action: string): void => {
      this._contextMenu.addItem({ command: this._cmd(action) });
    };

    add('resume');
    for (const mode of this._variantModes) {
      add(`resume-${mode.id}`);
    }
    add('open-terminal');
    add('show-in-filebrowser');
    add('toggle-favourite');
    add('rename-session');
    add('copy-path');
    add('copy-session-id');
    add('reset-colour');
    this._contextMenu.addItem({ type: 'separator' });
    if (withBranches) {
      this._contextMenu.addItem({
        type: 'submenu',
        submenu: this._openBranchSubmenu
      });
      this._contextMenu.addItem({
        type: 'submenu',
        submenu: this._switchSubmenu
      });
    }
    // A submenu holding one entry is a hover for nothing - it happens whenever
    // a mode is in force and the variant suppresses itself, same as the plus
    // button above.
    if (this._visibleVariantCount() === 0) {
      add('branch-session');
    } else {
      this._contextMenu.addItem({
        type: 'submenu',
        submenu: this._branchSessionMenu
      });
    }
    // The two entries that delete history get their own group. Lumino opens a
    // submenu on hover, so the pointer travels down-RIGHT across Branch
    // Session to reach its items and a slip lands here; a separator is the
    // only thing between that slip and a project's history.
    this._contextMenu.addItem({ type: 'separator' });
    add('cleanup-parallel');
    add('remove');
  }

  /** Open the row context menu, populating the branch submenus first when the
   * project holds more than one conversation. A fetch failure - or one too
   * slow to wait for - opens the menu without them rather than not at all.
   *
   * Everything before the menu is built is raced against one budget, because
   * every await here is a window in which the user right-clicks again. A
   * superseded open touches nothing: `clearItems` CLOSES an attached menu, so
   * a late arrival would shut the menu on screen and reopen its own elsewhere,
   * leaving `Remove` pointed at a project the user had abandoned - and a late
   * arrival that only refilled the submenus would leave the visible menu
   * listing another project's conversations under this one's label. */
  private async _openContextMenu(
    session: ISession,
    x: number,
    y: number
  ): Promise<void> {
    const generation = ++this._menuGeneration;
    // Fetched into a LOCAL. Nothing this open learns may reach a field or a
    // submenu before the guard below: those are read by whichever menu is on
    // screen, so a loser writing them retargets someone else's menu - down to
    // `Reset Tab Colours` dropping the colours of a project the user is not
    // looking at, since the colour store is keyed by provider, not by project.
    const branches = async (): Promise<IBranchesResponse | null> => {
      if (session.extra_sessions <= 0) {
        return null;
      }
      try {
        const fetched = await this._fetchBranches(session);
        // Kept under the project it describes, even when this open has already
        // given up on it: a project whose listing outruns the budget would
        // otherwise never show its branch submenus on ANY open. Never
        // `_lastBranches` - that is the menu's own state and is written after
        // the guard, for the row being opened, by whoever wins.
        this._branchCache = { path: session.encoded_path, data: fetched };
        return fetched;
      } catch {
        return null;
      }
    };
    // The reconcile is what MOVES a colour just picked on a tab into the
    // store, so without it the release stays invisible until the next tick -
    // the whole first half-minute after the gesture that creates the need.
    const colours = this._colours
      .load()
      .then(() => this._terminals.reconcileColours());

    // Nothing here may hold the menu hostage. `requestAPI` is bounded, but at
    // 60s - seventy-five times this budget - so a suspended connection would
    // otherwise cost the user Open, Copy Path and Remove for up to a minute;
    // past the budget the menu opens on what is already cached, and the work
    // completes for the next right-click.
    const data = await Promise.race([
      Promise.all([branches(), colours]).then(([fetched]) => fetched),
      new Promise<IBranchesResponse | null>(resolve =>
        window.setTimeout(() => resolve(null), MENU_STATE_BUDGET_MS)
      )
    ]);
    if (generation !== this._menuGeneration) {
      return;
    }
    // A fetch that lost the race may have landed since, or on an earlier open.
    // Only when one was actually attempted: `branches()` also answers null for
    // a row with no other conversations, and serving the cache there would
    // resurrect a list the user has just cleaned up - submenus offering
    // conversations that no longer exist, on every open, for good.
    const known =
      data ??
      (session.extra_sessions > 0 &&
      this._branchCache?.path === session.encoded_path
        ? this._branchCache.data
        : null);
    const branchList: IBranch[] = known?.branches ?? [];
    const hasBranches = branchList.length > 0;
    if (known) {
      this._lastBranches = branchList;
      this._lastBranchesCurrent = known.current;
      this._fillBranchSubmenus(branchList);
    }
    // Hand-set colours only. A branch's inherited tint is its identity, not a
    // preference to take back - offering it here would let one click scatter
    // every fork of the project to an unrelated colour. A branch list that did
    // not arrive narrows the scope to the row's own conversation, which the
    // label then states exactly - never to nothing, which would hide the only
    // way back out of a hand-set colour.
    this._resettableColours = Array.from(
      new Set([
        session.session_id,
        ...(hasBranches
          ? [this._lastBranchesCurrent, ...branchList.map(b => b.session_id)]
          : [])
      ])
    ).filter(
      id =>
        !!id &&
        this._colours.isOverride(id) &&
        // Not while its colour is still being written. `isOverride` answers
        // from the last CONFIRMED colour, so a capture replacing an existing
        // one leaves it true - and a release issued in that window is undone,
        // either by the capture landing after it or by the reconcile the
        // release itself runs.
        !this._colours.isPending(id)
    );
    this._rebuildContextMenu(hasBranches);
    this._contextMenu.open(x, y);
  }

  /** Refill both branch submenus for one project. Called only once an open has
   * proved it is still the current one - these are shared widgets, and the
   * menu on screen renders whatever they last held. */
  private _fillBranchSubmenus(branches: IBranch[]): void {
    // The submenu shows only the most recent few inline - fewest clicks for
    // often-used conversations; the full list plus management lives behind the
    // always-present Manage Sessions popup.
    const inline = branches.slice(0, INLINE_BRANCH_LIMIT);
    this._switchSubmenu.clearItems();
    this._switchSubmenu.title.label = `Switch and Manage Sessions (${branches.length})`;
    for (const b of inline) {
      this._switchSubmenu.addItem({
        command: this._cmd('switch-branch'),
        args: { session_id: b.session_id, label: this._branchMenuLabel(b) }
      });
    }
    this._switchSubmenu.addItem({ type: 'separator' });
    this._switchSubmenu.addItem({ command: this._cmd('manage-sessions') });

    // Same conversations, but each launches its own terminal directly.
    this._openBranchSubmenu.clearItems();
    this._openBranchSubmenu.title.label = `Open Branched Conversation (${branches.length})`;
    for (const b of inline) {
      this._openBranchSubmenu.addItem({
        command: this._cmd('open-branch'),
        args: {
          session_id: b.session_id,
          label: this._branchMenuLabel(b)
        }
      });
    }
    this._openBranchSubmenu.addItem({ type: 'separator' });
    this._openBranchSubmenu.addItem({
      command: this._cmd('manage-sessions-open')
    });
  }

  private _openManagePopup(mode: 'switch' | 'open'): void {
    const session = this._activeSession;
    if (!session) {
      return;
    }
    const current = this._lastBranchesCurrent || session.session_id;
    showManageSessionsPopup({
      trans: this._trans,
      mode,
      branches: this._lastBranches,
      current,
      currentName: `${this._lookupName(session)} (${shortSessionId(
        current,
        this._descriptor.sessionIdPrefix
      )})`,
      deleteToTrash: this._deleteToTrash,
      branchName: b => this._branchDisplayName(b),
      formatTime: ms => this._formatRelativeTime(ms),
      branchBadge: b => this._bgBadgeFor(b),
      openTitle: () => this._openBranchTitle(),
      onSwitch: id => void this._switchBranch(session, id),
      onOpen: id => void this._openSession(session, undefined, id),
      onDelete: ids => this._deleteBranches(session, ids),
      onRefetch: async () => (await this._fetchBranches(session)).branches,
      onSync: branches => {
        this._lastBranches = branches;
      }
    });
  }

  /** Tooltip for one Open button in the Manage Sessions popup. Same rule as the
   * Open Branched Conversation submenu: the button launches a terminal, so it
   * names the mode that launch carries. */
  private _openBranchTitle(): string {
    const base = 'Open this conversation in its own terminal';
    const variant = this._resolvedVariant();
    return variant ? `${base} (${variant.label})` : base;
  }

  /** The live-worker chip for a branch row, when the provider has workers at
   * all. Returning null lets the popup fall back to its fork marker. */
  private _bgBadgeFor(b: IBranch): HTMLElement | null {
    if (!this._descriptor.hasBgAgents || !b.bg_id) {
      return null;
    }
    const bg = document.createElement('span');
    bg.className = 'jp-AiAssistantsPanel-bgBadge';
    bg.textContent = this._trans.__('bg');
    bg.title = this._trans.__('Background agent: %1', b.bg_id);
    return bg;
  }

  // ---------------------------------------------------------------- polling

  private _startPolling(): void {
    if (this._pollHandle !== null) {
      return;
    }
    this._pollHandle = window.setInterval(() => {
      // Do not reshuffle rows while the user is in the context menu.
      if (this._contextMenu.isAttached) {
        return;
      }
      // Skip a tick while the previous one is unanswered. The poll fires
      // every 30s and a request is bounded at 60s, so against a hung server
      // this enqueued two for every one that could drain - and the colour
      // store serialises, so the backlog left `isPending` true for its whole
      // length, withholding the release affordance and making a fork await
      // the queue rather than its parent's colour.
      if (this._polling !== null) {
        return;
      }
      this._poll();
    }, POLL_INTERVAL_MS);
  }

  /** The server says this assistant's sessions changed (ACC-CLI-227): read
   * them through the poll's single-flight fetch. Unlike a poll tick it is
   * never dropped. It waits for an open row context menu to close, and one
   * that lands while a read is in flight reads once more after it, because
   * that read may have been answered before the change. */
  sessionsChanged(): void {
    if (this.isDisposed) {
      return;
    }
    if (this._contextMenu.isAttached || this._polling !== null) {
      this._changeWaits = true;
      return;
    }
    this._poll();
  }

  private _poll(): void {
    // A read sent now answers every change pushed before it.
    this._changeWaits = false;
    this._polling = this._fetch()
      .catch(err => this._showError(err))
      .finally(() => {
        this._polling = null;
        if (this._changeWaits) {
          this.sessionsChanged();
        }
      });
  }

  private _stopPolling(): void {
    if (this._pollHandle !== null) {
      window.clearInterval(this._pollHandle);
      this._pollHandle = null;
    }
  }

  private readonly _app: JupyterFrontEnd;
  private readonly _descriptor: IProviderDescriptor;
  private readonly _trans: TranslationBundle;
  private readonly _hooks: IProviderHooks;
  private readonly _serverSettings: ServerConnection.ISettings;
  private _rootDir = '';
  private _deleteToTrash = true;
  private readonly _fileBrowser: IDefaultFileBrowser | null;
  private readonly _colours: ColourStore;
  private readonly _terminals: TerminalManager;
  private readonly _expandedKey: string;
  private readonly _removingPaths: Set<string> = new Set();
  private _bodyEl!: HTMLDivElement;
  private _loadingEl: HTMLElement | null = null;
  private _errorEl: HTMLElement | null = null;
  private _refreshBtn: HTMLButtonElement | null = null;
  /** Clicks on the Refresh button - see `refresh`. */
  private _refreshClicks = 0;
  private _filterBtn: HTMLButtonElement | null = null;
  private _searchEl: HTMLInputElement | null = null;
  private _searchWrapEl: HTMLDivElement | null = null;
  private _searchClearEl: HTMLButtonElement | null = null;
  private _sessions: ISession[] | null = null;
  private _expanded: Record<SectionKey, boolean>;
  /** Which row carries each section's single tab stop, by encoded path. */
  private _roving: Partial<Record<SectionKey, string>> = {};
  private _commands!: CommandRegistry;
  private _contextMenu!: Menu;
  private _switchSubmenu!: Menu;
  private _openBranchSubmenu!: Menu;
  private _branchSessionMenu!: Menu;
  private _newSessionMenu!: Menu;
  private _headerMenu: Menu | null = null;
  /** Re-writes the `+` button's title. Set once the shell exists. */
  private _renameNewButton: (() => void) | null = null;
  private _lastBranches: IBranch[] = [];
  private _lastBranchesCurrent = '';
  private _colouredTabs = true;
  private _syncFileBrowser = true;
  private _resettableColours: string[] = [];
  /** Bumped per context-menu open, so a slow one that has been superseded
   * knows to touch nothing. */
  private _menuGeneration = 0;
  /** The last branch listing fetched, and the project it belongs to. Read only
   * when this open's own fetch did not arrive in time. */
  private _branchCache: { path: string; data: IBranchesResponse } | null = null;
  /** The number and session id of the newest action that decided each
   * project's current conversation, by encoded path - see `_switchBranch`
   * (DEF-PANE-349). The id is kept so a fork's late server writes can be
   * corrected by re-posting the newer decision. */
  private _currentTokens = new Map<
    string,
    { click: number; sessionId: string }
  >();
  /** The switch posts queued per project, by encoded path, and the click
   * number each project's chain posted last - see `_enqueueSwitch`. A chain
   * entry is removed when its last task settles; the posted number stays, so a
   * later task can tell an already-posted decision from a new one. */
  private _switchChains = new Map<string, Promise<void>>();
  private _postedClicks = new Map<string, number>();
  private _activeSession: ISession | null = null;
  private _activeRowEl: HTMLElement | null = null;
  private _pollHandle: number | null = null;
  /** The poll's own in-flight tick. Only the poll and a pushed change read it
   * - an explicit Refresh must always issue, however long the last poll is
   * taking. */
  private _polling: Promise<void> | null = null;
  /** A pushed change waits for the context menu to close or for the read in
   * flight to answer - see `sessionsChanged`. */
  private _changeWaits = false;
  /** Listing requests sent, and the number of the newest one drawn - see
   * `_fetch`. */
  private _fetchSent = 0;
  private _fetchDrawn = 0;
  /** The `_fetchSent` number at each removal's DELETE, by encoded path. A
   * listing sent before that number may still carry the removed project, so
   * `_fetch` drops it (DEF-PANE-351-WRITE-ORDER). */
  private readonly _removedAt = new Map<string, number>();
  /** A button is pressed in the list, and a redraw waits for its release -
   * see `_onRelease`. */
  private _pressed = false;
  private _redrawWaits = false;
  private _presentationMode: PresentationMode = DEFAULT_PRESENTATION_MODE;
  private _recentLimit: number = DEFAULT_RECENT_LIMIT;
  private _modes: Record<string, boolean> = {};
  private _displayNames: Map<string, string> = new Map();
  private _filter = '';
}

export namespace AssistantSessionsPanel {
  export interface IOptions {
    app: JupyterFrontEnd;
    descriptor: IProviderDescriptor;
    hooks?: IProviderHooks;
    /** JupyterLab's server root, for path display and file-browser hand-offs. */
    rootDir: string;
    /** JupyterLab's move-to-trash setting, so dialogs name the right outcome. */
    deleteToTrash?: boolean;
    terminalTracker?: ITerminalTracker | null;
    fileBrowser?: IDefaultFileBrowser | null;
    colourfulTabs?: IColourfulTabs | null;
    /** Bundle every user-visible string passes through. Optional so a
     * caller that does not translate keeps working - the null bundle
     * returns each string unchanged. */
    trans?: TranslationBundle;
  }
}
