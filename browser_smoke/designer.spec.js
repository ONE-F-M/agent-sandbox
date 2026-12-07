// WI-000330 AC1: the Process Designer opens for a map on the baked site. Runs only when designer_status.sh said built (run_smoke.sh sets
// DESIGNER_BUILT=1); otherwise it is skipped and run_smoke.sh has already said why. Needs one BPMN Process Model on the site: the check
// opens the first one it finds, and says so when there is none.
const { test, expect } = require('@playwright/test');

const VIDEO_DIR = '/home/frappe/pw-output/video';
const PASSWORD = process.env.ADMIN_PASSWORD || 'admin';

test('the Process Designer opens for a map', async ({ browser, baseURL }) => {
  test.skip(process.env.DESIGNER_BUILT !== '1', 'the Process Designer is not built in this image');
  const context = await browser.newContext({ baseURL, recordVideo: { dir: VIDEO_DIR } });
  const page = await context.newPage();

  const login = await page.request.post('/api/method/login', { data: { usr: 'Administrator', pwd: PASSWORD } });
  expect(login.ok(), 'Administrator could not log in to the baked site').toBeTruthy();

  const found = await page.request.get('/api/resource/BPMN%20Process%20Model?fields=["name","process"]&limit_page_length=1');
  const maps = (await found.json()).data || [];
  test.skip(!maps.length, 'there is no map on the baked site to open');

  const { name, process: processName } = maps[0];  // not `process`: that would hide Node's process inside this test
  const response = await page.goto(`/processa/process/${encodeURIComponent(processName || name)}/diagram/${encodeURIComponent(name)}`);
  expect(response.ok(), 'the designer route did not answer').toBeTruthy();
  await expect(page.locator('.djs-container')).toBeVisible({ timeout: 60000 });

  await context.close();
});
