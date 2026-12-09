import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { test } from 'node:test';
import { chromium } from 'playwright-core';
import { Profiles, WhatsAppBrowser, subscriberCount } from '../browser.mjs';
import { channelAddress, post } from '../contract.mjs';
import { Delivery } from '../delivery.mjs';

const code = '0029VtestCHANNELAbCdEf01';
const url = 'https://whatsapp.com/channel/' + code;
const address = channelAddress(url);
const session = randomUUID();
function shell(wrong = false) {
  return `<!DOCTYPE html>
<div id="side"><button aria-label="Channels">Channels</button><div id="pane-side"><div role="listitem">Example</div></div></div>
<div id="main"><header><span title="Example">Example</span><a href="https://whatsapp.com/channel/${wrong ? '0029VsomeCHANNELAbCdEf02' : code}">Channel link</a></header>
<section></section><footer><div aria-label="Write an update" role="textbox" contenteditable="true"></div>
<button aria-label="Attach">Attach</button><button id="submit" aria-label="Send">Send</button></footer></div>
<script>
const stored=()=>JSON.parse(localStorage.getItem('posts') || '[]');
function draw(){const s=document.querySelector('section');s.replaceChildren();for(const v of stored()){
 const row=document.createElement('div');row.dataset.id=v.id;const span=document.createElement('span');span.className='selectable-text';const parts=v.text.split('\\n\\n');if(parts[0].startsWith('*') && parts[0].endsWith('*')) {
  const bold=document.createElement('strong');bold.innerText=parts.shift().slice(1,-1);span.append(bold,document.createElement('br'),document.createElement('br'),parts.join('\\n\\n'));
 }else span.innerText=v.text;row.append(span);
 if(v.image){const thumb=document.createElement('div');thumb.dataset.testid='image-thumb';thumb.append(document.createElement('canvas'));row.append(thumb);} const mark=document.createElement('i');mark.dataset.icon='msg-check';mark.innerText="✓";row.append(mark);s.append(row);
}}
draw();
document.querySelector('[aria-label="Attach"]').onclick=()=>{
 const file=document.createElement('input');file.type='file';file.accept='image/*';document.body.append(file);
 file.onchange=()=>{const edit=document.createElement('div');edit.contentEditable='true';edit.setAttribute('aria-label','Caption');document.body.append(edit);}
};
document.querySelector('#submit').onclick=()=>{const list=stored();const cap=document.querySelector('[aria-label=Caption]');const text=(cap||document.querySelector('[role=textbox]')).innerText;
 list.push({id:'true_channel_'+(list.length+1),text,image:!!cap});localStorage.setItem('posts',JSON.stringify(list));draw();};
</script>`;
}

test('Chromium opens the selected channel and confirms text and captioned photo after reloading', async (t) => {
  const folder = await mkdtemp(join(tmpdir(), 'aelev-wa-browser-'));
  const profile = new Profiles(folder, async (directory) => {
    const context = await chromium.launchPersistentContext(directory);
    await context.route('**/*', (route) =>
      route.fulfill({ contentType: 'text/html', body: shell() }),
    );
    return context;
  });
  const delivery = new Delivery(join(folder, 'receipts.sqlite'));
  t.after(async () => {
    await profile.close(session);
    delivery.close();
    await rm(folder, { recursive: true, force: true });
  });
  const driver = await profile.get(session);
  assert.equal((await driver.state()).status, 'connected');
  assert.deepEqual(await driver.channels(null), [
    { ...address, name: 'Example', can_publish: true },
  ]);
  for (const [index, image] of [
    null,
    {
      mime_type: 'image/png',
      data: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVQYV2P4DwQACfsD/Qf4aksAAAAASUVORK5CYII=',
    },
  ].entries()) {
    const input = post({
      request_id: randomUUID(),
      channel_url: url,
      channel_id: code,
      text: '*Title*\n\nExample post',
      image,
    });
    const result = await delivery.publish(session, input, driver);
    assert.equal(result.status, 'published');
    assert.equal(result.message_id, 'true_channel_' + (index + 1));
  }
  await profile.close(session);
  const again = await profile.get(session);
  assert.equal(await again.published(address, 'true_channel_2'), true);
  assert.equal(await again.page.locator('[data-id]').count(), 2);
});

test('Chromium rejects same title when the visible channel link points elsewhere', async (t) => {
  const root = await mkdtemp(join(tmpdir(), 'aelev-wa-mismatch-'));
  const profiles = new Profiles(root, async (path) => {
    const c = await chromium.launchPersistentContext(path);
    await c.route('**/*', (r) =>
      r.fulfill({ contentType: 'text/html', body: shell(true) }),
    );
    return c;
  });
  t.after(async () => {
    await profiles.close(session);
    await rm(root, { recursive: true, force: true });
  });
  const browser = await profiles.get(session);
  await assert.rejects(
    () => browser.prepare({ address, text: 'Do not send here' }),
    (e) => e.reason === 'permission',
  );
  assert.equal(await browser.page.locator('[data-id]').count(), 0);
});

test('only exact subscriber counts from the channel panel become metrics', () => {
  assert.equal(subscriberCount('Example\n1,234 followers'), 1234);
  assert.equal(subscriberCount('Example\n0 subscribers'), 0);
  assert.equal(subscriberCount('Example\n1.2K followers'), null);
  assert.equal(subscriberCount('Example\nFollowers'), null);
});

test('a delayed signed-in UI can hydrate after a cold start', async (t) => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(
    '<div>Loading</div><script>setTimeout(()=>{document.body.id="side";},300)</script>',
  );
  await new WhatsAppBrowser(page).connected();
});

test('channel change between preparation and send cannot click the replacement button', async (t) => {
  const folder = await mkdtemp(join(tmpdir(), 'aelev-wa-switch-'));
  const profiles = new Profiles(folder, async (path) => {
    const c = await chromium.launchPersistentContext(path);
    await c.route('**/*', (r) =>
      r.fulfill({ contentType: 'text/html', body: shell() }),
    );
    return c;
  });
  t.after(async () => {
    await profiles.close(session);
    await rm(folder, { recursive: true, force: true });
  });
  const browser = await profiles.get(session);
  const prepared = await browser.prepare({
    address,
    text: 'Only for the first channel',
  });
  await browser.page.evaluate(() => {
    const header = document.querySelector('header');
    header.querySelector('a').href =
      'https://whatsapp.com/channel/0029VsomeCHANNELAbCdEf02';
    const replacement = document.querySelector('#submit').cloneNode(true);
    replacement.addEventListener('click', () => {
      document.body.dataset.wrong = 'clicked';
    });
    document.querySelector('#submit').replaceWith(replacement);
  });
  await assert.rejects(() => prepared.send());
  assert.equal(
    await browser.page.locator('body').getAttribute('data-wrong'),
    null,
  );
  assert.equal(await browser.page.locator('[data-id]').count(), 0);
  const second = await browser.prepare({
    address,
    text: 'Only for the first channel',
  });
  await browser.page.evaluate(() => {
    window.addEventListener(
      'pointerdown',
      () => {
        document.querySelector('header a').href =
          'https://whatsapp.com/channel/0029VsomeCHANNELAbCdEf02';
      },
      { once: true, capture: true },
    );
  });
  await assert.rejects(() => second.send());
  assert.equal(await browser.page.locator('[data-id]').count(), 0);
});
