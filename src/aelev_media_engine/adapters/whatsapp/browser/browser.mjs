import { chromium } from 'playwright-core';
import { mkdir, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { BeforeClick, channelAddress, Refusal } from './contract.mjs';

const web = 'https://web.whatsapp.com';
const main = '#main:visible, main:visible, [role="main"]:visible';
const qrCode =
  'canvas[aria-label*="scan" i], [data-ref] canvas, img[alt*="QR code" i]';
const signedIn =
  '#side, #pane-side, [aria-label="Chats"], [aria-label="Channels"]';
const composer =
  'footer [contenteditable="true"][role="textbox"], [contenteditable="true"][role="textbox"][aria-label*="update" i]';
const outgoing = '[data-id^="true_"]';
const confirmation =
  '[data-icon="msg-check"], [data-icon="msg-dblcheck"], [data-icon="status-check"], [data-icon="status-dblcheck"], [aria-label="Sent" i], [aria-label="Delivered" i], [aria-label*=" views" i]';
const attachment = /^(attach|add attachment|attach file|attach media)$/i;
const send = /^(send|send update|send message)$/i;
const tidy = (text) =>
  text
    .replace(/[\u200b\u200e\u200f]/g, '')
    .replace(/\r\n/g, '\n')
    .trim();

export function subscriberCount(text) {
  const match =
    /(?:^|\n)\s*(\d{1,3}(?:,\d{3})+|\d+)\s+(?:followers?|subscribers?)\s*(?:$|\n)/i.exec(
      text,
    );
  if (!match) return null;
  const count = Number(match[1].replaceAll(',', ''));
  return Number.isSafeInteger(count) ? count : null;
}

async function visible(locator) {
  const matches = locator.filter({ visible: true });
  return (await matches.count()) === 1 ? matches : null;
}

function readAddress(raw) {
  try {
    return channelAddress(raw);
  } catch {
    return null;
  }
}

async function clickControl(scope, name) {
  const control = await visible(
    scope
      .getByRole('button', { name })
      .or(scope.getByRole('menuitem', { name })),
  );
  if (!control) return false;
  await control.click();
  return true;
}

export class WhatsAppBrowser {
  constructor(page) {
    this.page = page;
    page.setDefaultTimeout(5000);
  }

  async state() {
    if (await this.page.locator(signedIn).filter({ visible: true }).count())
      return { status: 'connected' };
    const code = await visible(this.page.locator(qrCode));
    if (code)
      return {
        status: 'qr',
        qr:
          'data:image/png;base64,' +
          (await code.screenshot()).toString('base64'),
      };
    const unavailable = await this.page
      .getByText(
        /WhatsApp works with Google Chrome|Browser not supported|Update your browser/i,
      )
      .first()
      .isVisible();
    return { status: unavailable ? 'disconnected' : 'starting' };
  }

  async connected() {
    const page = this.page;
    const ready = page
      .locator(signedIn + ', ' + qrCode)
      .filter({ visible: true });
    await ready
      .first()
      .waitFor({ timeout: 12000 })
      .catch(() => {});
    const { status } = await this.state();
    if (status === 'connected') return;
    if (status === 'qr') throw new Refusal('authentication');
    throw new Refusal('temporary_failure', 503);
  }

  async direct(address) {
    await this.connected();
    // This is the WhatsApp Web link exposed by the public channel invitation.
    await this.page.goto(web + '/accept?channel_invite_code=' + address.id, {
      waitUntil: 'domcontentloaded',
    });
    await this.page.locator(main).first().waitFor({ timeout: 15000 });
    const channel = await this.inspect();
    if (!channel || channel.id !== address.id || !channel.can_publish) {
      throw new Refusal('permission', 403);
    }
    return channel;
  }

  async inspect() {
    const page = this.page;
    const panel = await visible(page.locator(main));
    if (!panel) return null;
    const header = panel.locator('header');
    if (!(await visible(header)) || !(await visible(panel.locator(composer))))
      return null;
    const titleElement = await visible(
      header.locator('[title]').filter({ visible: true }).first(),
    );
    const title =
      (titleElement ? await titleElement.getAttribute('title') : null) ||
      (await header
        .getByRole('heading')
        .first()
        .innerText()
        .catch(() => ''));
    if (!title?.trim()) return null;
    // Read only the channel header/info panel. Links in an arbitrary post are never evidence of identity.
    let subscribers = subscriberCount(await header.innerText());
    const fromHeader = await visible(header.locator('a[href*="/channel/"]'));
    let address =
      fromHeader && (await readAddress(await fromHeader.getAttribute('href')));
    if (!address) {
      const infoTrigger =
        (await visible(
          header.getByRole('button', {
            name: /^(channel info|channel details)$/i,
          }),
        )) || titleElement;
      if (!infoTrigger) return null;
      await infoTrigger.click();
      try {
        const info = page
          .locator(
            '[data-testid="drawer-right"], [role="dialog"], [aria-label="Channel info"]',
          )
          .filter({ visible: true });
        if ((await info.count()) === 1)
          subscribers ??= subscriberCount(await info.innerText());
        const link = await visible(info.locator('a[href*="/channel/"]'));
        if (link) address = await readAddress(await link.getAttribute('href'));
        else {
          const copy = await visible(
            info.getByRole('button', {
              name: /^(copy link|copy channel link|copy channel invitation link)$/i,
            }),
          );
          if (copy) {
            await page.evaluate(() => navigator.clipboard.writeText(''));
            await copy.click();
            address = await readAddress(
              await page.evaluate(() => navigator.clipboard.readText()),
            );
          }
        }
      } finally {
        await page.keyboard.press('Escape');
      }
    }
    return address
      ? {
          ...address,
          name: title.trim(),
          can_publish: true,
          ...(subscribers === null ? {} : { subscribers }),
        }
      : null;
  }

  async channels(rawUrl) {
    if (rawUrl !== null) return [await this.direct(channelAddress(rawUrl))];
    await this.connected();
    const page = this.page;
    const nav = await visible(
      page
        .getByRole('button', { name: /^Channels$/i })
        .or(page.getByRole('tab', { name: /^Channels$/i })),
    );
    if (!nav) throw new Refusal('interface_unavailable', 503);
    await nav.click();
    const sidebar = page.locator(
      '#pane-side:visible, [aria-label="Channel list"]:visible',
    );
    await sidebar.first().waitFor();
    const rows = sidebar
      .locator('[role="listitem"], [role="row"]')
      .filter({ visible: true });
    const found = new Map();
    for (;;) {
      for (let i = 0, length = await rows.count(); i < length; i++) {
        await rows.nth(i).click();
        const channel = await this.inspect();
        if (channel) found.set(channel.id, channel);
      }
      const moved = await sidebar.first().evaluate(async (list) => {
        const scroller = [list, ...list.querySelectorAll('*')].find(
          (node) =>
            node.scrollHeight > node.clientHeight &&
            ['auto', 'scroll'].includes(getComputedStyle(node).overflowY),
        );
        if (!scroller) return false;
        const before = scroller.scrollTop;
        scroller.scrollTop += scroller.clientHeight;
        await new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve)),
        );
        return scroller.scrollTop > before;
      });
      if (!moved) break;
    }
    return [...found.values()];
  }

  async prepare({ address, text, image }) {
    await this.direct(address);
    const panel = await visible(this.page.locator(main));
    const panelHandle = await panel.elementHandle();
    const headerHandle = await panel.locator('header').elementHandle();
    const identity = await this.page.evaluateHandle(
      ({ panel, header, id }) => {
        let changed = false;
        const observer = new MutationObserver(() => {
          changed = true;
        });
        observer.observe(header, {
          childList: true,
          characterData: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['title', 'href'],
        });
        const originalUrl = location.href;
        const valid = () =>
          !changed &&
          header.isConnected &&
          panel.isConnected &&
          panel.contains(header) &&
          location.href === originalUrl &&
          (function () {
            const link = header.querySelector('a[href*="/channel/"]');
            if (!link) return true; // inspect() already verified the link in this header's info panel.
            try {
              const parsed = new URL(link.href);
              return (
                ['whatsapp.com', 'www.whatsapp.com'].includes(
                  parsed.hostname,
                ) &&
                parsed.protocol === 'https:' &&
                parsed.pathname.replace(/\/$/, '') === '/channel/' + id
              );
            } catch {
              return false;
            }
          })();
        return { valid, stop: () => observer.disconnect() };
      },
      { panel: panelHandle, header: headerHandle, id: address.id },
    );
    const verified = await this.inspect();
    if (
      verified?.id !== address.id ||
      !(await identity.evaluate((proof) => proof.valid()))
    ) {
      throw new Refusal('permission', 403);
    }
    const original = await panel
      .locator(outgoing)
      .evaluateAll((items) => items.map((item) => item.dataset.id));
    let editor = await visible(panel.locator(composer));
    if (!editor) throw new Refusal('permission', 403);
    let scope = panel;
    if (image) {
      if (!(await clickControl(panel, attachment)))
        throw new Refusal('interface_unavailable', 503);
      const upload = this.page.locator(
        'input[type=file][accept*="image"]:not([disabled])',
      );
      if ((await upload.count()) !== 1)
        throw new Refusal('interface_unavailable', 503);
      await upload.setInputFiles(image);
      const caption = this.page.locator(
        '[contenteditable="true"][aria-label*="caption" i], [contenteditable="true"][aria-placeholder*="caption" i]',
      );
      await caption.first().waitFor();
      editor = await visible(caption);
      if (!editor) throw new Refusal('interface_unavailable', 503);
      scope = this.page;
    }
    await editor.fill('');
    await editor.focus();
    for (const [index, line] of text.split('\n').entries()) {
      if (index) await editor.press('Shift+Enter');
      if (line) await this.page.keyboard.insertText(line);
    }
    const action = await visible(scope.getByRole('button', { name: send }));
    if (
      !action ||
      !(await action.isEnabled()) ||
      tidy(await editor.innerText()) !== tidy(text)
    ) {
      throw new Refusal('interface_unavailable', 503);
    }
    const button = await action.elementHandle();
    const editorHandle = await editor.elementHandle();
    const sendGuard = await this.page.evaluateHandle(
      ({ button, editor, identity }) => {
        const valid = () =>
          identity.valid() && button.isConnected && editor.isConnected;
        let clicked = false;
        let blocked = false;
        const blockOtherTarget = (event) => {
          if (!blocked && valid() && button.contains(event.target)) {
            if (event.type === 'click') clicked = true;
            return;
          }
          blocked = true;
          event.preventDefault();
          event.stopImmediatePropagation();
        };
        const events = ['pointerdown', 'mousedown', 'mouseup', 'click'];
        return {
          acceptedClick: () => clicked && !blocked,
          arm() {
            if (!valid()) return false;
            for (const name of events)
              window.addEventListener(name, blockOtherTarget, true);
            return true;
          },
          release() {
            for (const name of events)
              window.removeEventListener(name, blockOtherTarget, true);
            identity.stop();
          },
        };
      },
      { button, editor: editorHandle, identity },
    );
    return {
      send: async () => {
        try {
          if (!(await sendGuard.evaluate((guard) => guard.arm())))
            throw new BeforeClick('interface_unavailable', 503);
          await button.click({ timeout: 5000 });
          if (!(await sendGuard.evaluate((guard) => guard.acceptedClick())))
            throw new Refusal('interface_unavailable', 503);
        } finally {
          await sendGuard.evaluate((guard) => guard.release()).catch(() => {});
          await Promise.all(
            [
              sendGuard,
              identity,
              panelHandle,
              headerHandle,
              button,
              editorHandle,
            ].map((h) => h.dispose()),
          );
        }
        const handle = await this.page.waitForFunction(
          ({ old, expected, withImage, outgoing }) => {
            const normalize = (s) =>
              s
                .replace(/[\u200b\u200e\u200f]/g, '')
                .replace(/\r\n/g, '\n')
                .trim();
            const matches = [
              ...document.querySelectorAll(
                '#main ' +
                  outgoing +
                  ', main ' +
                  outgoing +
                  ', [role="main"] ' +
                  outgoing,
              ),
            ].filter(
              (row) =>
                !old.includes(row.dataset.id) &&
                (!withImage ||
                  row.querySelector(
                    '[data-testid="image-thumb"] img, [data-testid="image-thumb"] canvas, [data-testid="image-msg"], img[alt="Photo" i], [aria-label*="Open photo" i] img',
                  )) &&
                [
                  ...row.querySelectorAll(
                    '.selectable-text,[data-testid="msg-text"],[data-testid="image-caption"]',
                  ),
                ].some((node) => {
                  const rendered = normalize(node.innerText ?? '');
                  if (rendered === expected) return true;
                  const heading = /^\*([^\n]+)\*\n\n/.exec(expected);
                  return (
                    !!heading &&
                    rendered ===
                      heading[1] + expected.slice(heading[0].length - 2) &&
                    [...node.querySelectorAll('b,strong')].some(
                      (bold) => bold.innerText === heading[1],
                    )
                  );
                }),
            );
            return matches.length === 1 ? matches[0].dataset.id : null;
          },
          { old: original, expected: tidy(text), withImage: !!image, outgoing },
          { timeout: 12000 },
        );
        const id = await handle.jsonValue();
        return typeof id === 'string' && /^[A-Za-z0-9@_.:-]{1,128}$/.test(id)
          ? id
          : null;
      },
    };
  }

  async published(address, messageId) {
    await this.direct(address);
    const panel = await visible(this.page.locator(main));
    if (!panel) return false;
    const row = panel
      .locator(outgoing)
      .and(panel.locator('[data-id="' + messageId + '"]'));
    await row.waitFor({ timeout: 5000 });
    return (
      !!(await visible(row)) &&
      (await row.locator(confirmation).first().isVisible())
    );
  }
}

