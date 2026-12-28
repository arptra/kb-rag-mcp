import { chromium } from 'playwright'
import { pathToFileURL } from 'node:url'
import { resolve } from 'node:path'
import { mkdirSync } from 'node:fs'
import assert from 'node:assert/strict'
const browser = await chromium.launch({
  args: process.env.COCKPIT_SINGLE_PROCESS ? ['--single-process', '--no-zygote'] : [],
})
try {
  const page = await browser.newPage({
    viewport: { width: 1920, height: 1080 },
    timezoneId: 'Europe/Moscow',
    deviceScaleFactor: 1,
  })
  const errors: string[] = []
  page.setDefaultTimeout(5000)
  page.on('console', (msg) => {
    if (['error', 'warning'].includes(msg.type())) console.log(msg.type(), msg.text().slice(0, 320))
  })
  page.on('pageerror', (e) => {
    errors.push(e.message)
    console.log(e.message)
  })
  const path = 'docs/screenshots'
  mkdirSync(path, { recursive: true })
  const url = process.env.COCKPIT_URL || pathToFileURL(resolve('dist/Cockpit.html')).toString()
  await page.goto(url + '#demo')
  async function shot(name: string) {
    await page.waitForTimeout(550)
    await page.screenshot({ path: path + '/' + name + '.png', animations: 'disabled' })
    console.log(
      name,
      await page
        .locator('.panel .scroll')
        .evaluateAll((elements) => elements.map((e) => [e.clientHeight, e.scrollHeight])),
    )
  }
  await page.locator('.vertex').first().waitFor()
  await shot('01-map')
  const btn = (name: string) => page.getByRole('button', { name, exact: true })
  await btn('Сервисы').click()
  await page.getByText('ledger-api', { exact: true }).first().waitFor()
  await btn('Вызовы').click()
  await page.locator('.t-row').first().click()
  await page.locator('.details').waitFor()
  await shot('02-event')
  await btn('Закрыть детали').click()
  await page.getByLabel('Все статусы').selectOption('error')
  assert.equal(await page.locator('.t-row').count(), 1)
  await btn('Сбросить фильтры').click()
  await btn('Агенты').click()
  await shot('03-agents')
  await btn('Метрики').click()
  await shot('04-performance')
  await btn('Результат').click()
  assert.equal(await page.locator('.chain').count(), 0)
  await btn('Перейти к концу записи').click()
  await shot('05-result')
  assert.equal(await page.locator('.chain').count(), 6)
  await btn('Harness').click()
  await shot('06-harness')
  await btn('Расследование').click()
  await btn('К началу').click()
  assert.equal(await page.locator('.t-row').count(), 1)
  await page.getByLabel('Скорость').selectOption('16')
  await btn('Воспроизвести').click()
  await page.waitForTimeout(800)
  await btn('Пауза').click()
  assert.ok((await page.locator('.t-row').count()) > 1)
  await btn('Сессии').click()
  const probe = page.locator('.option').filter({ hasText: 'Проверка GigaCode' })
  if (await probe.count()) {
    await probe.click()
    await page.locator('.t-row').first().waitFor()
    await shot('07-cli')
  } else await btn('Сессии').click({ force: true })
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
