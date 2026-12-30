import { Dialog } from '@jupyterlab/apputils';
import { Widget } from '@lumino/widgets';

/**
 * The renderer every dialog of this extension is built with. It marks the
 * footer, and `style/base.css` scopes its dialog rules - no focus rim on a
 * button focused by the mouse or by a dialog opened with the mouse (keyboard
 * focus keeps JupyterLab's rim), the reject buttons (Cancel, and Close in the
 * Open Callback popup) as
 * secondary surface buttons so the fill alone marks the primary - to a dialog
 * that holds the mark, so JupyterLab's own
 * dialogs keep their look. A renderer is the one hook that also reaches the
 * dialogs JupyterLab builds on our behalf: `InputDialog.getText` passes its
 * options through, and takes no class.
 */
export class DialogRenderer extends Dialog.Renderer {
  createFooter(
    buttons: ReadonlyArray<HTMLElement>,
    checkbox: HTMLElement | null
  ): Widget {
    const footer = super.createFooter(buttons, checkbox);
    footer.addClass('jp-AiAssistantsPanel-dialogFooter');
    return footer;
  }
}

export const dialogRenderer = new DialogRenderer();

/** The two-step destructive press: the first press arms, a second within 4 s
 * confirms. `changed` redraws the button after arming and after the lapse. */
export class TwoStepPress {
  constructor(private readonly _changed: () => void) {}

  armed = false;

  disarm(): void {
    this.armed = false;
    window.clearTimeout(this._timer);
  }

  /** True when this press confirms. */
  press(event: UIEvent): boolean {
    if (!this.armed) {
      this.armed = true;
      this._armedAt = event.timeStamp;
      this._timer = window.setTimeout(() => {
        this.disarm();
        this._changed();
      }, 4000);
      this._changed();
      return false;
    }
    // The second click of a double-click is not a confirmation (DEF-PANE-336):
    // a multi-click within 600 ms of arming is ignored. A later click confirms
    // whatever its detail, since the OS double-click interval can be longer
    // than the user's pause (DEF-PANE-338).
    if (event.detail > 1 && event.timeStamp - this._armedAt < 600) {
      return false;
    }
    this.disarm();
    return true;
  }

  private _timer = 0;
  private _armedAt = 0;
}
