// Run with playwright-cli run-code --filename against an isolated account with B saved.
async page => {
  const url = new URL(page.url());
  const credentials = url.hash.slice(1).split(':').map(decodeURIComponent);
  if (!credentials[0] || !credentials[1]) throw Error('Open the isolated app with #username:password');
  let release;
  const barrier = new Promise(resolve => release = resolve);
  const requests = [];
  let uploads = 0;
  await page.route('**/api/settings/provider-preference', async route => {
    if (route.request().method() === 'GET') await barrier;
    await route.continue();
  });
  page.on('request', request => {
    if (request.method() !== 'POST') return;
    const path = new URL(request.url()).pathname;
    if (path === '/api/chat') requests.push(request.postDataJSON());
    if (path === '/api/images') uploads++;
  });
  await page.getByPlaceholder('用户名').fill(credentials[0]);
  await page.getByPlaceholder('密码').fill(credentials[1]);
  const history = page.waitForResponse(r => new URL(r.url()).pathname === '/api/history' && r.ok());
  await page.locator('form.login button[type=submit]').click();
  await history;
  const input = page.locator('textarea[placeholder="输入数学问题，可附图片"]');
  await input.fill('provider race regression');
  await input.press('Enter');
  await new Promise(resolve => setTimeout(resolve, 350));
  if (requests.length || uploads) throw Error('Requests escaped the gate: ' + JSON.stringify({requests, uploads}));
  if (await input.inputValue() !== 'provider race regression') throw Error('Draft lost before preference resolved');
  const response = page.waitForResponse(r => new URL(r.url()).pathname === '/api/settings/provider-preference' && r.ok());
  release();
  const saved = await (await response).json();
  if (!saved.provider_id) throw Error('Fixture needs a saved nondefault provider');
  const provider = page.locator('details.panel select').first();
  await page.waitForFunction(id => document.querySelector('details.panel select')?.value === id, saved.provider_id);
  if (requests.length) throw Error('Blocked send was queued');
  await input.press('Enter');
  for (let i = 0; requests.length === 0 && i < 60; i++) await new Promise(resolve => setTimeout(resolve, 50));
  const metadata = await page.request.get(url.origin + '/api/settings');
  const settings = await metadata.json();
  const models = settings.providers.find(p => p.id === saved.provider_id).models;
  if (requests.length !== 1 || requests[0].provider_id !== saved.provider_id || !models.includes(requests[0].model)) {
    throw Error('Wrong request: ' + JSON.stringify(requests));
  }
  console.log('One request sent to ' + requests[0].provider_id + '/' + requests[0].model);
}
