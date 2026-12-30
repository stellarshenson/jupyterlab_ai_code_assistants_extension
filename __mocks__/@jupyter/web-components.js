// `@jupyterlab/ui-components` imports this package and `react-components`,
// both ESM-only, which Jest cannot parse. No spec draws a web component.
module.exports = {
  addJupyterLabThemeChangeListener: () => undefined,
  applyJupyterTheme: () => undefined,
  jpButton: () => undefined,
  jpToolbar: () => undefined,
  provideJupyterDesignSystem: () => ({ register: () => undefined })
};
