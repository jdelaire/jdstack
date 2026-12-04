import { access, readFile, rename, rm } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { resolve } from 'node:path'

async function playwright() {
  try {
    const { chromium } = await import('./node_modules/playwright/index.mjs')
    await access(chromium.executablePath())
    return chromium
  } catch (error) {
    if (error.code !== 'ERR_MODULE_NOT_FOUND' && error.code !== 'ENOENT') throw error
    return null
  }
}

async function main() {
  const [input, output] = process.argv.slice(2)
  if (!input || !output || resolve(input) === resolve(output)) {
    throw new Error('Usage: node render_report.mjs <report.json> <out.pdf>')
  }

  const report = JSON.parse(await readFile(input, 'utf8'))
  const chromium = await playwright()
  if (!chromium) {
    console.error('PDF render skipped: install the skill-local Playwright and bundled Chromium. JSON retained.')
    process.exitCode = 2
    return
  }

  const template = await readFile(new URL('./report-template.html', import.meta.url), 'utf8')
  const temporary = `${output}.${randomUUID()}.tmp`
  const browser = await chromium.launch({ channel: 'chromium' })
  try {
    const context = await browser.newContext({ offline: true })
    try {
      const page = await context.newPage()
      await page.setContent(template)
      await page.evaluate(data => window.renderReport(data), report)
      await page.pdf({
        path: temporary,
        format: 'A4',
        printBackground: true,
        displayHeaderFooter: true,
        headerTemplate: '<span></span>',
        footerTemplate: '<div style="font:8px Arial;color:#536365;display:flex;justify-content:space-between;width:100%;padding:0 53px;"><span>Private release record</span><span><span class="pageNumber"></span> / <span class="totalPages"></span></span></div>',
        margin: { top: '12mm', bottom: '15mm', left: '14mm', right: '14mm' },
      })
      await rename(temporary, output)
    } finally {
      await context.close()
    }
  } finally {
    try {
      await browser.close()
    } finally {
      await rm(temporary, { force: true })
    }
  }
}

main().catch(error => {
  console.error(error.message)
  process.exitCode = 1
})
