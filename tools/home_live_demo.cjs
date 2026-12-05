// Wholly synthetic fixtures and a real-browser gate for the home page live session cards (#70, server/static/index.html).
// No real captures, no live server: the page is served from the repository and /api/ is answered by this file.
// Run: node tools/home_live_demo.cjs --viewports [--browser msedge|chrome]
// Needs Playwright (developer/CI tooling only, deliberately not a project dependency).
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const id = n => `00000000-0000-7000-8000-${String(n).padStart(12,'0')}`;
const driver = (slug, display_name) => ({slug, display_name});

// Two parallel splits with the same track, type and field size, a converged session with two drivers, one with three
// (+N), one without a binding, and one with a long name and hostile markup.
const CARDS = [
  {id:id(1),track_name:'Synthetic Circuit',session_type:'Race',simulator_provider:'lmu',started_at:'2026-12-06T18:00:00Z',
    participant_count:24,verified_drivers:[driver('alex-example','Alex Example')]},
  {id:id(2),track_name:'Synthetic Circuit',session_type:'Race',simulator_provider:'lmu',started_at:'2026-12-06T18:00:00Z',
    participant_count:24,verified_drivers:[driver('sam-placeholder','Sam Placeholder')]},
  {id:id(3),track_name:'Synthetic International Raceway',session_type:'Qualifying',simulator_provider:'lmu',
    started_at:'2026-12-06T17:40:00Z',participant_count:31,
    verified_drivers:[driver('alex-example','Alex Example'),driver('sam-placeholder','Sam Placeholder')]},
  {id:id(4),track_name:'Synthetic Ring',session_type:'Practice',simulator_provider:'lmu',started_at:'2026-12-06T17:00:00Z',
    participant_count:12,verified_drivers:[driver('a','Driver A'),driver('b','Driver B'),driver('c','Driver C')]},
  {id:id(5),track_name:'Synthetic Park',session_type:'Race',simulator_provider:'lmu',started_at:'2026-12-06T16:00:00Z',
    participant_count:40,verified_drivers:[]},
  {id:id(6),track_name:'Synthetic Long Name Grand Prix Circuit of Placeholders',session_type:'Race',simulator_provider:'lmu',
    started_at:'2026-12-06T16:00:00Z',participant_count:40,
    verified_drivers:[driver('long','An Unusually Long Synthetic Display Name For Wrapping Checks'),driver('x','<img src=x onerror=alert(1)>')]},
];
// The last entry repeats the phone size with a deliberately wide font (Verdana on Windows, DejaVu Sans on Linux CI):
// text metrics differ between platforms, and the compact two-chip line must not depend on the local system font.
const WIDE_FONT = 'body{font-family:Verdana,"DejaVu Sans",sans-serif !important}';
const VIEWPORTS = [[1366,768,'Chromebook 1366x768'],[1280,800,'Chromebook 1280x800'],[768,1024,'tablet 768x1024'],[375,812,'phone 375x812'],
  [375,812,'phone 375x812 wide font',WIDE_FONT]];

async function verifyHome(channel) {
  const {chromium} = require('playwright');
  const repo = path.resolve(__dirname,'..'), output = path.join(repo,'build');
  fs.mkdirSync(output,{recursive:true});
  const html = fs.readFileSync(path.join(repo,'server/static/index.html'),'utf8').replace('__BUILD_LABEL__','Stintara · synthetic demonstration');
  const browser = await chromium.launch({headless:true,...(channel?{channel}:{})});
  const problems = [];
  try {
    for (const [width,height,label,css] of VIEWPORTS) {
      const page = await browser.newPage({viewport:{width,height},reducedMotion:'reduce',isMobile:width < 768,hasTouch:width < 768});
      page.on('console',m=>{ if (m.type()==='error') problems.push(`${label} console: ${m.text()}`); });
      page.on('pageerror',e=>problems.push(`${label} pageerror: ${e.message}`));
      page.on('dialog',d=>{ problems.push(`${label} dialog: ${d.message()}`); d.dismiss(); });
      await page.route('**/*',route => {
        const url = route.request().url();
        if (url.includes('/api/sessions/live')) return route.fulfill({json:CARDS});
        if (url.includes('/api/sessions/recent-results')) return route.fulfill({json:{items:[]}});
        if (url.includes('/api/')) return route.fulfill({status:404,json:{}});
        return route.fulfill({contentType:'text/html',body:html});
      });
      await page.goto('http://stintara.example.invalid/');
      await page.locator('.live-card').nth(CARDS.length - 1).waitFor();
      if (css) await page.addStyleTag({content:css});
      const m = await page.evaluate(() => {
        const box = e => e.getBoundingClientRect();
        return {
          docW:document.documentElement.scrollWidth,
          cards:[...document.querySelectorAll('.live-card')].map(card => {
            const c = box(card), chips = [...card.querySelectorAll('.chip')];
            return {chips:chips.map(e => ({text:e.textContent.trim(),href:e.getAttribute('href'),top:Math.round(box(e).top),
              clipped:e.scrollWidth > e.clientWidth + 1 || box(e).right > c.right + 1 || box(e).left < c.left - 1})),
              height:Math.round(c.height),overflowX:card.scrollWidth > card.clientWidth + 1};
          }),
          injected:document.querySelectorAll('#live img, #live script').length,
        };
      });
      const where = `${label}`;
      assert.ok(m.docW <= width,`${where}: no horizontal scrolling (${m.docW} > ${width})`);
      assert.equal(m.injected,0,`${where}: markup in driver names is not rendered`);
      m.cards.forEach((card,i) => {
        assert.ok(!card.overflowX,`${where}: card ${i} overflows horizontally`);
        assert.deepEqual(card.chips.filter(c => c.clipped).map(c => c.text),[],`${where}: card ${i} chips clipped`);
      });
      // Parallel splits: each card carries only its own driver.
      assert.deepEqual(m.cards[0].chips.map(c => c.href),['/drivers/alex-example/live'],`${where}: split 1`);
      assert.deepEqual(m.cards[1].chips.map(c => c.href),['/drivers/sam-placeholder/live'],`${where}: split 2`);
      // Two drivers stay compact on one line; three collapse to two chips plus +1; no binding means no chip.
      assert.equal(new Set(m.cards[2].chips.map(c => c.top)).size,1,`${where}: two chips on one line`);
      assert.deepEqual(m.cards[3].chips.map(c => c.text),['Driver A','Driver B','+1'],`${where}: +N`);
      assert.equal(m.cards[4].chips.length,0,`${where}: no chip without a verified driver`);
      await page.screenshot({path:path.join(output,`home-live-${width}x${height}${css ? '-wide-font' : ''}.png`),fullPage:true});
      if (width === 1366) {                                     // the chip is a real link to Driver Live
        await page.locator('.live-card').first().locator('a.chip').click();
        await page.waitForURL('**/drivers/alex-example/live');
      }
      await page.close();
    }
    assert.deepEqual(problems,[],'no JavaScript console errors or dialogs');
    console.log('home live cards gate passed');
  } finally { await browser.close(); }
}

module.exports = {CARDS};
if (require.main === module) {
  if (process.argv.includes('--viewports')) {
    const index = process.argv.indexOf('--browser');
    verifyHome(index < 0 ? undefined : process.argv[index+1]).catch(error => { console.error(error); process.exitCode = 1; });
  } else if (process.argv.includes('--json')) console.log(JSON.stringify(CARDS,null,2));
  else { console.error('Use --viewports [--browser msedge|chrome] or --json.'); process.exitCode = 1; }
}
