const {test, expect} = require('@playwright/test');

test('opening merge priority does not load hidden workspaces', async ({page}) => {
  const requests = [];
  page.on('request', request => { if (request.url().includes('/api/')) requests.push(new URL(request.url())); });
  await page.addInitScript(() => localStorage.setItem('agentops-view','priority'));
  await page.goto('/');
  await expect(page.locator('.priority-row').first()).toBeVisible();
  expect(requests.filter(url => url.pathname==='/api/report')).toHaveLength(0);
  expect(requests.filter(url => url.pathname==='/api/benchmarks')).toHaveLength(0);
  expect(requests.filter(url => url.pathname==='/api/allowances')).toHaveLength(0);
  expect(requests.filter(url => url.pathname==='/api/maintenance'&&!url.search)).toHaveLength(0);
});

test('toolbar refresh targets the active workspace', async ({page}) => {
  await page.addInitScript(() => localStorage.setItem('agentops-view','updates'));
  await page.goto('/');
  await expect(page.locator('#maintenance-view h1')).toHaveText('PR updates');
  const reportRequests = [];
  page.on('request', request => {if(request.url().includes('/api/report'))reportRequests.push(request.url());});
  const response = page.waitForResponse(r=>new URL(r.url()).pathname==='/api/maintenance'&&!new URL(r.url()).search);
  await page.getByRole('button',{name:'Refresh dashboard',exact:true}).click();
  expect((await response).status()).toBe(200);
  expect(reportRequests).toHaveLength(0);
});

test('benchmark tools reuse authorization while refreshing independently', async ({page}) => {
  const launcher = [];
  page.on('request', request => {if(new URL(request.url()).pathname==='/api/launcher')launcher.push(request.url());});
  await page.addInitScript(() => localStorage.setItem('agentops-view','benchmarks'));
  await page.goto('/');
  await expect(page.locator('.studio-templates article').first()).toBeVisible();
  await page.evaluate(async () => {
    const responses=await Promise.all(Array.from({length:8},()=>window.agentopsApi.authorizedFetch('/api/benchmarks/studio')));
    if(responses.some(r=>!r.ok))throw Error('Protected status failed');
  });
  expect(launcher).toHaveLength(1);
});

test('Reviews refresh retains unchanged queue, detail and session choices', async ({page}) => {
  await page.addInitScript(() => {
    localStorage.setItem('agentops-view','reviews');
    localStorage.setItem('reviewer-auto-refresh','false');
  });
  await page.goto('/');
  await expect(page.locator('#queue .job').first()).toBeVisible();
  await expect(page.locator('#detail')).toHaveAttribute('aria-busy','false');
  const retained = await page.evaluate(async () => {
    const queue=document.querySelector('#queue .job'), detail=document.querySelector('#detail .session-record'), option=document.querySelector('#run option');
    await refresh(true);
    return {queue:queue===document.querySelector('#queue .job'),detail:detail===document.querySelector('#detail .session-record'),option:option===document.querySelector('#run option')};
  });
  expect(retained).toEqual({queue:true,detail:true,option:true});
});

test('global Main CI alerts update without loading the hidden maintenance workspace', async ({page}) => {
  await page.addInitScript(() => localStorage.setItem('agentops-view','priority'));
  await page.route('**/api/maintenance?summary=1',route=>route.fulfill({json:{alert:true}}));
  await page.goto('/');
  await expect(page.locator('#main-ci-alert')).toBeVisible();
  await expect(page.locator('#maintenance-view')).toBeHidden();
});