export class Profiles {
  constructor(
    root,
    launch = (directory) =>
      chromium.launchPersistentContext(directory, {
        headless: false,
        channel: 'chromium',
        locale: 'en-US',
        viewport: { width: 1280, height: 900 },
        acceptDownloads: false,
        env: Object.fromEntries(
          [
            'HOME',
            'TMPDIR',
            'LANG',
            'PATH',
            'DISPLAY',
            'XAUTHORITY',
            'PLAYWRIGHT_BROWSERS_PATH',
          ]
            .filter((k) => process.env[k])
            .map((k) => [k, process.env[k]]),
        ),
      }),
  ) {
    this.root = root;
    this.launch = launch;
    this.sessions = new Map();
    this.opening = 0;
  }

  async get(id) {
    let session = this.sessions.get(id);
    if (session && !session.context.pages().includes(session.browser.page)) {
      await this.close(id);
      session = null;
    }
    if (!session) {
      if (this.sessions.size + this.opening >= 4)
        throw new Refusal('temporary_failure', 503);
      this.opening++;
      const path = join(this.root, id);
      let context;
      try {
        await mkdir(path, { recursive: true, mode: 0o700 });
        context = await this.launch(path);
      } catch (error) {
        this.opening--;
        throw error;
      }
      try {
        await context.grantPermissions(['clipboard-read', 'clipboard-write'], {
          origin: web,
        });
        const page = context.pages()[0] ?? (await context.newPage());
        await page.goto(web, { waitUntil: 'domcontentloaded', timeout: 30000 });
        session = { context, browser: new WhatsAppBrowser(page) };
        this.sessions.set(id, session);
      } catch (error) {
        await context.close();
        throw error;
      } finally {
        this.opening--;
      }
    }
    return session.browser;
  }

  async close(id) {
    const active = this.sessions.get(id);
    this.sessions.delete(id);
    if (!active) return;
    await active.context.close();
  }

  async discard(id) {
    await this.close(id);
    await rm(join(this.root, id), { recursive: true, force: true });
  }
}
