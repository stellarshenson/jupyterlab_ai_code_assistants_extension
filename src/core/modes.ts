// Launch-mode resolution: which single mode token, if any, one launch carries.
//
// Its own module because the panel is the only caller but not the only reader -
// the rule that one launch carries at most one mode is worth asserting on its
// own, and this file pulls in no JupyterLab surface.

import { ILaunchMode } from './types';

/**
 * The single launch-mode token for one action, or undefined for a plain launch.
 *
 * The payload carries at most one mode, because the server maps one token to
 * one flag. `force` wins outright - that is what the menu's variant entries
 * do. Otherwise the first switch that is on fires. Every mode is a boolean
 * skip-approval switch, so "on" always means the same thing.
 */
export function resolveLaunchMode(
  launchModes: ILaunchMode[],
  values: Record<string, boolean>,
  force?: string
): string | undefined {
  return force || resolvedLaunchModeEntry(launchModes, values)?.id;
}

/**
 * The mode a PLAIN launch would carry right now, as a descriptor entry.
 *
 * The panel marks and labels its plain menu items from this. A mode left on in
 * settings applies to the plain items too, so deciding the warning glyph from
 * the menu's `force` argument instead puts it on the safer-looking of two
 * entries that build an identical launch - and leaves the one the user clicks
 * unmarked. Answers the entry rather than the token so the caller can use the
 * assistant's own wording.
 */
export function resolvedLaunchModeEntry(
  launchModes: ILaunchMode[],
  values: Record<string, boolean>
): ILaunchMode | null {
  return launchModes.find(mode => values[mode.id] === true) ?? null;
}
