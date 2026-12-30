/**
 * Clear the scratch HOME, stores and stub binaries once the suite has ended.
 *
 * The matching sweep before the run lives in `webServer.command`: Playwright
 * starts the web server before `globalSetup`, so a setup-time sweep would
 * delete the fixtures the server had already seeded.
 *
 * The path is this run's alone, keyed by its port (DEF-49), so a teardown can
 * never sweep a directory a concurrent run is using. `playwright.config.js`
 * puts it on the environment it shares with this process.
 */
const fs = require('fs');

module.exports = async () => {
  fs.rmSync(process.env.JLAB_TEST_SCRATCH, {
    recursive: true,
    force: true
  });
};
