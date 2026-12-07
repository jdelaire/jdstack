import { access, readFile, rename, rm } from 'node:fs/promises'
import { createHash, randomUUID } from 'node:crypto'
import { extname, relative, resolve, isAbsolute } from 'node:path'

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

const imageTypes = { '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png' }

async function loadVisual(visual, repo) {
  if (!repo) return { ...visual, problem: 'not loaded: render without --repo' }
  const type = imageTypes[extname(visual.path ?? '').toLowerCase()]
  const path = resolve(repo, visual.path ?? '')
  const inside = relative(repo, path)
  if (!type || !visual.path || inside.startsWith('..') || isAbsolute(inside)) return { ...visual, problem: 'not a repository image' }
  let bytes
  try {
    bytes = await readFile(path)
  } catch {
    return { ...visual, problem: 'missing' }
  }
  const digest = createHash('sha256').update(bytes).digest('hex')
  if (visual.sha256 && digest !== visual.sha256) return { ...visual, problem: 'changed since collection' }
  if (!visual.sha256) return { ...visual, problem: 'missing at collection' }
  return { ...visual, src: `data:${type};base64,${bytes.toString('base64')}` }
}

async function withVisuals(report, repo) {
  const items = report.shipped?.items
  if (!Array.isArray(items)) return report
  const loaded = await Promise.all(items.map(async item => Array.isArray(item?.visuals)
    ? { ...item, visuals: await Promise.all(item.visuals.map(visual => loadVisual(visual, repo))) }
    : item))
  return { ...report, shipped: { ...report.shipped, items: loaded } }
}

async function main() {
  const args = process.argv.slice(2)
  const repoFlag = args.indexOf('--repo')
  const repo = repoFlag >= 0 ? resolve(args.splice(repoFlag, 2)[1] ?? '') : null
  const [input, output] = args
  if (!input || !output || resolve(input) === resolve(output)) {
    throw new Error('Usage: node render_report.mjs <report.json> <out.pdf> [--repo <project root>]')
  }

  const report = await withVisuals(JSON.parse(await readFile(input, 'utf8')), repo)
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
