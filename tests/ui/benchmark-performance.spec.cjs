const {test, expect} = require('@playwright/test');

test('benchmark polling preserves unchanged DOM and stops when its workspace is hidden', async ({page}) => {
  const snapshots = new Map();
  let reads = 0;
  await page.route(/\/api\/benchmarks(?:\/studio|\/measured)?$/, async route => {
    if (route.request().method() !== 'GET') return route.continue();
    ++reads;
    const path = new URL(route.request().url()).pathname;
    if (!snapshots.has(path)) {
      const response = await route.fetch();
      snapshots.set(path, await response.json());
    }
    await route.fulfill({json:snapshots.get(path)});
  });
  await page.goto('/');
  await page.getByRole('button', {name:'Benchmarking', exact:true}).click();
  await expect(page.locator('[data-studio-history] h3')).toBeVisible();
  await expect(page.locator('[data-measured-history] h3')).toBeVisible();
  await expect(page.locator('#benchmark-status')).toContainText(/up to date|active/);
  await page.getByText('Find commit and build sources', {exact:true}).click();
  await expect(page.getByLabel('Repository', {exact:true})).not.toHaveValue('');
  await page.evaluate(() => {
    window.benchmarkNodes = ['#benchmark-jobs', '[data-studio-history]', '[data-measured-history]', '[data-tool-history]', '[aria-label="Prepared candidate sources"]']
      .map(selector => ({selector, children:[...document.querySelector(selector).childNodes]}));
    window.benchmarkOption = document.querySelector('[data-job-options]').firstChild;
  });
  const before = reads;
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('agentops-refresh', {detail:{manual:true}})));
  await expect.poll(() => reads).toBeGreaterThanOrEqual(before + 4);
  await expect.poll(() => page.evaluate(() => window.benchmarkNodes.every(({selector, children}) => {
    const current = [...document.querySelector(selector).childNodes];
    return current.length === children.length && children.every((child, index) => child === current[index]);
  }) && document.querySelector('[data-job-options]').firstChild === window.benchmarkOption)).toBe(true);
  await page.getByRole('button', {name:'Merge priority', exact:true}).click();
  // Let requests issued while the workspace was visible finish before measuring.
  await page.waitForTimeout(300);
  const hiddenReads = reads;
  await page.waitForTimeout(3000);
  expect(reads).toBe(hiddenReads);
  await page.getByRole('button', {name:'Benchmarking', exact:true}).click();
  await expect.poll(() => reads).toBeGreaterThan(hiddenReads);
});
