import { chromium, expect, test } from '@playwright/test'

import { send } from './harness'

for (const welcome of [false, true]) {
  test(`send submits exactly once with first-time welcome ${welcome ? 'present' : 'absent'}`, async () => {
    const browser = await chromium.launch({ executablePath: process.env.HERMES_E2E_CHROMIUM || undefined })
    const page = await browser.newPage()

    try {
      // The chat is mounted but inert while the optional discovery splash owns the stage.
      await page.setContent(`
        <div data-slot="composer-root" ${welcome ? 'inert' : ''}>
          <div contenteditable="true" style="width:400px;height:100px"></div>
        </div>
        ${welcome ? '<section data-slot="discovery-splash" data-splash="first-time" tabindex="-1">Welcome</section>' : ''}
        <script>
          window.submissions = [];
          const chat = document.querySelector('[data-slot="composer-root"]');
          const splash = document.querySelector('[data-slot="discovery-splash"]');
          splash?.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
              splash.remove();
              chat.removeAttribute('inert');
            }
          });
          chat.addEventListener('keydown', event => {
            if (event.key === 'Enter') {
              event.preventDefault();
              window.submissions.push(event.target.textContent);
              event.target.textContent = '';
            }
          });
        </script>
      `)
      await send(page, 'owned-welcome-probe')
      expect(await page.evaluate(() => (window as unknown as { submissions: string[] }).submissions)).toEqual([
        'owned-welcome-probe'
      ])
      await expect(page.locator('[data-slot="discovery-splash"]')).toHaveCount(0)
    } finally {
      await browser.close()
    }
  })
}
