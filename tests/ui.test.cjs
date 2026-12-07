const assert = require('node:assert/strict');
const {test} = require('node:test');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function weatherScript() {
  return readFileSync(path.join(__dirname, '../server/static/weather.js'), 'utf8');
}

async function render(file, data, ok=true, status=200) {
  const html = readFileSync(path.join(__dirname, '../server/static', file), 'utf8');
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace('__WEATHER_UI__', weatherScript()).replace('__DRIVER_SLUG__', '"driver"').replace('__SESSION_ID__', '"session"');
  const root = {innerHTML: '', textContent: ''};
  const recent = {innerHTML: '', textContent: ''};
  const selector = {innerHTML:'', value:'', addEventListener() {}};
  const fuel = {innerHTML:'',textContent:''};
  let finish, scheduled = 0;
  const done = new Promise(resolve => { finish = resolve; });
  vm.runInNewContext(script, {
    document: {querySelector: value => value === '#focus' ? selector : value === '#fuel' ? fuel : value === '#recent' ? recent : root},
    URL, location:{href:'http://localhost/sessions/session/live'}, history:{replaceState() {}},
    fetch: async url => ({ok, status, json: async () => typeof data === 'function' ? data(url) : data}),
    setTimeout: () => { scheduled++; finish(); },
  });
  // A page that stops polling (final 404) never schedules another refresh, so do not wait for one forever.
  await Promise.race([done, new Promise(resolve => setTimeout(resolve, 100))]);
  await new Promise(resolve => setImmediate(resolve));
  root.recent = recent;
  root.scheduled = scheduled;
  return root;
}

test('frontpage lists separate sessions with escaped metadata and links', async () => {
  assert.match((await render('index.html', [])).innerHTML, /No live sessions/);
  const root = await render('index.html', [{id:'one', track_name:'<img onerror=alert(1)>',
    session_type:'Race', participant_count:50}, {id:'two',track_name:'Same track'}]);
  assert.match(root.innerHTML, /&lt;img/);
  assert.doesNotMatch(root.innerHTML, /<img/);
  assert.match(root.innerHTML, /50 participants/);
  assert.match(root.innerHTML, /\/sessions\/one\/live/);
  assert.match(root.innerHTML, /\/sessions\/two\/live/);
});

test('driver page includes tyre readings, standings and offline/error states', async () => {
  const root = await render('live.html', {live:true, driver:{display_name:'<script>bad</script>'},
    session:{track_name:'Imola', session_type:'Race'}, participants:[{is_stintara_driver:true,
      display_name:'<b>Driver</b>', car_name:'Porsche', in_pits:true, position:1}],
    strategy:{fuel_l:42, tyre_remaining_fl:1, tyre_remaining_fr:0, tyre_pressure_fl_kpa:175,
      tyre_temp_inner_fl_c:80, tyre_temp_mid_fl_c:90, tyre_temp_outer_fl_c:100, tyre_brake_temp_fl_c:450}});
  for (const value of ['100.0%', '0.0%', '175.0 kPa', '80.0 °C', '450.0 °C', 'PIT', '42.0 L']) {
    assert.ok(root.innerHTML.includes(value), value);
  }
  assert.doesNotMatch(root.innerHTML, /<script>|<b>/);
  assert.match((await render('live.html', {live:false,driver:{display_name:'Driver'}})).innerHTML, /Offline/);
  assert.match((await render('live.html', null, false, 404)).textContent, /Driver not found/);
});

test('vehicle fallback identifies model, manufacturer, entry and class honestly', async () => {
  const participants = [
    {vehicle_model:'Model A', manufacturer:'Brand A', entry_name:'Entry A'},
    {manufacturer:'Brand B', entry_name:'Entry B'},
    {entry_name:'<Entry C>', vehicle_class:'GT3'},
    {car_name:'Legacy Entry'}, {vehicle_class:'LMP2'}, {},
  ];
  const root = await render('live.html', {live:true, driver:{display_name:'Driver'},
    session:{track_name:'Sebring International Raceway',session_type:'Practice'}, participants,
    strategy:{tyre_remaining_fl:.987, tyre_pressure_fl_kpa:null, tyre_temp_inner_fl_c:null}});
  for (const expected of ['Vehicle / entry', 'Model</div><div>Model A', 'Manufacturer</div><div>Brand B',
                          'Entry</div><div>&lt;Entry C&gt;', 'Entry</div><div>Legacy Entry', 'Class</div><div>LMP2', '98.7%', '<td>—</td>']) {
    assert.ok(root.innerHTML.includes(expected), expected);
  }
  assert.doesNotMatch(root.innerHTML, /<th>Car<\/th>|Entry A|Entry B|0\.0 kPa|-273\.1/);
});

test('each standings fallback is typed, escaped and independent of entry keywords', async () => {
  const cases = [
    [{vehicle_model:'<Model & "A">', manufacturer:'unused brand', entry_name:'unused entry'}, 'Model', '&lt;Model &amp; &quot;A&quot;&gt;'],
    [{manufacturer:"<Brand 'B'>", entry_name:'unused entry'}, 'Manufacturer', '&lt;Brand &#39;B&#39;&gt;'],
    [{entry_name:'BMW GT3 Custom Team', vehicle_class:'unused class'}, 'Entry', 'BMW GT3 Custom Team'],
    [{vehicle_model:' ', manufacturer:'', entry_name:' ', vehicle_class:'<LMGT3>'}, 'Class', '&lt;LMGT3&gt;'],
    [{car_class:'LMP2'}, 'Class', 'LMP2'],
  ];
  for (const [participant, label, value] of cases) {
    const root = await render('live.html', {live:true, driver:{display_name:'Driver'},
      session:{track_name:'Track', session_type:'Race'}, participants:[{...participant, is_stintara_driver:true}]});
    assert.ok(root.innerHTML.includes(`<td><div class="muted">${label}</div><div>${value}</div></td>`));
    assert.ok(root.innerHTML.includes(`${label}: ${value}`));
    assert.doesNotMatch(root.innerHTML, /unused|<Model|<Brand|<LMGT3>|<th>Car<\/th>/);
  }
  assert.match((await render('live.html', null, false, 500)).textContent, /Live data unavailable/);
});

test('spectator renders full synthetic field, unknown gaps, escaping and offline state', async () => {
  const participants = Array.from({length:60}, (_, i) => ({id:String(i), display_name:'<Driver>',
    position:i+1, vehicle_class:'<GT3>', entry_name:'Entry', gap_to_leader:-2, interval:3,
    total_laps:0, last_lap_time:null, in_pits:i===0, driver_slug:i===0 ? 'test' : null}));
  const data = {live:true, session:{id:'session',track_name:'Synthetic track',session_type:'Race'},participants};
  const root = await render('session.html', data);
  assert.equal((root.innerHTML.match(/&lt;Driver&gt;/g)||[]).length, 60);
  assert.match(root.innerHTML, /Receiving scoring/);
  assert.match(root.innerHTML, /\/drivers\/test\/live/);
  assert.match(root.innerHTML, /<td>60<\/td>/);
  assert.match(root.innerHTML, /PIT/);
  assert.doesNotMatch(root.innerHTML, /<Driver>|<GT3>/);
  const timing=helpers();
  assert.equal(timing.gapText(participants[0],true),'—');
  assert.equal(timing.intervalText(participants[0],true),'—');
  assert.match((await render('session.html', {...data,live:false})).innerHTML, /No live scoring/);
  assert.match((await render('session.html', {...data,participants:[]})).innerHTML, /No participants/);
  const gone = await render('session.html', null,false,404);
  assert.match(gone.innerHTML, /Session not available/);
  assert.match(gone.innerHTML, /href="\/history"/);
  assert.equal(gone.scheduled, 0);   // a 404 is final: no further polling
  assert.match((await render('session.html', null,false,500)).textContent, /Retrying/);
});


const syntheticId = i => `019a0000-0000-7000-8000-${String(i).padStart(12,'0')}`;
const syntheticField = count => Array.from({length:count}, (_, i) => ({id:syntheticId(i+1),
  display_name:'Synthetic Driver', position:i+1, vehicle_class:'Synthetic Class',
  total_laps:4, finish_status:0, pitstops:0, last_lap_time:123.456, best_lap_time:122.345, driver_slug:null}));
const sessionData = participants => ({live:true,session:{id:syntheticId(99),track_name:'Synthetic Track'},participants});
function spectatorScript() {
  return readFileSync(path.join(__dirname, '../server/static/session.html'), 'utf8')
    .match(/<script>([\s\S]*?)<\/script>/)[1].replace('__WEATHER_UI__', weatherScript()).replace('__SESSION_ID__', JSON.stringify(syntheticId(99)));
}
function helpers() {
  const context = vm.createContext({URL});
  vm.runInContext(spectatorScript().split('const sessionId =')[0], context);
  return context;
}
async function sessionHarness(data, query='', fuelReply=null) {
  const root = {innerHTML:'',textContent:'',addEventListener(name, listener) { this[name] = listener; }};
  const selector = {innerHTML:'',value:'',addEventListener(name, listener) { this[name] = listener; }};
  const scrolls = {'#full-scroll':{scrollLeft:31,scrollTop:400,focus() {this.focused=true;}},
    '#relative-scroll':{scrollLeft:17,scrollTop:20},'#comparison-panel':{scrollTop:12},'#weather-panel':{scrollTop:5},
    '#fuel-toggle':{focus() {this.focused=true;}}};
  const location = {href:'http://localhost/sessions/session/live'+query};
  const replacements = [], fuelRequests = [];
  const fuel = {html:'',text:'', get innerHTML() { return this.html; }, set innerHTML(value) { this.html=value; this.text=''; },
    get textContent() { return this.text; }, set textContent(value) { this.text=value; this.html=''; }};
  const details = {open:false};
  const storage=new Map();
  const localStorage={getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)};
  const planInput={value:''},planFeedback={textContent:''};
  const planForm={addEventListener(name,listener){this[name]=listener;}};
  const planAuto={addEventListener(name,listener){this[name]=listener;}};
  const relativeDetails = {open:false}, helpDetails = {open:false};
  const controls={'#planned-stop':planInput,'#plan-feedback':planFeedback,'#plan-form':planForm,'#plan-auto':planAuto};
  const document = {activeElement:null,querySelector: name => name==='#root' ? root : name==='#focus' ? selector : name==='#fuel' ? fuel : name==='#fuel-diagnostics' ? details : name==='#relative-details' ? relativeDetails : name==='#full-help-details' ? helpDetails : controls[name]||scrolls[name]};
  let queued, finish, currentData=data;
  let done = new Promise(resolve => { finish=resolve; });
  const context = vm.createContext({URL,location,localStorage,
    history:{replaceState(state,unused,url) { replacements.push(url); location.href=new URL(url,location.href).href; }},
    document,
    fetch:async url => {
      if (!url.includes('/strategy')) return {ok:true,json:async () => currentData};
      fuelRequests.push(url);
      const id=url.split('/').at(-2);
      const response=fuelReply ? await fuelReply(id) : {ok:true,json:async () => fuelData(id)};
      return {...response,json:async()=>{
        const data=await response.json();
        return data.resources?data:{session_id:data.session_id,participant_id:data.participant_id,
          status:'collecting_or_stale',resources:[],diagnostics:{fuel:data}};
      }};
    },
    setTimeout:callback => { queued=callback; finish(); },
  });
  vm.runInContext(spectatorScript(), context);
  await done;
  return {root,selector,location,replacements,scrolls,fuel,fuelRequests,details,relativeDetails,helpDetails,document,
    planInput,planFeedback,planForm,planAuto,storage,
    change(id) { selector.value=id; selector.change(); },
    async poll(data) {
      currentData=data;
      done=new Promise(resolve => { finish=resolve; });
      await queued(); await done;
    },
  };
}

test('focus resolution uses UUID membership, never duplicate names or positions', () => {
  const h=helpers(), field=syntheticField(8);
  assert.equal(h.resolveFocus(field, field[4].id), field[4].id);
  assert.equal(h.resolveFocus(field, field[5].id), field[5].id);
  assert.equal(h.resolveFocus(field, 'Synthetic Driver'), null);
  assert.equal(h.resolveFocus(field, syntheticId(88)), null);
  for (const bad of ['', '<script>', '5', '%ZZ', null]) assert.equal(h.resolveFocus(field,bad),null);
  assert.equal(h.resolveFocus(field,null,true),null);
  field[1].driver_slug='synthetic-driver';
  assert.equal(h.resolveFocus(field,null,true),field[1].id);
  assert.equal(h.resolveFocus(field,'invalid',true),null);
  field[2].driver_slug='synthetic-driver-two';
  assert.equal(h.resolveFocus(field,null,true),null);
});

test('relative window preserves API order and ties at middle, boundaries and small fields', () => {
  const h=helpers(), field=syntheticField(10);
  field[3].position=field[4].position=5;
  for (const [index,start,end] of [[4,1,8],[0,0,4],[9,6,10]]) {
    assert.deepEqual(Array.from(h.relativeWindow(field,field[index].id),p=>p.id),field.slice(start,end).map(p=>p.id));
  }
  assert.deepEqual(Array.from(h.relativeWindow(field.slice(0,3),field[1].id),p=>p.id),field.slice(0,3).map(p=>p.id));
  assert.equal(h.relativeWindow(field,syntheticId(90)).length,0);
  assert.equal(field[3].position,5);
  assert.equal(field[4].position,5);
});

test('head-to-head requires unique exact adjacent valid provider positions', () => {
  const h=helpers(), field=syntheticField(7), focus=field[4];
  assert.equal(h.uniquePositionNeighbor(field,focus,-1),field[3]);
  assert.equal(h.uniquePositionNeighbor(field,focus,1),field[5]);
  assert.equal(h.uniquePositionNeighbor([...field].reverse(),focus,-1),field[3]);
  assert.equal(h.uniquePositionNeighbor([...field].reverse(),focus,1),field[5]);
  assert.equal(h.uniquePositionNeighbor(field,field[0],-1),null);
  assert.equal(h.uniquePositionNeighbor(field,field[6],1),null);
  for (const value of [null,undefined,0,-1,1.5,'5',NaN,Infinity,true]) {
    for (const offset of [-1,1]) assert.equal(h.uniquePositionNeighbor(field,{...focus,position:value},offset),null);
  }
  assert.equal(h.uniquePositionNeighbor([...field,{...field[3],id:syntheticId(30)}],focus,-1),null);
  assert.equal(h.uniquePositionNeighbor([...field,{...field[5],id:syntheticId(31)}],focus,1),null);
  assert.equal(h.uniquePositionNeighbor([...field,{...focus,id:syntheticId(32)}],focus,-1),field[3]);
  assert.equal(h.uniquePositionNeighbor([...field,{...focus,id:syntheticId(32)}],focus,1),field[5]);
  assert.equal(h.uniquePositionNeighbor(field.filter(p=>p.position!==4),focus,-1),null);
  assert.equal(h.uniquePositionNeighbor(field.filter(p=>p.position!==6),focus,1),null);
});

test('URL focus selects unresolved participant and survives position/order/name changes', async () => {
  const field=syntheticField(8), id=field[4].id;
  const page=await sessionHarness(sessionData(field),`?focus=${id}&view=timing#field`);
  assert.equal(page.selector.value,id);
  assert.match(page.root.innerHTML,/class="focus"/);
  assert.equal((page.root.innerHTML.match(/class="focus"/g)||[]).length,3);
  assert.doesNotMatch(page.root.innerHTML,/Driver live/);
  const changed=field.map(p=>({...p,position:9-p.position,display_name:'Driver Alpha'})).reverse();
  await page.poll(sessionData(changed));
  assert.equal(page.selector.value,id);
  assert.equal(new URL(page.location.href).searchParams.get('focus'),id);
  assert.equal(page.scrolls['#full-scroll'].scrollLeft,31);
  assert.equal(page.scrolls['#relative-scroll'].scrollLeft,17);
  await page.poll(sessionData(changed.filter(p=>p.id!==id)));
  assert.equal(page.selector.value,'');
  assert.equal(new URL(page.location.href).searchParams.has('focus'),false);
  assert.match(page.location.href,/view=timing#field$/);
  await page.poll(sessionData([{...field[0],driver_slug:'synthetic'}]));
  assert.equal(page.selector.value,'');
});

test('manual selection updates URL without reload, clearing never auto-selects on poll', async () => {
  const field=syntheticField(4);
  const page=await sessionHarness(sessionData(field));
  assert.equal(page.selector.value,'');
  page.change(field[1].id);
  assert.equal(new URL(page.location.href).searchParams.get('focus'),field[1].id);
  page.change(field[2].id);
  assert.equal(page.selector.value,field[2].id);
  assert.equal(new URL(page.location.href).searchParams.get('focus'),field[2].id);
  page.change('');
  assert.equal(new URL(page.location.href).searchParams.has('focus'),false);
  await page.poll(sessionData([{...field[0],driver_slug:'synthetic'}]));
  assert.equal(page.selector.value,'');
});

test('default is unique registered participant only; invalid URL suppresses default', async () => {
  const field=syntheticField(3); field[1].driver_slug='synthetic';
  assert.equal((await sessionHarness(sessionData(field))).selector.value,field[1].id);
  for (const query of ['?focus=', '?focus=%3Cscript%3E','?focus=%ZZ',`?focus=${syntheticId(88)}`]) {
    const page=await sessionHarness(sessionData(field),query);
    assert.equal(page.selector.value,'');
    assert.match(page.root.innerHTML,/Full field/);
  }
  field[2].driver_slug='synthetic-two';
  assert.equal((await sessionHarness(sessionData(field))).selector.value,'');
});

test('new widgets escape provider strings and always show unknown intervals', async () => {
  const field=syntheticField(3).map(p=>({...p,display_name:'<img onerror="x">',vehicle_class:'<svg>',
    entry_name:'<entry>',team_name:'<team>',interval:12345,gap_to_leader:-9876}));
  const page=await sessionHarness({...sessionData(field),session:{track_name:'<track>'}},`?focus=${field[1].id}`);
  assert.doesNotMatch(page.root.innerHTML,/<img|<svg|<entry|<team|<track|12345|-9876/);
  assert.doesNotMatch(page.selector.innerHTML,/<img/);
  for (const escaped of ['&lt;img','&lt;svg&gt;','&lt;entry&gt;','&lt;team&gt;','&lt;track&gt;']) assert.ok(page.root.innerHTML.includes(escaped));
  assert.equal((page.root.innerHTML.match(/Interval to focus<\/dt><dd>—/g)||[]).length,3);
  assert.match(page.root.innerHTML,/not physical order/);
});

test('driver spectator link uses only the unique own participant ID', async () => {
  const id=syntheticId(2), session={id:syntheticId(99)};
  const participants=[{participant_id:syntheticId(1),display_name:'Synthetic Driver'},
    {participant_id:id,is_stintara_driver:true,display_name:'Synthetic Driver'}];
  const data={live:true,driver:{display_name:'Synthetic Driver'},session,participants};
  assert.ok((await render('live.html',data)).innerHTML.includes(`/sessions/${session.id}/live?focus=${id}`));
  for (const candidates of [[],participants.map(p=>({...p,is_stintara_driver:true})),[{is_stintara_driver:true}]]) {
    assert.doesNotMatch((await render('live.html',{...data,participants:candidates})).innerHTML,/\?focus=/);
  }
});


const focusFixture = (focus, me={}) => ({live:true, driver:{display_name:'Synthetic Driver'},
  session:{id:syntheticId(99),track_name:'Synthetic Track',session_type:'Race'},
  participants:[{participant_id:syntheticId(1),display_name:'Rival',position:1,total_laps:5},
    {participant_id:syntheticId(2),is_stintara_driver:true,display_name:'Synthetic Driver',position:2,total_laps:5,
     last_lap_time:90.123,best_lap_time:89.5,in_pits:false,finish_status:0,...me}],
  focus});
const baseFocus = {participant_id:syntheticId(2),status:'TRACK',position:2,gap_to_leader:8.25,gap_laps:null,interval:8.25,
  completed_laps:5,current_lap:6,last_lap_number:5,last_lap_time:90.123,last_lap:{lap_number:5,lap_time:90.123,sector1:30.111,sector2:31.222,sector3:28.79},
  best_lap_time:89.5,pitstops:1,last_pit_lap:3,player_sector:2,live_age_s:0.3};

test('driver focus shows status, position, gaps, laps, last lap, sectors, best, stops and the current sector', async () => {
  const html = (await render('live.html', focusFixture(baseFocus))).innerHTML;
  for (const expected of ['badge track">TRACK', 'P2', '+8.250 s', 'to car ahead', '>6<', '5 completed',
    '1:30.123', '1:29.500', '30.111', '31.222', '28.790', 'Last timed lap sectors · lap 5', '1 stop · last stop L3',
    'class="sector now"><div class="label">S2 · now']) assert.ok(html.includes(expected), expected);
  assert.equal((html.match(/sector now/g) || []).length, 1);
  assert.doesNotMatch(html, /stale or unavailable|undefined|NaN|null/);
});

test('driver focus never invents values: unknowns stay a dash and no sector is highlighted', async () => {
  const unknown = {participant_id:syntheticId(2),status:null,position:null,gap_to_leader:null,gap_laps:null,interval:null,
    completed_laps:null,current_lap:null,last_lap_number:null,last_lap_time:null,last_lap:null,best_lap_time:null,pitstops:null,last_pit_lap:null,
    player_sector:null,live_age_s:0.2};
  const html = (await render('live.html', focusFixture(unknown, {last_lap_time:null,best_lap_time:null}))).innerHTML;
  assert.doesNotMatch(html, /sector now|badge|P\d|NaN|undefined|null|0:00/);
  assert.match(html, /Stops —/);
  assert.equal((html.match(/<div class="big">—<\/div>/g) || []).length >= 8, true);
  // Lapped: laps replace the time gap, and a stop count of zero reports no last stop.
  const lapped = (await render('live.html', focusFixture({...baseFocus,gap_laps:2,gap_to_leader:null,interval:null,interval_reason:'lapped',pitstops:0,last_pit_lap:3}))).innerHTML;
  assert.match(lapped, /Gap 2 L/);
  assert.match(lapped, /0 stops(?! ·)/);
  // #68: lapped interval stays a dash and says why; no other unknown reason changes the caption.
  assert.match(lapped, /lapped: not computable/);
  const other = (await render('live.html', focusFixture({...baseFocus,interval:null,interval_reason:'gap'}))).innerHTML;
  assert.doesNotMatch(other, /lapped: not computable/);
  assert.doesNotMatch(lapped, /NaN|undefined|null/);
});

test('lapped full-field interval is a dash with a visible reason and never a fabricated time', async () => {
  const field=syntheticField(3).map((p,i)=>({...p,position:i+1,total_laps:i?4:5,laps_behind_leader:i?1:0,
    gap_laps:i?1:null,gap_to_leader:i?null:0,interval:null,interval_preceding_id:null,
    interval_reason:['leader','lapped','<lapped>'][i]}));
  const page=await sessionHarness({...sessionData(field),session:{session_type:'Race',track_name:'Synthetic Circuit'}});
  const html=page.root.innerHTML, h=helpers();
  assert.match(html,/<td class="num" aria-describedby="interval-help">— <span class="why">lapped<\/span><\/td>/);
  assert.doesNotMatch(html,/title="[^"]*[Ll]apped|NaN|undefined|&lt;lapped/);
  assert.match(html,/id="interval-help"/); assert.match(html,/no reliable interval|cannot compute a reliable interval/);
  assert.doesNotMatch(html,/LMU (reports|gives) no time/);
  assert.equal(h.intervalText({gap_laps:1,gap_to_leader:null,interval:0,interval_reason:'lapped'},true),'—');
  const why=(r,race=true,extra={})=>h.intervalReason({interval:null,interval_reason:r,...extra},race);
  assert.deepEqual(['lapped','laps','gap','position'].map(r=>why(r)),['lapped','laps differ','no gap','no pos']);
  assert.equal(why('leader'),''); assert.equal(why('not_race'),''); assert.equal(why('unknown-code'),''); assert.equal(why(null),'');
  assert.equal(why('lapped',false),''); assert.equal(why('lapped',true,{interval:.5,gap_to_leader:3,gap_laps:null}),'');
  assert.equal(h.intervalCell({interval:null,interval_reason:'<x>'},true),'—');
});

test('#68 measured lapped interval (interval_source history) is shown; every other lapped case stays a dash', async () => {
  const h = helpers();
  const lapped = {gap_laps:2, gap_to_leader:null, interval_reason:null, interval_source:'history'};
  assert.equal(h.intervalText({...lapped, interval:4.25}, true), '4.3 s');
  assert.equal(h.intervalText({...lapped, interval:0}, true), '0.0 s');
  for (const bad of [null, undefined, -0.1, NaN, Infinity, '4.2', true]) assert.equal(h.intervalText({...lapped, interval:bad}, true), '—');
  // only the exact source value unlocks a lapped interval
  for (const src of [null, undefined, 'leader_gap', 'History', 'gap_ahead', '']) assert.equal(h.intervalText({...lapped, interval_source:src, interval:4.25}, true), '—');
  assert.equal(h.intervalText({...lapped, interval:4.25}, false), '—');                       // never outside a race
  // lead-lap behaviour is unchanged
  assert.equal(h.intervalText({gap_laps:null, gap_to_leader:3, interval:.5, interval_source:'leader_gap'}, true), '0.5 s');
  assert.equal(h.intervalReason({...lapped, interval:4.25, interval_reason:'lapped'}, true), '');
  // Head-to-Head sign logic keeps working for a measured lapped pair
  const a = {id:'a', interval:null, interval_preceding_id:null}, b = {id:'b', ...lapped, interval:4.25, interval_preceding_id:'a'};
  assert.equal(h.intervalToFocus(b, a, true), 4.25); assert.equal(h.intervalToFocus(a, b, true), -4.25);
  // Driver Live card
  const html = (await render('live.html', focusFixture({...baseFocus, ...lapped, interval:4.25}))).innerHTML;
  assert.match(html, /Gap 2 L/); assert.match(html, /\+4\.250 s/); assert.doesNotMatch(html, /lapped: not computable|NaN|undefined/);
  const none = (await render('live.html', focusFixture({...baseFocus, gap_laps:2, gap_to_leader:null, interval:null, interval_reason:'lapped', interval_source:null}))).innerHTML;
  assert.match(none, /lapped: not computable/);
  // Full-field row
  const base = syntheticField(3);
  const field = base.map((p,i)=>({...p, position:i+1, total_laps:i?4:5, laps_behind_leader:i?1:0, gap_laps:i?1:null,
    gap_to_leader:i?null:0, interval:i===2?7.5:null, interval_preceding_id:i===2?base[1].id:null,
    interval_source:i===2?'history':null, interval_reason:['leader','lapped',null][i]}));
  const page = await sessionHarness({...sessionData(field), session:{session_type:'Race', track_name:'Synthetic Circuit'}});
  assert.match(page.root.innerHTML, /<td class="num" aria-describedby="interval-help">7\.5 s<\/td>/);
  assert.match(page.root.innerHTML, /<td class="num" aria-describedby="interval-help">— <span class="why">lapped<\/span><\/td>/);
});

// --- Head-to-Head UX sprint: interval reasons and Last-lap delta (synthetic data only) ---
const car = (extra = {}) => ({id: 'x', last_lap_time: 90, total_laps: 20, pitstops: 0, last_pit_lap: null, in_pits: false,
  vehicle_class: 'GT3', ...extra});

test('Last-lap delta is other minus focus, rounded to milliseconds, and never a gap change', () => {
  const h = helpers(), focus = car({id: 'f', last_lap_time: 90.1}), rival = car({id: 'r', last_lap_time: 90.4});
  assert.deepEqual({...h.lapTimeDelta(rival, focus)}, {value: 0.3, otherClass: false, sameLap: true});   // not 0.30000000000000004
  assert.equal(h.lapTimeDelta(car({id: 'r', last_lap_time: 89.9}), focus).value, -0.2);
  assert.equal(h.lapTimeDelta(car({id: 'r', last_lap_time: 90.1}), focus).value, 0);
  assert.equal(h.lapTimeDelta(focus, focus), null);
  assert.equal(h.lapTimeDelta(null, focus), null);
  assert.match(h.lapDeltaCell(rival, focus), /^\+0\.300 s <span class="why">slower<\/span>$/);
  assert.match(h.lapDeltaCell(car({id: 'r', last_lap_time: 89.9}), focus), /^-0\.200 s <span class="why">faster<\/span>$/);
  assert.match(h.lapDeltaCell(car({id: 'r', last_lap_time: 90.1}), focus), /^±0\.000 s <span class="why">equal<\/span>$/);
  assert.equal(h.lapDeltaCell(focus, focus), '—');
});

test('Last-lap delta is withheld for unknown times, pit activity and an unknown stop lap', () => {
  const h = helpers(), focus = car({id: 'f'}), reason = (rival, f = focus) => h.lapTimeDelta(rival, f).reason;
  for (const bad of [null, undefined, 0, -1, NaN, Infinity, '90']) {
    assert.equal(reason(car({id: 'r', last_lap_time: bad})), 'time');
    assert.equal(reason(focus, car({id: 'f2', last_lap_time: bad})), 'time');
  }
  assert.equal(reason(car({id: 'r', in_pits: true})), 'pit');
  assert.equal(reason(car({id: 'r'}), car({id: 'f', in_pits: true})), 'pit');
  // The stop counter is a persisted checkpoint: a stop up to two laps before the last completed lap may belong to it.
  for (const total of [10, 11, 12]) assert.equal(reason(car({id: 'r', pitstops: 1, last_pit_lap: 10, total_laps: total})), 'stop', `total ${total}`);
  assert.equal(reason(car({id: 'r'}), car({id: 'f', pitstops: 2, last_pit_lap: 19, total_laps: 20})), 'stop');
  assert.equal(h.lapTimeDelta(car({id: 'r', pitstops: 1, last_pit_lap: 10, total_laps: 13}), focus).value, 0);
  // A stop count without a known stop lap cannot be excluded safely; an unknown or zero count excludes nothing.
  assert.equal(reason(car({id: 'r', pitstops: 1, last_pit_lap: null})), 'stoplap');
  for (const stops of [0, null, undefined, -1, '1']) assert.equal(h.lapTimeDelta(car({id: 'r', pitstops: stops}), focus).reason, undefined);
  // Lap-time precedence: a missing time is reported before pit state.
  assert.equal(reason(car({id: 'r', last_lap_time: null, in_pits: true})), 'time');
});

test('Last-lap delta of lapped and other-class cars stays a value with a visible caveat, never a gap', () => {
  const h = helpers(), focus = car({id: 'f', total_laps: 21});
  const lappedCar = car({id: 'r', total_laps: 20, last_lap_time: 91});
  assert.match(h.lapDeltaCell(lappedCar, focus), /^\+1\.000 s <span class="why">slower<\/span>$/);
  assert.equal(h.lapDeltaNote(lappedCar, focus), 'different lap counts');
  const otherCar = car({id: 'r', total_laps: 21, vehicle_class: 'LMP2<x>'});
  assert.match(h.lapDeltaCell(otherCar, focus), /equal/); assert.equal(h.lapDeltaNote(otherCar, focus), 'other class');
  assert.equal(h.lapDeltaNote(car({id: 'r', total_laps: 20, vehicle_class: 'LMP2'}), focus), 'different lap counts, other class');
  for (const missing of [undefined, null, '', '  ']) {
    assert.equal(h.lapDeltaNote(car({id: 'r', total_laps: 21, vehicle_class: missing}), focus), '');
  }
  assert.equal(h.lapDeltaNote(car({id: 'r', total_laps: 21}), focus), '');
  assert.equal(h.lapDeltaNote(car({id: 'r', in_pits: true}), focus), 'car in pits');
  assert.equal(h.lapDeltaNote(focus, focus), '');
  assert.doesNotMatch(h.lapDeltaCell(lappedCar, focus) + h.lapDeltaNote(lappedCar, focus), /gap|interval/i);
});

test('Last-lap delta also excludes a stop the persisted checkpoint has not caught up with (review of #96)', () => {
  const h = helpers(), focus = car({id: 'f'});
  // Second stop in progress: the checkpoint still says lap 11 while the car sat in the pits at completed lap 29.
  const rival = laps => car({id: 'r', pitstops: 2, last_pit_lap: 11, total_laps: laps});
  assert.equal(h.lapTimeDelta(rival(30), focus).value, 0, 'before any observation only the checkpoint is known');
  h.observePits([rival(29), {...focus}]);
  h.observePits([{...rival(29), in_pits: true}]);
  for (const laps of [29, 30, 31]) assert.equal(h.lapTimeDelta(rival(laps), focus).reason, 'stop', `laps ${laps}`);
  assert.equal(h.lapTimeDelta(rival(32), focus).value, 0);
  // A rising stop counter without ever seeing the pits is also an observation.
  const h2 = helpers(), c = laps => car({id: 'c', pitstops: 3, last_pit_lap: 11, total_laps: laps});
  h2.observePits([{...c(40), pitstops: 2}]); h2.observePits([c(40)]);
  assert.equal(h2.lapTimeDelta(c(41), focus).reason, 'stop'); assert.equal(h2.lapTimeDelta(c(43), focus).value, 0);
  // Stale observation from a larger lap count (new session in the same page) never withholds.
  const h3 = helpers(), old = laps => car({id: 'c', pitstops: 0, total_laps: laps}); h3.observePits([{...old(90), in_pits: true}]);
  assert.equal(h3.lapTimeDelta(old(5), focus).value, 0);
  // Malformed participants are ignored.
  h3.observePits([null, {}, {id: 'x'}, {id: 5, total_laps: 3}, {id: 'y', total_laps: '3', in_pits: true}]);
});

test('an unknown focus class is not reported as a different class (review of #96)', () => {
  const h = helpers();
  for (const blank of ['', '  ', null, undefined]) {
    assert.equal(h.lapDeltaNote(car({id: 'r', vehicle_class: 'GT3'}), car({id: 'f', vehicle_class: blank})), '');
    assert.equal(h.lapDeltaNote(car({id: 'r', vehicle_class: blank}), car({id: 'f', vehicle_class: 'GT3'})), '');
  }
  assert.equal(h.lapDeltaNote(car({id: 'r', vehicle_class: 'LMP2'}), car({id: 'f', vehicle_class: ' GT3 '})), 'other class');
});

test('Head-to-Head interval reasons name the pair follower and the pit state, never a guessed cause', () => {
  const h = helpers(), focus = {id: 'f', interval_reason: 'lapped', in_pits: false}, other = {id: 'o', interval_reason: 'laps', in_pits: false};
  // Ahead card: the focus follows, so its reason applies. Behind card: the other car follows.
  assert.equal(h.intervalUnknownWhy(other, focus, true, -1), 'lapped: no reliable time');
  assert.equal(h.intervalUnknownWhy(other, focus, true, 1), 'different lap counts');
  assert.equal(h.intervalUnknownWhy(other, {...focus, in_pits: true}, true, -1), 'focus in pits · lapped: no reliable time');
  assert.equal(h.intervalUnknownWhy({...other, in_pits: true}, focus, true, 1), 'other car in pits · different lap counts');
  assert.equal(h.intervalUnknownWhy({...other, in_pits: true}, {...focus, in_pits: true}, true, 1), 'both cars in pits · different lap counts');
  assert.equal(h.intervalUnknownWhy({...other, interval_reason: 'gap'}, focus, true, 1), 'no valid gap');
  assert.equal(h.intervalUnknownWhy({...other, interval_reason: 'position'}, focus, true, 1), 'no unique adjacent position');
  for (const unknown of [null, undefined, 'leader', 'not_race', '<x>', 'toString']) {
    assert.equal(h.intervalUnknownWhy({...other, interval_reason: unknown}, focus, true, 1), 'not reported', String(unknown));
  }
  assert.equal(h.intervalUnknownWhy(other, focus, false, 1), 'race sessions only');
});

test('Head-to-Head cards show the reason for a missing interval and the Last-lap delta next to a measured one', async () => {
  const base = syntheticField(3).map((p, i) => ({...p, position: i + 1, total_laps: 20, vehicle_class: 'GT3', gap_laps: null,
    laps_behind_leader: 0, gap_to_leader: i * 2, interval: i ? 2 : null, interval_preceding_id: i ? syntheticId(i) : null,
    interval_source: 'leader_gap', interval_reason: i ? null : 'leader', last_lap_time: [90.2, 90.5, 91.0][i]}));
  const render2 = async (field, session = {session_type: 'Race', track_name: 'Synthetic Circuit'}) =>
    (await sessionHarness({...sessionData(field), session}, `?focus=${syntheticId(2)}`)).root.innerHTML;
  const panel = html => html.slice(html.indexOf('Head-to-Head'), html.indexOf('Relative standings'));
  const ok = panel(await render2(base));
  assert.match(ok, /Interval to focus<\/dt><dd>-2\.0 s<\/dd>/); assert.match(ok, /Interval to focus<\/dt><dd>\+2\.0 s<\/dd>/);
  assert.match(ok, /Last-lap Δ<\/dt><dd>-0\.300 s <span class="why">faster<\/span>/);     // ahead is 90.2 vs focus 90.5
  assert.match(ok, /Last-lap Δ<\/dt><dd>\+0\.500 s <span class="why">slower<\/span>/);    // behind 91.0
  assert.doesNotMatch(ok, /NaN|undefined|null/);
  // The delta is never presented as an interval or gap, and a missing interval does not inherit it.
  assert.doesNotMatch(ok, /Interval to focus<\/dt><dd>[+-]0\.[35]00/);

  // Focus is lapped on the car behind: interval unknown with the server's reason, delta still measured but flagged.
  const lapped = base.map((p, i) => i === 2 ? {...p, total_laps: 19, laps_behind_leader: 1, gap_laps: 1, gap_to_leader: null,
    interval: null, interval_preceding_id: null, interval_source: null, interval_reason: 'lapped'} : p);
  const html = panel(await render2(lapped));
  assert.match(html, /Interval to focus<\/dt><dd>—<\/dd>/);
  assert.match(html, /<p class="why-line">Interval: lapped: no reliable time · Δ: different lap counts<\/p>/);
  assert.match(html, /\+0\.500 s <span class="why">slower<\/span>/);

  // Behind car in the pits: delta withheld with a visible reason, interval reason carries the pit state.
  const pits = lapped.map((p, i) => i === 2 ? {...p, in_pits: true} : p);
  const pitHtml = panel(await render2(pits));
  assert.match(pitHtml, /<p class="why-line">Interval: other car in pits · lapped: no reliable time · Δ: car in pits<\/p>/);
  assert.match(pitHtml, /Last-lap Δ<\/dt><dd>—<\/dd>/);
  assert.doesNotMatch(pitHtml, /\+0\.500 s/);

  // Outside a race there is no interval, but lap times can still be compared.
  const practice = panel(await render2(base, {session_type: 'Practice', track_name: 'Synthetic Circuit'}));
  assert.match(practice, /Interval: race sessions only/); assert.match(practice, /Last-lap Δ<\/dt><dd>\+0\.500 s/);

  // Without a unique neighbour the card says why instead of staying silent.
  const duplicate = base.map((p, i) => i === 0 ? {...p, position: 3} : p);
  assert.match(panel(await render2(duplicate)), /no unique car at this position/);
});

test('driver focus: FIN, DNF, DSQ and PIT badges, no current sector outside live scoring', async () => {
  for (const [status, cls] of [['FIN','finished'],['DNF','retired'],['DSQ','disqualified'],['PIT','pit']]) {
    const html = (await render('live.html', focusFixture({...baseFocus,status,current_lap:null,player_sector:null}))).innerHTML;
    assert.ok(html.includes(`badge ${cls}">${status}`), status);
  }
  // Stale or missing scoring age: banner, and a (server-supplied) sector is not shown as "now".
  for (const age of [null, 5.01, 60]) {
    const html = (await render('live.html', focusFixture({...baseFocus,live_age_s:age}))).innerHTML;
    assert.match(html, /stale or unavailable/);
    assert.doesNotMatch(html, /sector now/);
  }
  // A server without the focus block still renders the page from the plain participant fields.
  const legacy = (await render('live.html', focusFixture(undefined))).innerHTML;
  assert.match(legacy, /Driver focus/);
  assert.match(legacy, /badge track">TRACK/);
  assert.doesNotMatch(legacy, /sector now|stale or unavailable/);
});

test('last lap time never borrows sectors of another lap', async () => {
  // Server found no stored lap matching the scoring's last lap: time and number stay, sectors are unknown.
  const html = (await render('live.html', focusFixture({...baseFocus,last_lap:null,last_lap_number:6,last_lap_time:91.5},
    {last_lap_time:91.5}))).innerHTML;
  assert.match(html, /1:31\.500/);
  assert.match(html, />L6</);
  assert.doesNotMatch(html, /30\.111|31\.222|28\.790|Last timed lap sectors · lap/);
  assert.equal((html.match(/class="big">—<\/div><\/div>/g) || []).length, 3, 'three empty sectors');
});

test('driver focus escapes provider text', async () => {
  const html = (await render('live.html', focusFixture(baseFocus, {display_name:'<img src=x>',car_name:'<b>car</b>'}))).innerHTML;
  assert.doesNotMatch(html, /<img|<b>car/);
});

function fuelData(id, count=3) {
  return {session_id:syntheticId(99),participant_id:id,
    estimate:{status:count<3 ? 'collecting' : 'ready',sample_count:count<3 ? 0 : count,available_sample_count:count,minimum_samples:3,window_size:5,
      consumption_l_per_lap:count<3 ? null : 2.8,estimated_range_laps:count<3 ? null : 15},
    current:{fuel_l:42,capacity_l:100,recorded_at:'2026-01-01T00:00:00Z',fresh:true},
    provider:{avg_consumption_l_per_lap:99,laps_remaining:88,stint_number:2,stint_laps:6,stint_consumption_l:18},
    samples:[{from_lap:1,to_lap:2,consumption_l:2.8,included:true,used_for_estimate:count>=3,excluded_reason:null},
      {from_lap:2,to_lap:3,consumption_l:-20,included:false,used_for_estimate:false,excluded_reason:'pitstop_transition'}]};
}
const settleFuel = () => new Promise(resolve => setImmediate(resolve));

test('fuel follows UUID focus, clears on switch/disappearance and never loads without focus', async () => {
  const field=syntheticField(3), page=await sessionHarness(sessionData(field));
  assert.equal(page.fuelRequests.length,0);
  assert.match(page.fuel.textContent,/Choose a participant/);
  page.change(field[0].id); await settleFuel();
  assert.ok(page.fuelRequests.at(-1).endsWith(`/participants/${field[0].id}/strategy`));
  assert.match(page.fuel.innerHTML,/Stintara consumption: <strong>2.80 L\/lap/);
  page.change(field[1].id);
  assert.equal(page.fuel.innerHTML,'');
  assert.match(page.fuel.textContent,/Loading/);
  await settleFuel();
  assert.ok(page.fuelRequests.at(-1).endsWith(`/participants/${field[1].id}/strategy`));
  await page.poll(sessionData(field.filter(p=>p.id!==field[1].id)));
  assert.equal(page.fuel.innerHTML,'');
  assert.match(page.fuel.textContent,/Choose a participant/);
});

test('fuel collecting, ready, stale and provider comparison remain distinct', () => {
  const h=helpers();
  for (const count of [0,1,2]) {
    const html=h.fuelWidget(fuelData(syntheticId(1),count));
    assert.ok(html.includes(`Collecting fuel data · ${count} / 3 valid samples`));
    assert.match(html,/Stintara consumption: <strong>—/);
    assert.match(html,/Estimated range: <strong>—/);
    assert.match(html,/Provider consumption: 99.00 L\/lap/);
  }
  const data=fuelData(syntheticId(1)), html=h.fuelWidget(data);
  assert.match(html,/Current fuel: <strong>42.00 L/);
  assert.match(html,/Stintara consumption: <strong>2.80 L\/lap/);
  assert.match(html,/Estimated range: <strong>15.0 laps/);
  assert.match(html,/Valid samples used: 3/);
  assert.match(html,/Provider comparison/);
  assert.match(html,/not part of the Stintara calculation/);
  assert.match(html,/Fuel sample diagnostics/);
  assert.match(html,/pitstop_transition/);
  assert.doesNotMatch(html,/Fuel to finish|Refuel recommendation|Finish margin/i);
  data.current.fresh=false;
  const stale=h.fuelWidget(data);
  assert.match(stale,/Estimated range: <strong>—/);
  assert.match(stale,/Stintara consumption: <strong>2.80 L\/lap/);
  assert.match(stale,/unavailable or stale/);
  data.current.fuel_l=null; data.provider={};
  assert.doesNotMatch(h.fuelWidget(data),/Provider comparison/);
});

test('fuel rejects late responses across A-B-A focus switches and clears errors', async () => {
  const field=syntheticField(2), pending=[];
  const page=await sessionHarness(sessionData(field),'',id=>new Promise(resolve=>pending.push({id,resolve})));
  page.change(field[0].id);
  page.change(field[1].id);
  page.change(field[0].id);
  const answer=(index,fuel)=>pending[index].resolve({ok:true,json:async()=>{
    const data=fuelData(pending[index].id); data.current.fuel_l=fuel; return data;
  }});
  answer(2,30); await settleFuel();
  answer(0,10); answer(1,20); await settleFuel();
  assert.match(page.fuel.innerHTML,/Current fuel: <strong>30.00 L/);
  assert.doesNotMatch(page.fuel.innerHTML,/Current fuel: <strong>(10|20).00 L/);
  page.change(field[1].id); pending[3].resolve({ok:false}); await settleFuel();
  assert.equal(page.fuel.innerHTML,'');
  assert.match(page.fuel.textContent,/unavailable/);
  page.change(field[0].id); page.change(''); answer(4,50); await settleFuel();
  assert.match(page.fuel.textContent,/Choose a participant/);
  assert.equal(page.fuel.innerHTML,'');
});

test('fuel diagnostics escape data and details stay open through polling', async () => {
  const data=fuelData(syntheticId(1));
  data.samples[0].excluded_reason='<img onerror="x">';
  data.current.recorded_at='<script>';
  const html=helpers().fuelWidget(data);
  assert.doesNotMatch(html,/<img|<script>/);
  assert.match(html,/&lt;img/);
  const field=syntheticField(1), page=await sessionHarness(sessionData(field),`?focus=${field[0].id}`);
  page.details.open=true;
  await page.poll(sessionData(field));
  assert.equal(page.details.open,true);
});


test('race full-field gaps, lap deficits and signed H2H use validated adjacency', async () => {
  const field=syntheticField(3).map((p,i)=>({...p,position:11+i,gap_to_leader:[14.3,14.8,16.1][i],
    gap_laps:null,laps_behind_leader:0,interval:i ? [null,.5,1.3][i] : null,
    interval_preceding_id:i ? syntheticId(i) : null}));
  const data={...sessionData(field),session:{session_type:'Race',track_name:'Synthetic Circuit'},
    timing:{configured_laps:20,configured_duration_seconds:null,end_et_seconds:null,remaining_seconds:null,elapsed_seconds:3661.9}};
  const page=await sessionHarness(data,`?focus=${field[1].id}`);
  for (const value of ['14.8 s','0.5 s','Interval to focus</dt><dd>-0.5 s',
    'Interval to focus</dt><dd>+1.3 s','20 laps','1:01:01','Completed laps']) assert.ok(page.root.innerHTML.includes(value),value);
  const h=helpers();
  assert.equal(h.intervalToFocus(field[1],field[1],true),null);
  assert.equal(h.intervalToFocus(field[0],field[1],false),null);
  assert.equal(h.intervalToFocus({...field[2],interval_preceding_id:syntheticId(90)},field[1],true),null);
  assert.equal(h.gapText({gap_laps:2,gap_to_leader:-8},true),'2 L');
  for (const value of [-2,NaN,Infinity,null]) assert.equal(h.gapText({gap_to_leader:value},true),'—');
  assert.equal(h.gapText({gap_to_leader:0},true),'0.0 s');
  assert.equal(h.gapText({gap_laps:1},false),'—');
  assert.equal(h.intervalText({gap_laps:1,gap_to_leader:4,interval:1},true),'—');
});

test('session clock and focused persisted sectors label completed laps without projections', async () => {
  const field=syntheticField(1);
  Object.assign(field[0],{total_laps:0,sector_lap_number:2,sector1:30.5,sector2:31.25,sector3:null});
  const data={...sessionData(field),session:{session_type:'Race'},
    timing:{configured_duration_seconds:1800,end_et_seconds:1934,remaining_seconds:1934,configured_laps:null,elapsed_seconds:0}};
  const page=await sessionHarness(data,`?focus=${field[0].id}`);
  for (const value of ['30:00','0:00:00','Time remaining: 0:32:14','0 completed laps','checkpoint lap 2','0:30.500','0:31.250'])
    assert.ok(page.root.innerHTML.includes(value),value);
  assert.match(page.root.innerHTML,/Last completed lap sectors · checkpoint lap 2<\/p>/);   // no status: no claim about validity
  assert.doesNotMatch(page.root.innerHTML,/remaining laps|Current lap|official remaining/i);
  await page.poll({...data,live:false,timing:{...data.timing,elapsed_seconds:123}});
  assert.match(page.root.innerHTML,/Elapsed session time: —/);
  const h=helpers();
  for (const value of [null,-1,Infinity]) assert.equal(h.clockText(value),'—');
  assert.match(h.focusTiming([{...field[0],sector1:-1,sector2:Infinity}],field[0].id),/S1<div class="value">—/);
});

test('single-class detection requires the entire nonempty field and preserves source strings', () => {
  const h=helpers();
  for (const classes of [[], ['GT3',null], ['GT3',undefined], ['GT3',''], ['GT3','  '], ['GT3','Hypercar'], ['GT3','gt3']]) {
    assert.equal(h.singleClass(classes.map(vehicle_class => ({vehicle_class}))),null);
  }
  const field=[{vehicle_class:' GT3 '},{vehicle_class:'GT3'}];
  assert.equal(h.singleClass(field),'GT3');
  assert.equal(field[0].vehicle_class,' GT3 ');
});

test('single class appears once; full field, relative and H2H keep class for mixed or unknown fields', async () => {
  const field=syntheticField(3).map(p => ({...p,vehicle_class:'GT3'}));
  const h=await sessionHarness(sessionData(field),`?focus=${field[1].id}`);
  assert.equal((h.root.innerHTML.match(/GT3/g)||[]).length,1);
  assert.doesNotMatch(h.root.innerHTML,/<th[^>]*>Class<\/th>|<dt>Class<\/dt>/);
  const full=h.root.innerHTML.split('<h2>Full field</h2>')[1];
  assert.equal((full.match(/<th scope=/g)||[]).length,14);
  for (const value of ['Hypercar', null, '', '  ']) {
    const mixed=field.map(p => ({...p})); mixed[2].vehicle_class=value;
    await h.poll(sessionData(mixed));
    assert.match(h.root.innerHTML,/<th scope="col">Class<\/th>/);
    assert.match(h.root.innerHTML,/<th>Class<\/th>/);
    assert.match(h.root.innerHTML,/<dt>Class<\/dt>/);
    assert.equal((h.root.innerHTML.split('<h2>Full field</h2>')[1].match(/<th scope=/g)||[]).length,15);
  }
  await h.poll(sessionData([]));
  assert.match(h.root.innerHTML,/colspan="15"/);
  const escaped=await render('session.html',sessionData([{vehicle_class:'<GT3>',display_name:'<Driver>'}]));
  assert.match(escaped.innerHTML,/&lt;GT3&gt;/);
  assert.doesNotMatch(escaped.innerHTML,/<GT3>|<Driver>/);
});

function syntheticWeather() {
  return {current:{air_temp_c:24,track_temp_c:41,rain_intensity:0,wetness_avg:.1,
    wetness_min:0,wetness_max:.2,cloudiness:.25,wind_speed_mps:3},
    forecast:{timeline_complete:true,nodes:Array.from({length:5},(_,i) => ({position_percent:i*25,
      temperature_c:24+i,rain_chance:0,humidity_percent:50,wind_direction:'NE',wind_speed_mps:2}))}};
}

test('surface moisture thresholds are generic, finite fractions only', () => {
  const h=helpers();
  for (const [value,state] of [[0,'DRY'],[.01999,'DRY'],[.02,'DAMP'],[.18,'DAMP'],[.3999,'DAMP'],[.4,'WET'],[1,'WET']]) {
    assert.equal(h.surfaceMoisture(value),state);
  }
  for (const value of [undefined,null,true,false,'0.1','<img>',NaN,Infinity,-Infinity,-.01,1.01,{}]) {
    assert.equal(h.surfaceMoisture(value),'—');
  }
});

test('engineer weather keeps current intensity separate from compact forecast probability and details', () => {
  const weather=syntheticWeather(), h=helpers();
  weather.current.rain_intensity=.08;
  weather.forecast.nodes[4].rain_chance=.6;
  const html=h.engineerWeather(weather,true);
  assert.match(html,/Surface<\/span><strong>DAMP/);
  assert.match(html,/Rain: <\/span><strong>8 %/);
  assert.match(html,/Forecast · temperature \/ rain chance/);
  assert.match(html,/rain-chance">60 %/);
  assert.equal((html.match(/<li>/g)||[]).length,5);
  for (const label of ['Start','25 %','50 %','75 %','Finish']) assert.ok(html.includes(`<strong>${label}</strong>`));
  const details=html.split('<details id="weather-details">')[1];
  for (const text of ['Weather details','Cloudiness: 25 %','Wind: 3.0 m/s','Humidity: 50.0 %','NE 2.0 m/s','Track wetness min / max: 0 % / 20 %']) assert.ok(details.includes(text),text);
  assert.doesNotMatch(html,/SLIPPERY|RealRoad|grip|WETTING|DRYING|<details[^>]* open/i);
  assert.match(html,/Current conditions/);
  assert.match(h.engineerWeather(weather,false),/Last stored conditions/);
});

test('engineer weather preserves incomplete source order and rejects malformed presentation values', () => {
  const h=helpers();
  for (const complete of [false,true]) {
    const html=h.engineerWeather({current:{wetness_avg:'<img>',air_temp_c:Infinity,rain_intensity:true},
      forecast:{timeline_complete:complete,nodes:[{temperature_c:19,position_percent:0},{temperature_c:27,position_percent:100},null,'<script>']}},false);
    assert.match(html,/Forecast 1[\s\S]*19.0 °C[\s\S]*Forecast 2[\s\S]*27.0 °C/);
    assert.match(html,/timeline positions unavailable/);
    assert.doesNotMatch(html,/<strong>(Start|25 %|50 %|75 %|Finish)<\/strong>|NaN|Infinity|undefined|<img|<script/);
    assert.match(html,/Surface<\/span><strong>—/);
  }
  for (const weather of [null,{}, {forecast:{nodes:'<img>'}}]) {
    assert.match(h.engineerWeather(weather,false),/Forecast unavailable/);
  }
});

test('both weather views format current and forecast units; stale session labels last stored', async () => {
  const weather=syntheticWeather();
  for (const file of ['session.html','live.html']) {
    const data={...sessionData([]),driver:{display_name:'Synthetic Driver'}}; data.session.weather=weather;
    const html=(await render(file,data)).innerHTML.replace(/<[^>]*>/g,'');
    for (const text of ['Current conditions','Air: 24.0 °C','Track: 41.0 °C','Rain: 0 %',
      'Track wetness: 10 %','Cloudiness: 25 %','Wind: 3.0 m/s','Start','25 %','50 %','75 %','Finish','Humidity: 50.0 %','NE 2.0 m/s']) assert.ok(html.includes(text),text);
    assert.equal(((await render(file,data)).innerHTML.match(/<li>/g)||[]).length,5);
  }
  const data=sessionData([]); data.live=false; data.session.weather=weather;
  const html=(await render('session.html',data)).innerHTML;
  assert.match(html,/Last stored conditions/); assert.doesNotMatch(html,/Current conditions/);
});

test('partial weather has no invented timeline; missing and hostile fields render safely', () => {
  const h=helpers(), weather=syntheticWeather();
  weather.forecast={timeline_complete:false,nodes:[{temperature_c:24},{rain_chance:.2,wind_direction:'<img onerror=alert(1)>'}]};
  let html=h.weatherWidget(weather,true);
  assert.match(html,/<strong>Forecast 1<\/strong>/); assert.match(html,/<strong>Forecast 2<\/strong>/);
  assert.doesNotMatch(html,/<strong>(Start|Finish|25 %|50 %|75 %)<\/strong>|<img/);
  assert.equal((html.match(/<li>/g)||[]).length,2);
  for (const value of [undefined,null,{}, {current:{air_temp_c:NaN,track_temp_c:Infinity,rain_intensity:true,cloudiness:'<script>'}}]) {
    html=h.weatherWidget(value,false);
    assert.match(html,/Forecast unavailable/); assert.match(html,/Air: —/);
    assert.doesNotMatch(html,/NaN|Infinity|undefined|<script>|\[object Object\]/);
  }
});

test('driver forecast expansion survives the existing refresh loop', async () => {
  const root={innerHTML:'',textContent:''}, details={open:true};
  let next, done;
  const data={live:true,driver:{display_name:'Synthetic'},session:{weather:syntheticWeather()},participants:[]};
  const script=readFileSync(path.join(__dirname,'../server/static/live.html'),'utf8')
    .match(/<script>([\s\S]*?)<\/script>/)[1].replace('__WEATHER_UI__',weatherScript()).replace('__DRIVER_SLUG__','"synthetic"');
  const wait=new Promise(resolve => { done=resolve; });
  vm.runInNewContext(script,{document:{querySelector: id => id==='#root' ? root : details},
    fetch:async () => ({ok:true,json:async () => data}),setTimeout:fn => {next=fn;done();}});
  await wait;
  assert.equal(details.open,true);
  assert.match(root.innerHTML,/<details id="weather-forecast">/);
  details.open=false;
  await next();
  assert.equal(details.open,false);
});

test('compact focus status reuses timing rules, escapes names and distinguishes pit state', () => {
  const h=helpers(), p={...syntheticField(1)[0],display_name:'<img onerror="x">',position:8,
    gap_to_leader:14.8,interval:.5,total_laps:23,last_lap_time:102.381,best_lap_time:101.904,in_pits:false};
  let html=h.focusStatus([p],p.id,true);
  for (const value of ['Focus: &lt;img onerror=&quot;x&quot;&gt;','P8','Gap 14.8 s','Interval 0.5 s',
    '23 completed laps','Last 1:42.381','Best 1:41.904','TRACK']) assert.ok(html.includes(value),value);
  assert.doesNotMatch(html,/<img|<script>/);
  assert.match(h.focusStatus([{...p,in_pits:true}],p.id,true),/<span class="badge pit">PIT<\/span>/);
  assert.doesNotMatch(h.focusStatus([{...p,in_pits:null}],p.id,true),/TRACK|PIT/);
  for (const id of [null,'',syntheticId(90),'not-a-uuid']) assert.equal(h.focusStatus([p],id,true),'');
  assert.equal(h.focusStatus([],p.id,true),'');
  for (const race of [true,false]) {
    html=h.focusStatus([{...p,gap_to_leader:-1,interval:null}],p.id,race);
    assert.match(html,/Gap —/); assert.match(html,/Interval —/);
  }
  html=h.focusStatus([p],p.id,false);
  assert.match(html,/Gap —/); assert.match(html,/Interval —/);
  html=h.focusStatus([{...p,gap_laps:1}],p.id,true);
  assert.match(html,/Gap 1 L/); assert.match(html,/Interval —/);
});

test('focus summary follows UUID selection and precedes larger sections without removing context', async () => {
  const field=syntheticField(2), data={...sessionData(field),timing:{configured_duration_seconds:4800,end_et_seconds:4956,remaining_seconds:4836,elapsed_seconds:120}};
  data.session.session_type='Race';
  const page=await sessionHarness(data);
  assert.doesNotMatch(page.root.innerHTML,/aria-label="Focus status"/);
  page.change(field[0].id);
  let html=page.root.innerHTML;
  assert.ok(html.indexOf('class="status"') < html.indexOf('aria-label="Focus status"'));
  assert.ok(html.indexOf('aria-label="Focus status"') < html.indexOf('aria-label="Weather"'));
  for (const value of ['80:00','0:02:00','Focused timing','Relative','Head-to-Head','Full field']) assert.ok(html.includes(value),value);
  await page.poll({...data,participants:[field[1]]});
  assert.doesNotMatch(page.root.innerHTML,/aria-label="Focus status"/);
});

test('checkpoint age accepts absolute timestamps only and bounds clock noise and old ages', () => {
  const h=helpers(), now=Date.parse('2026-10-25T12:00:00Z');
  for (const [timestamp,expected] of [
    ['2026-10-25T11:59:59.500000Z','<1 s ago'],['2026-10-25T11:59:56Z','4 s ago'],
    ['2026-10-25T11:58:00Z','2 min ago'],['2026-10-25T11:00:00Z','1 h ago'],
    ['2026-10-25T13:59:56+02:00','4 s ago'],['2026-10-25T12:00:00.500Z','<1 s ago'],
    ['2026-10-24T12:00:00Z','24+ h ago'],['2026-10-25T12:00:02Z','unknown'],
    [null,'unknown'],[undefined,'unknown'],['invalid','unknown'],[0,'unknown'],
    ['2026-10-25T11:59:56','unknown'],['2026-10-25','unknown'],
    ['2026-02-30T00:00:00Z','unknown'],['2026-10-25T24:00:00Z','unknown'],
    ['2026-10-25T12:00:00+99:00','unknown'],['2026-10-25T12:00:00-00:00','unknown'],
  ]) assert.equal(h.checkpointAge(timestamp,now),expected,String(timestamp));
  for (const value of [NaN,Infinity,null]) assert.equal(h.checkpointAge('2026-10-25T12:00:00Z',value),'unknown');
});

test('checkpoint age never determines live or finished state', () => {
  const h=helpers(), now=Date.parse('2026-10-25T12:00:00Z');
  assert.equal(h.feedStatus({live:true,session:{last_seen_at:'2026-10-25T11:58:00Z'}},now),
    'Receiving scoring · last checkpoint 2 min ago');
  assert.equal(h.feedStatus({live:false,session:{last_seen_at:'2026-10-25T11:59:59.5Z'}},now),
    'No live scoring — showing last stored standings · last checkpoint <1 s ago');
  assert.match(h.feedStatus({live:false,session:{}},now),/last checkpoint unknown/);
});

test('engineer dashboard keeps live and stored cues explicit alongside existing widgets', async () => {
  const field=syntheticField(50), data=sessionData(field);
  data.session.weather=syntheticWeather();
  const page=await sessionHarness(data,`?focus=${field[7].id}`);
  const html=page.root.innerHTML;
  assert.match(html,/class="feed feed-live"/);
  assert.match(html,/class="live-dot" aria-hidden="true"/);
  assert.match(html,/>LIVE<\/span>/);
  for(const text of ['50 participants','Full field','Focus status','Head-to-Head','Relative standings',
    'Current conditions','Track Map','TRACK UNKNOWN','RACE CONTROL · NO DATA','Waiting for position data']) assert.ok(html.includes(text),text);
  assert.match(page.fuel.innerHTML,/Current fuel: <strong>42.00 L/);
  await page.poll({...data,live:false});
  assert.match(page.root.innerHTML,/class="feed feed-stale"/);
  assert.match(page.root.innerHTML,/>STORED<\/span>/);
  assert.match(page.root.innerHTML,/No live scoring — showing last stored standings/);
  assert.match(page.root.innerHTML,/Last stored conditions/);
  assert.doesNotMatch(page.root.innerHTML,/feed-live|>LIVE<\/span>/);
  assert.match(page.root.innerHTML,/50 entries/);
});

test('Full Field highlights only PIT while focused driver retains explicit TRACK state', async () => {
  const field=syntheticField(3);
  field[0].in_pits=false;
  field[1].in_pits=true;
  field[2].in_pits=null;
  const page=await sessionHarness(sessionData(field),`?focus=${field[0].id}`);
  const full=page.root.innerHTML.split('<h2>Full field</h2>')[1];
  assert.match(full,/<span class="badge pit">PIT<\/span>/);
  assert.doesNotMatch(full,/TRACK|badge track/);
  assert.match(full,/<td>—<\/td><\/tr>/);
  assert.match(page.root.innerHTML,/<span class="badge track">TRACK<\/span>/);
  const source=readFileSync(path.join(__dirname,'../server/static/session.html'),'utf8');
  assert.match(source,/<h2>Strategy <small class="muted">· Experimental<\/small><\/h2>/);
  assert.doesNotMatch(source,/Fuel \/ Strategy/);
});

test('dashboard disclosures, keyboard scroll focus and both scroll axes survive polling', async () => {
  const data=sessionData(syntheticField(50)), page=await sessionHarness(data);
  page.relativeDetails.open=true;
  page.document.activeElement={id:'full-scroll'};
  await page.poll(data);
  assert.equal(page.relativeDetails.open,true);
  assert.equal(page.scrolls['#full-scroll'].scrollTop,400);
  assert.equal(page.scrolls['#full-scroll'].scrollLeft,31);
  assert.equal(page.scrolls['#full-scroll'].focused,true);
  assert.equal(page.scrolls['#relative-scroll'].scrollTop,20);
  assert.equal(page.scrolls['#weather-panel'].scrollTop,5);
  page.change(data.participants[0].id);
  await settleFuel();
  page.document.activeElement={id:'fuel-toggle'};
  await page.poll(data);
  assert.equal(page.scrolls['#fuel-toggle'].focused,true);
});

test('fuel headline values remain separate from collapsed provider diagnostics', () => {
  const html=helpers().fuelWidget(fuelData(syntheticId(1)));
  const [primary,diagnostics]=html.split('<details id="fuel-diagnostics">');
  for(const value of ['Current fuel:','Stintara consumption:','Estimated range:','Valid samples used:']) assert.ok(primary.includes(value));
  assert.doesNotMatch(primary,/Provider consumption|Strategy checkpoint/);
  assert.match(diagnostics,/Provider comparison/);
  assert.match(diagnostics,/Fuel sample diagnostics/);
});

test('dashboard source bounds desktop panels, keeps build identity and supports reduced motion', () => {
  const html=readFileSync(path.join(__dirname,'../server/static/session.html'),'utf8');
  const css=html.match(/<style>([\s\S]*?)<\/style>/)[1];
  assert.match(css,/height:100dvh/);
  assert.match(css,/grid-template-rows:auto minmax\(0,1fr\) auto/);
  assert.match(css,/\.table-scroll\{[^}]*overflow:auto/);
  assert.match(css,/position:sticky;top:0/);
  assert.match(css,/@media\(prefers-reduced-motion:reduce\)/);
  assert.match(css,/animation:none!important;transition:none!important/);
  assert.match(css,/\.feed-live \.live-dot\{animation:live-pulse/);
  assert.doesNotMatch(css,/\.feed-stale[^}]*animation:live-pulse/);
  assert.match(html,/<footer>__BUILD_LABEL__<\/footer>/);
  assert.match(html,/tabindex="0" role="region" aria-label="Full field standings"/);
  assert.match(html,/<label for="focus">Focus participant<\/label>/);
});

test('desktop height modes use CSS viewport bounds without shrinking primary text', () => {
  const html=readFileSync(path.join(__dirname,'../server/static/session.html'),'utf8');
  const css=html.match(/<style>([\s\S]*?)<\/style>/)[1];
  assert.ok(css.includes('@media(min-width:1200px) and (min-height:951px),(min-width:1800px) and (min-height:800px)'));
  const compact=css.split('/* Compact desktop')[1].split('@media(max-width:1199px)')[0];
  assert.match(compact,/max-height:950px/);
  assert.match(compact,/max-height:clamp\(180px,calc\(100dvh - 540px\),400px\)/);
  assert.doesNotMatch(compact,/font-size|display:none/);
  assert.ok(css.includes('@media(max-width:1199px),(max-height:799px),(max-width:1799px) and (max-height:950px)'));
});

test('pit and finish states take precedence without contaminating timing columns', async () => {
  const {engineerDemo}=require('../tools/engineer_demo.cjs');
  const demo=engineerDemo();
  assert.deepEqual(demo,engineerDemo());
  const page=await sessionHarness(demo.data,`?focus=${demo.focus}`);
  const full=page.root.innerHTML.split('<h2>Full field</h2>')[1];
  assert.equal((full.match(/<tr class=/g)||[]).length,40);
  for(const text of ['>Stops</th>','>Status</th>','1 · L12','2 · L27','>PIT</span>','>FIN</span>','>DNF</span>','>DSQ</span>']) assert.ok(full.includes(text),text);
  assert.equal((full.match(/>PIT<\/span>/g)||[]).length,1); // Finish overrides contradictory pit occupancy.
  assert.doesNotMatch(full,/TRACK/);
  assert.match(page.root.innerHTML,/1 stop · Last stop L12/);
  const rows=full.match(/<tr class=[\s\S]*?<\/tr>/g);
  for(const row of rows) {
    const cells=Array.from(row.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g),m=>m[1]);
    assert.doesNotMatch(cells[5]+cells[6],/FIN|DNF|DSQ|PIT/); // Single-class Gap / Interval.
  }
  page.change(demo.data.participants[5].id);
  assert.match(page.root.innerHTML.split('aria-label="Focus status"')[1].split('</p>')[0],/>DNF<\/span>/);
});

test('unknown stop counts and unsupported finish codes do not acquire guessed meanings', () => {
  const h=helpers();
  for(const value of [null,undefined,-1,1.5,'2',true,NaN,Infinity]) assert.equal(h.stopsText({pitstops:value}),'—');
  assert.equal(h.stopsText({pitstops:1,last_pit_lap:null}),'1');
  assert.equal(h.stopsText({pitstops:0,last_pit_lap:12}),'0');
  assert.equal(h.stopsText({pitstops:2,last_pit_lap:27},true),'2 stops · Last stop L27');
  for(const value of [null,undefined,-1,99,'1',true]) {
    assert.equal(h.participantStatus({finish_status:value,in_pits:false},true),'—');
  }
  assert.match(h.participantStatus({finish_status:0,in_pits:true}),/>PIT<\/span>/);
  assert.equal(h.participantStatus({finish_status:0,in_pits:false}),'—');
});
const strategyDemo = () => structuredClone(require('../tools/engineer_demo.cjs').engineerDemo().strategy);

test('LMU resource presentation has explicit units, limiting VE and actionable settings', () => {
  const d=strategyDemo(),html=helpers().strategyWidget(d);
  for(const text of ['Virtual Energy','LIMIT','63.0%','10.2%/lap','6.2 laps','SET VE TO 72%',
    'FUEL RATIO 0.85','Fuel target ≈ 61.2 L','Projected fuel out ≈ 61.2 L','Expected added ≈ 25.6 L','Reserve 1.0 lap','Latest resource-safe stop L33']) assert.ok(html.includes(text),text);
  assert.doesNotMatch(html,/current ratio|Optimal stop|NaN|undefined|Infinity/);
});

test('fuel-only LMU settings omit irrelevant VE and future providers do not inherit LMU labels', () => {
  const d=strategyDemo(); d.resources=d.resources.slice(0,1);d.limiting_resource='fuel';
  d.provider_pit_settings={provider:'lmu',energy_kind:'NONE',fuel_target_l:42,expected_fuel_added_l:20};
  const html=helpers().strategyWidget(d);
  assert.match(html,/SET FUEL TO 42.0 L/); assert.doesNotMatch(html,/SET VE|FUEL RATIO|Virtual Energy/);
  d.simulator_provider='synthetic-provider';d.resources[0].pit_service_mode='ADD_AMOUNT';d.provider_pit_settings=null;
  assert.doesNotMatch(helpers().strategyWidget(d),/LMU PIT SETTINGS|SET FUEL TO|SET VE|FUEL RATIO/);
});

test('resource warnings distinguish Fuel and Energy shortfall, capacity and additional stops', () => {
  const d=strategyDemo();d.status='unsafe_plan';
  d.shortfall=[{resource_kind:'fuel',laps:1.2},{resource_kind:'energy',laps:.7}];
  d.provider_pit_settings.capacity_feasible=false;d.provider_pit_settings.additional_stop_required=true;
  const html=helpers().strategyWidget(d);
  for(const text of ['UNSAFE PLAN','Fuel short by 1.2 laps','VE short by 0.7 laps','ADDITIONAL STOP REQUIRED','Tank capacity insufficient']) assert.ok(html.includes(text));
  assert.match(html,/strategy-danger/);
});

test('finish estimates, balanced and no-stop states remain explicit', () => {
  const d=strategyDemo();d.finish_projection.kind='timed_estimate';d.balanced=true;
  assert.match(helpers().strategyWidget(d),/Projected finish ≈ L38/);
  assert.match(helpers().strategyWidget(d),/BALANCED/);
  d.status='no_stop_required';d.provider_pit_settings=null;
  const html=helpers().strategyWidget(d);
  assert.match(html,/strategy-safe/);assert.match(html,/No resource stop required/);assert.doesNotMatch(html,/SET VE/);
  d.status='box_this_lap';assert.match(helpers().strategyWidget(d),/BOX THIS LAP/);
});

test('STR-001: reserve-only and uncertain finishes are advisory, a genuine shortage stays a clear warning', () => {
  const h = helpers(), d = strategyDemo(); d.provider_pit_settings = null;
  d.finish_projection = {kind: 'timed_estimate', finish_lap: 42, finish_lap_min: 41, finish_lap_max: 43, uncertain: true, pace_seconds: 117.5}; d.lap_phase_known = true;
  d.status = 'finish_reachable_low_reserve'; d.finish_certain = true; d.planned_stop_lap = null;
  d.reserve_shortfall = [{resource_kind: 'fuel', laps: .4}]; d.possible_shortfall = [];
  let html = h.strategyWidget(d);
  assert.match(html, /No immediate stop · reserve below target/); assert.match(html, /strategy-attention/);
  assert.match(html, /Projected finish ≈ L41–L43/); assert.match(html, /pace-based estimate; bounds not guaranteed/); assert.doesNotMatch(html, /strategy-danger|BOX THIS LAP|Resource stop required/);
  assert.match(html, /safety reserve is not fully covered\. No immediate stop is recommended/);
  assert.match(html, /Fuel reserve short by 0\.4 laps · finish still reachable/);
  d.finish_certain = false; d.possible_shortfall = [{resource_kind: 'energy', laps: .3}];
  html = h.strategyWidget(d);
  assert.match(html, /latest possible one \(L43\)\. Whether a stop is needed depends on the lap the flag falls; no stop is required now/);
  assert.match(html, /would be short by 0\.3 laps if the finish is the latest possible lap \(L43\)/);
  d.lap_phase_known = false; assert.match(h.strategyWidget(d), /\(lap position unknown\)/);
  // A genuine shortage keeps the danger copy and says what the number means.
  d.status = 'finish_shortfall'; d.shortfall = [{resource_kind: 'fuel', laps: .5, includes_reserve: false}];
  html = h.strategyWidget(d);
  assert.match(html, /strategy-danger/); assert.match(html, /Finish resource shortfall/);
  assert.match(html, /Fuel short by 0\.5 laps \(to the earliest possible finish\)/);
  d.status = 'stop_required'; d.shortfall = [{resource_kind: 'fuel', laps: .5, includes_reserve: true}];
  assert.match(h.strategyWidget(d), /short by 0\.5 laps \(including reserve\)/);
});

test('unknown capability and unavailable values render safely without provider string injection', () => {
  const d=strategyDemo();d.status='capability_unknown';d.provider_pit_settings=null;
  d.resources[0].current=null;d.resources[0].sample_count='<img onerror=x>';
  const html=helpers().strategyWidget(d);
  assert.match(html,/Energy capability unknown/);assert.match(html,/&lt;img/);
  assert.doesNotMatch(html,/<img|NaN|Infinity|undefined|SET VE/);
});

test('VE states distinguish unknown, stale, collecting and ready without a fuel-only fallback', () => {
  const render=(state,patch)=>{
    const d=strategyDemo();d.status='collecting_or_stale';d.provider_pit_settings=null;d.at_pit=[];
    Object.assign(d.resources[1],{state,...patch});
    return helpers().strategyWidget(d);
  };
  const collecting=render('collecting',{consumption_per_lap:null,range_laps:null,available:false,sample_count:2});
  assert.match(collecting,/63\.0%/);assert.match(collecting,/consumption unknown/);assert.match(collecting,/Collecting laps · 2\/3 valid/);
  const unknown=render('no_current_value',{current:null,consumption_per_lap:null,range_laps:null,available:false});
  assert.match(unknown,/UNKNOWN/);assert.match(unknown,/No valid current value/);
  const stale=render('stale',{fresh:false,range_laps:null,available:false});
  assert.match(stale,/Stale · not live/);
  for(const html of [collecting,unknown,stale]) assert.doesNotMatch(html,/SET (VE|FUEL) TO|NaN|undefined|Infinity/);
  assert.match(render('ready',{}),/5 samples/);
});

function trackFixture(over = {}) {
  const ring = Array.from({length: 40}, (_, i) => [Math.round(500 * Math.cos(i / 40 * 2 * Math.PI)), Math.round(300 * Math.sin(i / 40 * 2 * Math.PI))]);
  return {geometry: {state: 'complete', complete: true, closed: true, progress: null, points: ring,
      point_sectors: ring.map((_, i) => i < 13 ? 1 : i < 27 ? 2 : 3), sector_boundaries_m: [1000, 2000], length_m: 3000},
    vehicles: [{participant_id: 'focus', x: 500, z: 0, in_pits: false, position: 1, name: 'Synthetic A'},
      {participant_id: 'other', x: -500, z: 0, in_pits: false, position: 2, name: 'Synthetic B'},
      {participant_id: 'pitter', x: 0, z: 300, in_pits: true, position: 3, name: 'Synthetic C'}],
    vehicles_age_s: .2, vehicles_fresh: true,
    race_control: {phase: 'green', sector_flags: ['clear', 'clear', 'clear'], safety_car_active: false, fresh: true, age_s: .2, ...over.race_control},
    ...over.track};
}

test('track map highlights focus, marks yellow sector and shows no alarm in the green state', () => {
  const h = helpers();
  const green = h.trackMapPanel({track_map: trackFixture()}, 'focus');
  assert.equal((green.match(/class="trk-focus"/g) || []).length, 1);
  assert.match(green, />GREEN</);
  assert.doesNotMatch(green, /YELLOW|SAFETY|STOPPED|trk-yellow|FLAG UNRECOGNIZED|LEARNING/);
  assert.doesNotMatch(green, /NaN|Infinity|undefined/);
  const yellow = h.trackMapPanel({track_map: trackFixture({race_control: {sector_flags: ['clear', 'local_yellow', 'clear']}})}, 'focus');
  assert.match(yellow, /S2 LOCAL YELLOW/);
  assert.match(yellow, /class="trk-yellow"/);
  assert.doesNotMatch(yellow, /S1 LOCAL|S3 LOCAL/);
});

test('pit vehicles are dimmed and never rendered as incidents', () => {
  const html = helpers().trackMapPanel({track_map: trackFixture()}, 'focus');
  assert.match(html, /trk-car pit/);
  assert.doesNotMatch(html, /STOPPED|INCIDENT|CAR STOPPED/);
  assert.match(html, /3 · Synthetic C · pit/);
});

test('track learning, flag-only yellow and race control without geometry stay readable', () => {
  const h = helpers();
  const learning = trackFixture({track: {geometry: {state: 'learning', complete: false, closed: false, progress: .63,
    points: [[0, 0], [100, 20], [200, 30]], point_sectors: null, sector_boundaries_m: null}},
    race_control: {sector_flags: ['clear', 'local_yellow', 'clear']}});
  const html = h.trackMapPanel({track_map: learning}, 'focus');
  assert.match(html, /LEARNING TRACK · 63%/);
  assert.match(html, /S2 LOCAL YELLOW/);
  assert.match(html, /flag only/);
  assert.doesNotMatch(html, /trk-yellow/);
  const unknownProgress = h.trackMapPanel({track_map: trackFixture({track: {geometry: {state: 'learning', complete: false,
    progress: null, points: [], point_sectors: null}}})}, 'focus');
  assert.match(unknownProgress, /LEARNING TRACK</);
  assert.doesNotMatch(unknownProgress, /LEARNING TRACK · /);
  const open = h.trackMapPanel({track_map: learning}, 'focus');
  assert.equal(((open.match(/class="trk-base" d="([^"]+)"/) || [])[1].match(/M/g) || []).length, 1);
});

test('stale, missing and malformed track data degrade without false warnings or NaN', () => {
  const h = helpers();
  const stale = h.trackMapPanel({track_map: trackFixture({track: {vehicles_fresh: false, vehicles_age_s: 30},
    race_control: {fresh: false}})}, 'focus');
  assert.match(stale, /POSITIONS STALE/);
  assert.match(stale, /RACE CONTROL · STALE/);
  assert.doesNotMatch(stale, />GREEN</);
  assert.doesNotMatch(stale, /class="trk-focus"/);
  for (const bad of [undefined, {}, {geometry: {points: [[NaN, 1], ['x', 2], null]}, vehicles: [{x: NaN, z: 1}, {x: Infinity, z: 0}]}]) {
    const html = h.trackMapPanel({track_map: bad}, 'focus');
    assert.doesNotMatch(html, /NaN|Infinity|undefined|>GREEN</);
    assert.match(html, /RACE CONTROL · NO DATA/);
  }
  const fcy = h.trackMapPanel({track_map: trackFixture({race_control: {phase: 'full_course_yellow', safety_car_active: true}})}, 'focus');
  assert.match(fcy, /FULL COURSE YELLOW/);
  assert.match(fcy, /SAFETY CAR ACTIVE/);
  const unknown = h.trackMapPanel({track_map: trackFixture({race_control: {phase: 'unknown', sector_flags: ['unknown', 'clear', 'clear']}})}, 'focus');
  assert.match(unknown, /STATE UNKNOWN/);
  assert.match(unknown, /S1 FLAG UNRECOGNIZED/);
  assert.doesNotMatch(unknown, /LOCAL YELLOW|trk-yellow/);
});

test('versioned local plans isolate session and participant and reject malformed storage', () => {
  const h=helpers(),map=new Map(),storage={getItem:k=>map.get(k),setItem:(k,v)=>map.set(k,v),removeItem:k=>map.delete(k)};
  const sid=syntheticId(99),a=syntheticId(1),b=syntheticId(2);
  assert.ok(h.savePlan(storage,sid,a,32));assert.equal(h.readPlan(storage,sid,a),32);
  assert.equal(h.readPlan(storage,sid,b),null);assert.equal(h.readPlan(storage,syntheticId(98),a),null);
  assert.ok([...map.keys()][0].startsWith('stintara:strategy:v1:'));assert.doesNotMatch([...map.keys()][0],/lmu/i);
  for(const bad of [0,-1,2.5,NaN,'32',true]) assert.equal(h.savePlan(storage,sid,a,bad),false);
  map.set(h.strategyKey(sid,a),'malformed');assert.equal(h.readPlan(storage,sid,a),null);
  assert.ok(h.savePlan(storage,sid,a,null));assert.equal(map.size,0);
  assert.equal(h.savePlan(null,sid,a,32),false);
});

test('manual Apply, focus restore and AUTO use only read-only strategy requests', async () => {
  const field=syntheticField(2),page=await sessionHarness(sessionData(field));
  page.change(field[0].id);await settleFuel();
  page.planInput.value='8';page.planForm.submit({preventDefault(){}});await settleFuel();
  assert.match(page.fuelRequests.at(-1),/strategy\?planned_stop_lap=8$/);
  page.change(field[1].id);await settleFuel();assert.equal(page.planInput.value,'');
  page.planInput.value='9';page.planForm.submit({preventDefault(){}});await settleFuel();
  page.change(field[0].id);await settleFuel();assert.equal(page.planInput.value,8);
  page.planInput.value='4';page.planForm.submit({preventDefault(){}});
  assert.match(page.planFeedback.textContent,/later than completed/);
  page.planAuto.click();await settleFuel();assert.equal(page.planInput.value,'');
  assert.ok(page.fuelRequests.at(-1).endsWith('/strategy'));
});


test('TARGET_LEVEL distinguishes setting target, retained excess fuel and expected addition', () => {
  for (const energy of [true,false]) {
    const d=strategyDemo();
    d.provider_pit_settings={provider:'lmu',energy_kind:energy?'VIRTUAL_ENERGY':'NONE',
      ve_target_percent:50,fuel_ratio_l_per_percent_ve:.86,resulting_fuel_target_l:43,fuel_target_l:43,
      projected_fuel_out_l:51.6,expected_fuel_added_l:0,capacity_feasible:true};
    if(!energy) d.resources=d.resources.slice(0,1);
    const html=helpers().strategyWidget(d);
    assert.ok(html.includes(energy?'Fuel target ≈ 43.0 L':'SET FUEL TO 43.0 L'));
    assert.match(html,/Projected fuel out ≈ 51.6 L/);
    assert.match(html,/Expected added ≈ 0.0 L/);
    assert.doesNotMatch(html,/Fuel carried/);
    d.provider_pit_settings.capacity_feasible=false;
    d.provider_pit_settings.projected_fuel_out_l=null;
    const infeasible=helpers().strategyWidget(d);
    assert.match(infeasible,/Tank capacity insufficient/);
    assert.match(infeasible,/Projected fuel out ≈ —/);
    assert.doesNotMatch(infeasible,/Projected fuel out ≈ (43.0|51.6)/);
  }
});


// --- Track Map V0.2: orientation (presentation only), stored track and real viewport paths ---------------------

function helpersWith(extra = {}) {
  const context = vm.createContext({URL, ...extra});
  vm.runInContext(spectatorScript().split('const sessionId =')[0], context);
  return context;
}
const memoryStorage = () => { const map = new Map(); return {map, getItem: k => map.has(k) ? map.get(k) : null, setItem: (k, v) => map.set(k, String(v))}; };
const ellipse = (rx, rz, tilt = 0, count = 60) => Array.from({length: count}, (_, i) => {
  const a = i / count * 2 * Math.PI, x = rx * Math.cos(a), z = rz * Math.sin(a);
  return [Math.round((x * Math.cos(tilt) - z * Math.sin(tilt)) * 10) / 10, Math.round((x * Math.sin(tilt) + z * Math.cos(tilt)) * 10) / 10];
});
const closedGeometry = points => ({state: 'complete', complete: true, closed: true, progress: null, points, point_sectors: null,
  sector_boundaries_m: null, length_m: 3000, source: 'learned'});
function projectedSpread(h, geometry, mode = 'auto') {
  const {project} = h.trackProjection(geometry, mode), pts = geometry.points.map(project);
  const n = pts.length, cx = pts.reduce((a, p) => a + p[0], 0) / n, cy = pts.reduce((a, p) => a + p[1], 0) / n;
  let xx = 0, yy = 0, xy = 0;
  for (const p of pts) { xx += (p[0] - cx) ** 2; yy += (p[1] - cy) ** 2; xy += (p[0] - cx) * (p[1] - cy); }
  return {xx: xx / n, yy: yy / n, xy: xy / n, width: Math.max(...pts.map(p => p[0])) - Math.min(...pts.map(p => p[0])),
    height: Math.max(...pts.map(p => p[1])) - Math.min(...pts.map(p => p[1]))};
}

test('AUTO leaves a horizontal track alone and lays vertical and diagonal tracks horizontally', () => {
  const h = helpersWith();
  const horizontal = closedGeometry(ellipse(600, 250));
  assert.equal(h.principalRotation(horizontal.points), null);
  assert.equal(h.trackProjection(horizontal, 'auto').angle, 0);
  const vertical = closedGeometry(ellipse(250, 600));
  const v = projectedSpread(h, vertical);
  assert.ok(v.width > v.height * 2, `vertical track made horizontal ${JSON.stringify(v)}`);
  assert.ok(Math.abs(v.xy) < 1e-6 * v.xx);
  for (const degrees of [20, 35, 45, 60, 100, 135, -30, -75]) {
    const diagonal = closedGeometry(ellipse(600, 250, degrees * Math.PI / 180));
    const spread = projectedSpread(h, diagonal);
    assert.ok(spread.xx > spread.yy * 4 && Math.abs(spread.xy) < 0.01 * spread.xx, `${degrees} deg ${JSON.stringify(spread)}`);
    assert.ok(spread.width > spread.height * 2);
  }
});

test('AUTO falls back to the original orientation for degenerate or ambiguous data', () => {
  const h = helpersWith();
  const isOriginal = geometry => {
    const t = h.trackProjection(geometry, 'auto');
    return t.angle === 0 && t.project([3, 4]).join() === '3,-4';
  };
  assert.equal(h.principalRotation([]), null);
  assert.equal(h.principalRotation(undefined), null);
  assert.equal(h.principalRotation(Array.from({length: 20}, () => [5, 5])), null);          // no spread
  assert.equal(h.principalRotation(ellipse(500, 500)), null);                               // circle: no dominant axis
  assert.equal(h.principalRotation(ellipse(600, 250).slice(0, 5)), null);                    // too few points
  assert.equal(h.principalRotation(Array.from({length: 20}, (_, i) => [i % 4 ? NaN : i, i])), null);
  assert.ok(isOriginal(closedGeometry(ellipse(500, 500))));
  assert.ok(isOriginal({...closedGeometry(ellipse(250, 600)), complete: false}));            // partial learning never rotates
  assert.ok(isOriginal({...closedGeometry(ellipse(250, 600)), closed: false}));
  assert.ok(isOriginal(undefined));
  assert.equal(isOriginal(closedGeometry(ellipse(250, 600))), false);
  const original = h.trackProjection(closedGeometry(ellipse(250, 600)), 'original');
  assert.equal(original.angle, 0);
  assert.deepEqual(Array.from(original.project([3, 4])), [3, -4]);
});

test('AUTO rotation never mirrors and preserves every distance', () => {
  const h = helpersWith();
  // Asymmetric outline: a mirrored result would flip the sign of the signed area.
  const shape = [[0, 0], [400, 0], [400, 150], [250, 150], [250, 500], [0, 500], [0, 420], [-100, 250], [0, 120], [40, 60]];
  const area = pts => pts.reduce((a, p, i) => a + (p[0] * pts[(i + 1) % pts.length][1] - pts[(i + 1) % pts.length][0] * p[1]), 0) / 2;
  const geometry = closedGeometry(shape.concat(shape.map(p => [p[0] + 1, p[1] + 1])));
  const screen = geometry.points.map(p => [p[0], -p[1]]);
  const {project, angle} = h.trackProjection(geometry, 'auto');
  assert.notEqual(angle, 0);
  const out = geometry.points.map(project);
  assert.equal(Math.sign(area(out)), Math.sign(area(screen)));
  assert.ok(Math.abs(Math.abs(area(out)) - Math.abs(area(screen))) < 1e-6 * Math.abs(area(screen)));
  for (let i = 0; i < screen.length; i++) for (let j = i + 1; j < screen.length; j++) {
    const before = Math.hypot(screen[i][0] - screen[j][0], screen[i][1] - screen[j][1]);
    assert.ok(Math.abs(before - Math.hypot(out[i][0] - out[j][0], out[i][1] - out[j][1])) < 1e-6);
  }
});

const circlesOf = html => [...html.matchAll(/<circle class="(trk-[a-z ]+?)" cx="(-?[\d.]+)" cy="(-?[\d.]+)"/g)].map(m => [m[1], +m[2], +m[3]]);
const vertices = d => [...d.matchAll(/[ML](-?[\d.]+) (-?[\d.]+)/g)].map(m => [+m[1], +m[2]]);
const baseVertices = html => vertices(html.match(/class="trk-base" d="([^"]+)"/)[1]);

test('centerline, sectors, vehicles, focus and pit markers share one transformation; ORIGINAL changes nothing', () => {
  const h = helpersWith();
  const points = ellipse(250, 600, 0.4, 40);
  const geometry = {...closedGeometry(points), point_sectors: points.map((_, i) => i < 13 ? 1 : i < 27 ? 2 : 3)};
  const vehicles = [{participant_id: 'focus', x: points[5][0], z: points[5][1], in_pits: false, position: 1, name: 'A'},
    {participant_id: 'pit', x: points[20][0], z: points[20][1], in_pits: true, position: 2, name: 'B'}];
  const track = {geometry, vehicles, vehicles_fresh: true, vehicles_age_s: .1,
    race_control: {phase: 'green', sector_flags: ['clear', 'local_yellow', 'clear'], fresh: true, age_s: .1}};
  const snapshot = JSON.stringify(track);
  const auto = h.trackMapPanel({track_map: track, session: {track_name: 'T'}}, 'focus', 'auto');
  const original = h.trackMapPanel({track_map: track, session: {track_name: 'T'}}, 'focus', 'original');
  assert.equal(JSON.stringify(track), snapshot, 'raw geometry is never modified');
  const base = baseVertices(auto), cars = circlesOf(auto);
  const focus = cars.find(c => c[0] === 'trk-focus'), pit = cars.find(c => c[0].startsWith('trk-car'));
  assert.deepEqual(focus.slice(1), base[5]);
  assert.deepEqual(pit.slice(1), base[20]);
  const yellow = vertices(auto.match(/class="trk-yellow" d="([^"]+)"/)[1]);
  assert.ok(yellow.length > 2 && yellow.every(p => base.some(b => b[0] === p[0] && b[1] === p[1])));
  const raw = baseVertices(original);
  assert.deepEqual(raw.slice(0, 40), points.map(p => [+p[0].toFixed(1), +(-p[1]).toFixed(1)]));
  assert.deepEqual(circlesOf(original).find(c => c[0] === 'trk-focus').slice(1), raw[5]);
  assert.notDeepEqual(base[0], raw[0]);
  const extent = (pts, i) => Math.max(...pts.map(p => p[i])) - Math.min(...pts.map(p => p[i]));
  assert.ok(extent(base, 0) > extent(base, 1) * 2 && extent(raw, 1) > extent(raw, 0));
  assert.match(auto, /Orientation: AUTO/);
  assert.match(original, /Orientation: ORIGINAL/);
});

test('orientation choice is stored per track, defaults to AUTO and survives blocked or corrupt storage', () => {
  const storage = memoryStorage(), h = helpersWith({localStorage: storage});
  assert.equal(h.trackOrientation('Synthetic A'), 'auto');
  assert.ok(h.saveTrackOrientation('Synthetic A', 'original'));
  assert.equal(h.trackOrientation('Synthetic A'), 'original');
  assert.equal(h.trackOrientation('Synthetic B'), 'auto');
  assert.deepEqual(JSON.parse(storage.map.get('stintara:trackmap:orientation:v1')), {'Synthetic A': 'original'});
  assert.equal(h.saveTrackOrientation('Synthetic A', 'rotated'), false);
  assert.equal(h.saveTrackOrientation('', 'auto'), false);
  for (const bad of ['{', '[]', '"x"', '{"Synthetic C":"north-up"}']) {
    const broken = memoryStorage(); broken.map.set('stintara:trackmap:orientation:v1', bad);
    assert.equal(helpersWith({localStorage: broken}).trackOrientation('Synthetic C'), 'auto');
  }
  const blocked = helpersWith({localStorage: {getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); }}});
  assert.equal(blocked.trackOrientation('Synthetic A'), 'auto');
  assert.equal(blocked.saveTrackOrientation('Synthetic A', 'original'), false);
  assert.equal(blocked.trackOrientation('Synthetic A'), 'original');   // still honoured for this page
  assert.equal(helpersWith().trackOrientation('Synthetic A'), 'auto');  // no storage object at all
});

test('toggle button switches orientation, persists per track and survives polling', async () => {
  const field = syntheticField(2);
  const track = trackFixture({track: {geometry: closedGeometry(ellipse(250, 600, 0.3, 40))}});
  const page = await sessionHarness({...sessionData(field), track_map: track});
  assert.match(page.root.innerHTML, /Orientation: AUTO/);
  const press = () => page.root.click({target: {closest: selector => selector === '#orientation-toggle' ? {} : null}});
  press();
  assert.match(page.root.innerHTML, /Orientation: ORIGINAL/);
  assert.equal(JSON.parse(page.storage.get('stintara:trackmap:orientation:v1'))['Synthetic Track'], 'original');
  await page.poll({...sessionData(field), track_map: track});
  assert.match(page.root.innerHTML, /Orientation: ORIGINAL/, 'choice survives polling');
  page.root.click({target: {closest: () => null}});                       // unrelated clicks do nothing
  assert.match(page.root.innerHTML, /Orientation: ORIGINAL/);
  press();
  assert.match(page.root.innerHTML, /Orientation: AUTO/);
});

test('orientation control appears only for a complete centerline', () => {
  const h = helpersWith();
  const learning = trackFixture({track: {geometry: {state: 'learning', complete: false, closed: false, progress: .3, points: ellipse(250, 600, 0, 20), point_sectors: null}}});
  assert.doesNotMatch(h.trackMapPanel({track_map: learning}, 'focus'), /orientation-toggle/);
  assert.doesNotMatch(h.trackMapPanel({track_map: undefined}, 'focus'), /orientation-toggle/);
  assert.match(h.trackMapPanel({track_map: trackFixture()}, 'focus'), /orientation-toggle/);
});

test('a stored track without live state shows only geometry, never vehicles, flags or a fake green state', () => {
  const h = helpersWith();
  const stored = {geometry: {...closedGeometry(ellipse(500, 300, 0, 40)), source: 'stored'}, vehicles: [], vehicles_age_s: null,
    vehicles_fresh: false, race_control: null, static_only: true};
  const html = h.trackMapPanel({track_map: stored, session: {track_name: 'T'}}, 'focus');
  assert.match(html, /STORED TRACK/);
  assert.match(html, /POSITIONS UNAVAILABLE/);
  assert.match(html, /class="trk-base"/);
  assert.doesNotMatch(html, /trk-car|trk-focus|GREEN|YELLOW|SAFETY|RACE CONTROL|POSITIONS STALE|Waiting for position data|LEARNING|NaN|undefined/);
  const unknown = h.trackMapPanel({track_map: {geometry: {state: 'unknown', complete: false, points: []}, vehicles: [], race_control: null, static_only: false}}, 'focus');
  assert.doesNotMatch(unknown, /STORED TRACK|trk-base|orientation-toggle/);
  assert.match(unknown, /Waiting for position data/);
  assert.match(unknown, /TRACK UNKNOWN/);
  assert.doesNotMatch(h.trackMapPanel({track_map: {...stored, static_only: false}}, 'focus'), /STORED TRACK/);
});

// A tiny media-query evaluator proves which layout path each real browser viewport takes. It does not prove pixels;
// the measured browser run (tools/engineer_demo.cjs --screenshot --viewports) does.
function layoutPaths(width, height) {
  const css = readFileSync(path.join(__dirname, '../server/static/session.html'), 'utf8').match(/<style>([\s\S]*?)<\/style>/)[1];
  const queries = [...css.matchAll(/@media([^{]+)\{/g)].map(m => m[1].trim());
  const matches = query => query.split(',').some(group => group.split(/\s+and\s+/).every(feature => {
    const m = feature.trim().match(/^\((min|max)-(width|height):(\d+)px\)$/);
    if (!m) return false;
    const value = m[2] === 'width' ? width : height;
    return m[1] === 'min' ? value >= +m[3] : value <= +m[3];
  }));
  const find = prefix => { const q = queries.find(query => query.startsWith(prefix)); assert.ok(q, prefix); return q; };
  return {grid: matches(find('(min-width:1200px) and (min-height:951px)')),
    compact: matches(find('(min-width:1800px) and (min-height:800px) and (max-height:950px)')),
    stacked: matches(find('(max-width:1199px)'))};
}

test('real browser viewports take the intended layout paths', () => {
  assert.deepEqual(layoutPaths(1920, 911), {grid: true, compact: true, stacked: false});     // 1080p display, measured 2026-11-07
  assert.deepEqual(layoutPaths(2560, 1271), {grid: true, compact: false, stacked: false});   // 1440p display, measured 2026-11-07
  for (const [w, h] of [[1920, 800], [1920, 900], [1800, 800]]) assert.deepEqual(layoutPaths(w, h), {grid: true, compact: true, stacked: false}, `${w}x${h}`);
  for (const [w, h] of [[2560, 1300], [1920, 1080]]) assert.deepEqual(layoutPaths(w, h), {grid: true, compact: false, stacked: false}, `${w}x${h}`);
  for (const [w, h] of [[1920, 799], [1200, 760], [900, 900]]) assert.equal(layoutPaths(w, h).stacked, true, `${w}x${h}`);
});

test('desktop layouts reserve room for Head-to-Head, Weather and Strategy without shrinking text', () => {
  const css = readFileSync(path.join(__dirname, '../server/static/session.html'), 'utf8').match(/<style>([\s\S]*?)<\/style>/)[1];
  assert.match(css, /grid-template-rows:auto auto minmax\(100px,1fr\) auto 192px/);
  assert.match(css, /\.dashboard\{gap:8px;grid-template-rows:auto auto minmax\(100px,1fr\) auto 184px\}/);
  assert.match(css, /\.fuel-panel\{max-height:clamp\(390px,calc\(100dvh - 760px\),470px\)\}/);
  assert.match(css, /\.h2h dl\{grid-template-columns:max-content minmax\(max-content,1fr\) max-content minmax\(max-content,1fr\)/);
  assert.equal((css.match(/body\{[^}]*font:14px/g) || []).length, 1);                 // base font size unchanged
  for (const block of css.split('@media').slice(1)) assert.doesNotMatch(block.split('\n}\n')[0], /body\{[^}]*font(-size)?:/);
});

const recentItem = (over={}) => ({id:'sess-1', simulator_provider:'lmu', session_type:'Race', track_name:'Synthetic Ring',
  status:'complete', started_at:'2026-11-07T10:00:00Z', ended_at:'2026-11-07T11:00:00Z', participant_count:38,
  winner:null, stintara_driver:null, ...over});
const homeData = items => url => url.includes('recent-results') ? {items} : [];

test('frontpage shows recent results, history link and keeps live sessions', async () => {
  const html = readFileSync(path.join(__dirname, '../server/static/index.html'), 'utf8');
  assert.match(html, /RECENT RESULTS/);
  assert.match(html, /href="\/history"/);
  const root = await render('index.html', homeData([recentItem({
    track_name:'<img onerror=alert(1)>',
    winner:{participant_id:'w', display_name:'<b>Winner</b>', position:1, finish_status:1},
    stintara_driver:{participant_id:'k 1', display_name:'Synthetic', position:7, finish_status:1}})]));
  assert.match(root.innerHTML, /No live sessions/);
  const r = root.recent.innerHTML;
  assert.match(r, /38 participants/);
  assert.match(r, /Winner: &lt;b&gt;Winner/);
  assert.match(r, /Stintara Driver: Synthetic · P7 · FIN/);
  assert.match(r, /\/sessions\/sess-1\/live\?focus=k%201/);
  assert.match(r, /Finished /);
  assert.doesNotMatch(r, /<img|<b>/);
});

test('recent results: empty state, unknown winner is not invented, error is contained', async () => {
  assert.match((await render('index.html', homeData([]))).recent.innerHTML, /No completed races/);
  const r = (await render('index.html', homeData([recentItem({ended_at:null})]))).recent.innerHTML;
  assert.doesNotMatch(r, /Winner|Stintara Driver/);
  assert.match(r, /Finish time unknown/);
  const root = await render('index.html', url => { if (url.includes('recent')) throw new Error('x'); return []; });
  assert.match(root.innerHTML, /No live sessions/);
});

async function renderHistory(handler) {
  const html = readFileSync(path.join(__dirname, '../server/static/history.html'), 'utf8');
  assert.match(html, /SESSION HISTORY/);
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  const els = {};
  const listeners = {};
  const el = id => els[id] ??= {innerHTML:'', textContent:'', value:'', disabled:false,
    addEventListener(type, fn) { listeners[id + ':' + type] = fn; }};
  const urls = [];
  const ctx = {document:{querySelector: el}, URLSearchParams, setTimeout, fetch: async url => {
    urls.push(url); return {ok:true, json: async () => handler(url)}; }};
  vm.runInNewContext(script, ctx);
  const settle = () => new Promise(resolve => setTimeout(resolve, 20));
  await settle();
  return {el, urls, settle, fire: async id => { listeners[id](); await settle(); }};
}

test('history page lists sessions with filters, escaping and pagination links', async () => {
  const handler = url => url.includes('/filters') ? {providers:['lmu','<x>'], tracks:['Synthetic Ring'], session_types:['Race']}
    : {items:[recentItem({track_name:'<script>x</script>'}), recentItem({id:'live-1', status:'live', ended_at:null})],
       limit:20, has_more:true, next_cursor:'c2'};
  const h = await renderHistory(handler);
  const list = h.el('#list').innerHTML;
  assert.match(list, /COMPLETE/); assert.match(list, /LIVE/);
  assert.match(list, /&lt;script&gt;/); assert.doesNotMatch(list, /<script>/);
  assert.match(list, /\/sessions\/live-1\/live/);
  assert.doesNotMatch(list, /Winner/);
  assert.match(h.el('#provider').innerHTML, /&lt;x&gt;/);
  assert.equal(h.el('#prev').disabled, true);
  assert.equal(h.el('#next').disabled, false);
  h.el('#type').value = 'Race'; h.el('#track').value = 'Synthetic Ring';
  await h.fire('#type:change');
  const last = h.urls.at(-1);
  assert.match(last, /session_type=Race/); assert.match(last, /track=Synthetic\+Ring/); assert.doesNotMatch(last, /cursor=|offset=/);
  await h.fire('#next:click');
  assert.match(h.urls.at(-1), /cursor=c2/); assert.match(h.urls.at(-1), /session_type=Race/);
  assert.equal(h.el('#prev').disabled, false);
  assert.match(h.el('#page').textContent, /Page 2/);
  await h.fire('#prev:click');
  assert.doesNotMatch(h.urls.at(-1), /cursor=/);
  assert.equal(h.el('#prev').disabled, true);
});

test('history page empty state', async () => {
  const h = await renderHistory(url => url.includes('/filters') ? {providers:[], tracks:[], session_types:[]}
    : {items:[], limit:20, has_more:false, next_cursor:null});
  assert.match(h.el('#list').innerHTML, /No stored sessions/);
  assert.equal(h.el('#next').disabled, true);
});

test('history: a stale slower response never overwrites the newest request or pager', async () => {
  const pending = [];
  const handler = url => {
    if (url.includes('/filters')) return {providers:[], tracks:[], session_types:[]};
    const page = item => ({items:[item], limit:20, has_more:!url.includes('cursor') && !url.includes('session_type'), next_cursor:'c2'});
    if (url.includes('cursor=c2')) return new Promise(resolve => pending.push(() => resolve(page(recentItem({id:'stale-page-2'})))));
    if (url.includes('session_type=Race')) return page(recentItem({id:'fresh-filtered'}));
    return page(recentItem({id:'page-1'}));
  };
  const h = await renderHistory(handler);
  await h.fire('#next:click');                 // page 2 request stays pending
  assert.match(h.el('#list').innerHTML, /page-1/);
  h.el('#type').value = 'Race';
  await h.fire('#type:change');                // newer filtered request resolves first
  assert.match(h.el('#list').innerHTML, /fresh-filtered/);
  pending.forEach(release => release());       // stale page-2 answer arrives afterwards
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.match(h.el('#list').innerHTML, /fresh-filtered/);
  assert.doesNotMatch(h.el('#list').innerHTML, /stale-page-2/);
  assert.equal(h.el('#prev').disabled, true);  // filter change reset pagination
  assert.equal(h.el('#next').disabled, true);
  assert.match(h.el('#page').textContent, /Page 1/);
});

test('history: a stale failing request cannot replace the current list with an error', async () => {
  let fail;
  const handler = url => {
    if (url.includes('/filters')) return {providers:[], tracks:[], session_types:[]};
    if (url.includes('cursor=c2')) return new Promise((_, reject) => { fail = reject; });
    return {items:[recentItem({id: url.includes('session_type') ? 'filtered' : 'page-1'})], limit:20,
            has_more:!url.includes('session_type'), next_cursor:'c2'};
  };
  const h = await renderHistory(handler);
  await h.fire('#next:click');
  h.el('#type').value = 'Race';
  await h.fire('#type:change');
  fail(new Error('late boom'));
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.match(h.el('#list').innerHTML, /filtered/);
  assert.notEqual(h.el('#list').textContent, 'late boom');
});

test('session page shows chain navigation only from persisted neighbours (#43)', async () => {
  const base = {live:false, participants:[],
    session:{id:'q', track_name:'Synthetic', session_type:'Qualifying', status:'complete'}};
  const none = (await render('session.html', base)).innerHTML;
  assert.doesNotMatch(none, /Previous:|Go to|Waiting for next|coming soon/);
  const both = (await render('session.html', {...base, session:{...base.session,
    previous_session:{id:'p 1', session_type:'Practice'}, next_session:{id:'r', session_type:'Race'}}})).innerHTML;
  assert.match(both, /href="\/sessions\/p%201\/live">← Previous: Practice/);
  assert.match(both, /Qualifying over · <a href="\/sessions\/r\/live">Go to Race →/);
  const escaped = (await render('session.html', {...base, session:{...base.session,
    previous_session:{id:'p', session_type:'<b>x</b>'}}})).innerHTML;
  assert.doesNotMatch(escaped, /<b>x<\/b>/);
});

test('history and home link only an existing previous session (#43)', async () => {
  const withPrev = recentItem({previous_session:{id:'q-1', session_type:'Qualifying'}});
  const home = (await render('index.html', homeData([withPrev]))).recent.innerHTML;
  assert.match(home, /href="\/sessions\/q-1\/live">← Previous: Qualifying/);
  assert.doesNotMatch((await render('index.html', homeData([recentItem({previous_session:null})]))).recent.innerHTML, /Previous:/);
  const h = await renderHistory(url => url.includes('/filters') ? {providers:[], tracks:[], session_types:[]}
    : {items:[withPrev, recentItem({id:'solo'})], limit:20, has_more:false, next_cursor:null});
  const list = h.el('#list').innerHTML;
  assert.equal((list.match(/Previous:/g) || []).length, 1);
});


test('full field V2: Laps, S1-S3 from last timed lap, tyre and damage; unknown stays dash', async () => {
  const known = {sector1:36.931, sector2:50.6, sector3:35.432, last_lap_time:122.963, best_lap_time:121,
    tyre_compound:'Medium', tyre_remaining_min:0.874, damage_regions:0, damage_max:0};
  const damaged = {...known, damage_regions:3, damage_max:1, tyre_compound:'<b>Wet</b>'};
  const unknown = {sector1:null, sector2:null, sector3:null, tyre_compound:null, tyre_remaining_min:null,
    damage_regions:null, damage_max:null};
  const field = [known, damaged, unknown, {}].map((extra, i) => ({id:syntheticId(i+1), display_name:'Driver', position:i+1,
    vehicle_class:'GT3', total_laps:4, finish_status:0, pitstops:0, ...extra}));
  const html = (await sessionHarness(sessionData(field))).root.innerHTML;
  const table = html.slice(html.indexOf('aria-label="Full field standings"'));
  assert.match(table, /<th[^>]*>Laps<\/th>/);
  assert.doesNotMatch(table, /<th[^>]*>Completed laps<\/th>/);
  for (const label of ['S1', 'S2', 'S3', 'Tyre', 'Dmg']) assert.match(table, new RegExp(`<th[^>]*>${label}</th>`));
  const rows = table.split('<tr').slice(2);
  assert.equal(rows.length, 4);
  for (const value of ['36.931', '50.600', '35.432', '>M 87%<', '>0<']) assert.ok(rows[0].includes(value), value);
  assert.doesNotMatch(rows[0], />OK</);
  assert.match(rows[1], /class="dmg"[^>]*>3</);
  assert.doesNotMatch(table, /<b>Wet/);
  for (const row of rows.slice(2)) {
    const cells = row.split('<td').slice(1).map(c => c.replace(/<[^>]*>/g, '').replace(/^[^>]*>/, ''));
    assert.equal(row.includes('36.931'), false);
    assert.ok(row.match(/class="num sector">—</g).length === 3);
  }
  const h = {sectorFmt: null};
  const context = vm.createContext({URL});
  vm.runInContext(spectatorScript().split('const sessionId =')[0] + ';this.api={sectorFmt,tyreText,damageText}', context);
  Object.assign(h, context.api);
  assert.equal(h.sectorFmt(36.9314), '36.931');
  assert.equal(h.sectorFmt(61.5), '1:01.500');
  for (const bad of [null, undefined, -1, 0, NaN, '36.9']) assert.equal(h.sectorFmt(bad), '—');
  assert.equal(context.api.tyreText({}), '—');
  for (const bad of [-1, null, undefined, NaN, 1.5, '2']) assert.equal(context.api.damageText({damage_regions:bad}), '—', String(bad));
  assert.equal(context.api.damageText({}), '—');
  assert.match(context.api.damageText({damage_regions:0, damage_max:0}), /^<span title="[^"]*not validated in-game[^"]*">0<\/span>$/);
  assert.match(context.api.damageText({damage_regions:2, damage_max:1}), /class="dmg"[^>]*>2</);
  assert.match(table, /<th[^>]*title="[^"]*last completed lap/);
  assert.match(table, /Experimental: number of body regions the provider reports as damaged/);
  assert.doesNotMatch(table, /last timed lap/);
});

test('lap time colours follow the server classes; unknown and foreign values stay uncoloured', async () => {
  const lap = (i, best, last, bc, lc) => ({id:syntheticId(i), display_name:`Driver ${i}`, position:i, vehicle_class:'GT3',
    total_laps:4, finish_status:0, pitstops:0, best_lap_time:best, last_lap_time:last, best_lap_class:bc, last_lap_class:lc});
  const field = [lap(1, 100, 100, 'overall', 'overall'), lap(2, 101, 102, null, 'slower'),
    lap(3, 102, 102, null, 'personal'), lap(4, null, 99, null, null), lap(5, 103, 104, 'bogus', '<b>x</b>'),
    lap(6, 104, 104, 'personal', 'personal')];
  const page = await sessionHarness(sessionData(field), `?focus=${field[1].id}`);
  const html = page.root.innerHTML, table = html.slice(html.indexOf('aria-label="Full field standings"'));
  const rows = table.split('<tr').slice(2);
  const spans = row => [...row.matchAll(/<span class="(lap-\w+)"[^>]*>([\d:.]+)<\/span>/g)].map(m => m.slice(1, 3).join(' '));
  assert.deepEqual(spans(rows[0]), ['lap-overall 1:40.000', 'lap-overall 1:40.000']);
  assert.deepEqual(spans(rows[1]), ['lap-slower 1:42.000']);
  assert.deepEqual(spans(rows[2]), ['lap-personal 1:42.000']);
  assert.deepEqual(spans(rows[3]), []);   // missing Best and an incomparable Last stay neutral
  assert.deepEqual(spans(rows[5]), ['lap-personal 1:44.000']);   // Last only: a stray personal Best class is never rendered
  assert.deepEqual(spans(rows[4]), []);   // unknown class values are never rendered as colour
  assert.equal((rows.join('').match(/class="lap-overall"/g) || []).length, 2);   // only one record holder
  assert.doesNotMatch(html, /best-time/);
  // Compact one-line legend above the table; the long explanation lives in a collapsible help.
  const legend = html.match(/<span class="lap-legend"[^>]*>(.*?neutral)<\/span>/s)[1];
  assert.match(legend, /Fastest Lap.*Personal Best \(Last\).*Slower Lap.*Best otherwise neutral/s);
  assert.ok(html.indexOf('lap-legend') < html.indexOf('aria-label="Full field standings"'));
  assert.doesNotMatch(table, /Race Gap is leader-relative/);
  assert.match(html, /<details class="table-help" id="full-help-details"><summary id="full-help-toggle"[^>]*>Info<\/summary><div class="help-body" id="full-help">[\s\S]*sectors of the last completed lap[\s\S]*Gap<\/strong> is leader-relative[\s\S]*Feed freshness does not establish race completion/);
  // Focus line and head-to-head show the same classes as the table for the same time.
  assert.match(html, /<span>Best 1:41\.000<\/span>/);
  assert.match(html, /<span>Last <span class="lap-slower"[^>]*>1:42\.000<\/span>/);
  assert.match(html, /<dt>Best<\/dt><dd>1:41\.000<\/dd>/);
  // Session switch / payload without classes: no colour is carried over.
  const bare = field.map(({best_lap_class, last_lap_class, ...p}) => p);
  await page.poll(sessionData(bare));
  assert.doesNotMatch(page.root.innerHTML.replace(/<span class="lap-legend".*?neutral<\/span>/s, ''), /class="lap-(overall|personal|slower)"/);
});

test('full field help stays open across polls and the legend is one compact line', async () => {
  const field = syntheticField(3);
  const page = await sessionHarness(sessionData(field));
  assert.equal((page.root.innerHTML.match(/class="lap-legend"/g) || []).length, 1);
  assert.equal(page.helpDetails.open, false);
  page.helpDetails.open = true;
  await page.poll(sessionData(field));
  assert.equal(page.helpDetails.open, true);
});

// --- Trackmap V2: P labels, rivals from Head-to-Head semantics, sector ticks (synthetic ids and names only) ---
const labelsOf = html => [...html.matchAll(/<text class="trk-label (\w+)"[^>]*>([^<]*)</g)].map(m => `${m[1]}:${m[2]}`);
const ticksOf = html => [...html.matchAll(/<line class="trk-sector" x1="(-?[\d.]+)" y1="(-?[\d.]+)" x2="(-?[\d.]+)" y2="(-?[\d.]+)"/g)]
  .map(m => [(+m[1] + +m[3]) / 2, (+m[2] + +m[4]) / 2]);
function v2Field(positions, extra = {}) {
  return positions.map((position, i) => ({id: syntheticId(i + 1), display_name: 'Same Name', position, vehicle_class: 'GT3',
    total_laps: 10, ...(extra[i] || {})}));
}
function v2Track(field, over = {}) {
  const ring = ellipse(250, 600, 0, 40);
  const markers = [{boundary: 1, point: ring[10], direction: [0, 1]}, {boundary: 2, point: ring[28], direction: [1, 0]}];
  return {geometry: {...closedGeometry(ring), sector_boundaries_m: [1000, 2000], sector_markers: markers}, vehicles_fresh: true, vehicles_age_s: .2,
    vehicles: field.map((p, i) => ({participant_id: p.id, x: ring[i * 3 % 40][0], z: ring[i * 3 % 40][1], in_pits: false,
      position: p.position, name: p.display_name})), race_control: null, ...over};
}
function v2Panel(field, focusIndex, trackOver = {}, mode = 'original') {
  return helpersWith().trackMapPanel({track_map: v2Track(field, trackOver), participants: field, session: {track_name: 'T'}},
    focusIndex === null ? null : field[focusIndex].id, mode);
}

test('trackmap V2: focus and both direct rivals get P labels from adjacent provider positions only', () => {
  const field = v2Field([1, 2, 3, 4, 5, 6]);
  const html = v2Panel(field, 2);
  assert.deepEqual(labelsOf(html).sort(), ['ahead:P2', 'behind:P4', 'focus:P3']);
  assert.equal((html.match(/class="trk-focus"/g) || []).length, 1);
  assert.equal((html.match(/class="trk-rival-ring/g) || []).length, 2);
  assert.match(html, /· ahead of focus/); assert.match(html, /· behind focus/);
  // Identity is participant_id: identical display names never change who is labelled.
  assert.equal(new Set(field.map(p => p.display_name)).size, 1);
});

test('trackmap V2: P1 and the last driver have only one rival, unknown focus position is not guessed', () => {
  const field = v2Field([1, 2, 3]);
  assert.deepEqual(labelsOf(v2Panel(field, 0)).sort(), ['behind:P2', 'focus:P1']);
  assert.deepEqual(labelsOf(v2Panel(field, 2)).sort(), ['ahead:P2', 'focus:P3']);
  const unknown = v2Field([1, null, 3]);
  assert.deepEqual(labelsOf(v2Panel(unknown, 1)), ['focus:P—']);
  assert.deepEqual(labelsOf(v2Panel(field, null)), []);   // no focus: plain dots only
});

test('trackmap V2: duplicate or contradictory positions never produce a rival; lapped cars follow provider positions', () => {
  const duplicate = v2Field([1, 2, 2, 3, 4]);   // two cars claim P2
  assert.deepEqual(labelsOf(v2Panel(duplicate, 3)).sort(), ['behind:P4', 'focus:P3']);   // ambiguous P2 is not chosen
  const nonsense = v2Field([1, 0, -4, 1.5, '2']);
  assert.deepEqual(labelsOf(v2Panel(nonsense, 0)), ['focus:P1']);
  // Adjacent provider position wins even when the neighbour is laps down; no distance or lap logic is applied.
  const lapped = v2Field([1, 2, 3], {1: {total_laps: 8}, 2: {total_laps: 7}});
  assert.deepEqual(labelsOf(v2Panel(lapped, 1)).sort(), ['ahead:P1', 'behind:P3', 'focus:P2']);
});

test('trackmap V2: stale vehicle positions and stored-only sessions carry no labels or rival styling', () => {
  const field = v2Field([1, 2, 3]);
  const stale = v2Panel(field, 1, {vehicles_fresh: false});
  assert.deepEqual(labelsOf(stale), []);
  assert.doesNotMatch(stale, /trk-rival|class="trk-focus"|class="trk-leader/);
  const stored = v2Panel(field, 1, {vehicles: [], vehicles_fresh: false, static_only: true, vehicles_age_s: null});
  assert.deepEqual(labelsOf(stored), []);
  assert.equal(ticksOf(stored).length, 2);   // the stored geometry still shows its learned sector boundaries
  assert.match(stored, /STORED TRACK/);
});

test('trackmap V2: labels never overlap each other or other vehicles; the focus has priority when space is short', () => {
  const h = helpersWith();
  const dots = [{key: 0, at: [100, 100], r: 6}, {key: 1, at: [112, 100], r: 6}, {key: 2, at: [88, 100], r: 6}, {key: 3, at: [100, 112], r: 6}];
  const items = [{key: 0, role: 'focus', at: [100, 100], r: 8, text: 'P12'}, {key: 1, role: 'ahead', at: [112, 100], r: 7, text: 'P11'},
    {key: 2, role: 'behind', at: [88, 100], r: 7, text: 'P13'}];
  const placed = h.layoutTrackLabels(items, 14, dots);
  assert.equal(placed[0].role, 'focus');
  assert.ok(placed.length >= 1 && placed.length <= 3);
  for (let i = 0; i < placed.length; i++) {
    for (let j = i + 1; j < placed.length; j++) {
      const a = placed[i], b = placed[j];
      assert.ok(!(a.x0 < b.x1 && b.x0 < a.x1 && a.y0 < b.y1 && b.y0 < a.y1), `${a.text} overlaps ${b.text}`);
    }
  }
  // A rival with no free spot is dropped, never stacked on the focus label.
  const walled = [{key: 0, at: [0, 0], r: 6}, ...Array.from({length: 24}, (_, i) => ({key: i + 1, at: [Math.cos(i / 24 * 6.283) * 14, Math.sin(i / 24 * 6.283) * 14], r: 6}))];
  const crowded = h.layoutTrackLabels([{key: 0, role: 'focus', at: [0, 0], r: 8, text: 'P5'}, {key: 1, role: 'ahead', at: [14, 0], r: 7, text: 'P4'}], 14, walled);
  assert.equal(crowded[0].role, 'focus');
  assert.ok(crowded.length <= 2);
});

test('trackmap V2: sector ticks sit on the centerline at the observed boundaries and follow AUTO/ORIGINAL', () => {
  const field = v2Field([1, 2, 3]);
  const ring = ellipse(250, 600, 0, 40);
  const original = ticksOf(v2Panel(field, 1, {}, 'original'));
  assert.equal(original.length, 2);
  // ORIGINAL: identity projection (x, -z), so each tick centre is the projected marker point itself.
  assert.deepEqual(original.map(t => t.map(v => +v.toFixed(1))), [10, 28].map(i => [+ring[i][0].toFixed(1), +(-ring[i][1]).toFixed(1)]));
  const autoHtml = v2Panel(field, 1, {}, 'auto');
  const auto = ticksOf(autoHtml);
  assert.equal(auto.length, 2);
  const autoBase = baseVertices(autoHtml);
  for (const t of auto) assert.ok(autoBase.some(b => Math.hypot(b[0] - t[0], b[1] - t[1]) < 60), 'AUTO tick stays on the rotated centerline');
});

test('trackmap V2: missing, invalid or learning-state sector markers draw nothing; a new session starts clean', () => {
  const field = v2Field([1, 2, 3]);
  const geometry = v2Track(field).geometry;
  const draw = markers => ticksOf(v2Panel(field, 1, {geometry: {...geometry, sector_markers: markers}})).length;
  assert.equal(draw(null), 0);
  assert.equal(draw([]), 0);
  assert.equal(draw([geometry.sector_markers[0]]), 0);                                       // one boundary only
  assert.equal(draw([geometry.sector_markers[1], geometry.sector_markers[0]]), 0);           // wrong order
  assert.equal(draw([{...geometry.sector_markers[0], point: [NaN, 0]}, geometry.sector_markers[1]]), 0);
  assert.equal(draw([{...geometry.sector_markers[0], direction: [0, 0]}, geometry.sector_markers[1]]), 0);
  assert.equal(draw('1000,2000'), 0);
  assert.equal(ticksOf(v2Panel(field, 1, {geometry: {...geometry, complete: false, closed: false, state: 'learning'}})).length, 0);
  // Session switch: a payload without markers or fresh vehicles leaves nothing of the previous session behind.
  const next = helpersWith().trackMapPanel({track_map: {geometry: {state: 'unknown', complete: false, closed: false, points: []}, vehicles: [], vehicles_fresh: false},
    participants: v2Field([1, 2]), session: {track_name: 'Other'}}, syntheticId(1), 'auto');
  assert.deepEqual(labelsOf(next), []);
  assert.equal(ticksOf(next).length, 0);
});

test('trackmap V2: a larger synthetic race keeps exactly one focus and at most two rival labels', () => {
  const field = v2Field(Array.from({length: 40}, (_, i) => i + 1));
  const html = v2Panel(field, 19);
  const labels = labelsOf(html);
  assert.equal(labels.filter(l => l.startsWith('focus:')).length, 1);
  assert.ok(labels.filter(l => !l.startsWith('focus:')).length <= 2);
  assert.ok(labels.includes('focus:P20'));
  assert.equal((html.match(/class="trk-car/g) || []).length + (html.match(/class="trk-focus"/g) || []).length, 40);
});

test('latency probe analysis separates cadence, server age, polling and render time (synthetic samples)', () => {
  const { analyse } = require('../tools/trackmap_latency.cjs');
  // Scoring messages arrive every 200 ms (x = 1, 2, ...); the page polls every 500 ms, fetch takes 10 ms, DOM +4 ms, paint +9 ms.
  const resp = [], dom = [], paint = [];
  for (let k = 0; k < 10; k++) {
    const t0 = 1000 + k * 500, t1 = t0 + 10, latest = Math.floor((t1 - 100) / 200);   // message n arrives at 100 + 200 n
    resp.push({ t0, t1, age: (t1 - (100 + 200 * latest)) / 1000, x: latest });
    dom.push(t1 + 4); paint.push(t1 + 9);
  }
  const report = analyse(resp, dom, paint);
  assert.ok(report.polls_with_new_position >= 8, 'every poll saw a newer position');
  assert.equal(report.poll_interval_ms.mean, 500);
  assert.equal(report.fetch_ms.mean, 10);
  assert.equal(report.dom_after_response_ms.mean, 4);
  assert.equal(report.paint_after_response_ms.mean, 9);
  assert.ok(report.server_age_ms.max < 200 && report.server_age_ms.mean > 0);
  assert.ok(report.worst_case_age_ms <= 200 + 9 + 500 + 1, 'worst case = age + paint + one poll interval');
  assert.equal(analyse([], [], []).server_age_ms, null);   // no samples: nothing invented
});

test('latency probe map analysis: drawn steps, age at the paint and at arbitrary instants (synthetic samples)', () => {
  const { analyseMap } = require('../tools/trackmap_latency.cjs');
  // A response every 250 ms carrying a 100 ms old position; the map is drawn 5 ms after each response, painted 10 ms after.
  const resp = [], steps = [];
  for (let k = 0; k < 20; k++) { const t1 = 1000 + k * 250; resp.push({ t0: t1 - 3, t1, age: 0.1, kind: 'vehicles' }); steps.push({ t: t1 + 5, p: t1 + 10 }); }
  const map = analyseMap(resp, steps, 5000);
  assert.equal(map.visible_updates, 20);
  assert.equal(map.visible_updates_per_s, 4);
  assert.equal(map.step_interval_ms.median, 250);
  assert.equal(map.age_at_paint_ms.median, 110);                       // 100 server + 10 browser
  assert.ok(map.age_at_random_instant_ms.max <= 110 + 250 && map.age_at_random_instant_ms.median > 110);
  assert.equal(analyseMap([], [], 1000).step_interval_ms, null);        // nothing recorded: nothing invented
});

// --- Vehicles-only refresh (#55) -----------------------------------------------------------------------------------

test('vehicle refresh rules: cadence is clamped and only advertised for live, non-stored maps', () => {
  const h = helpers();
  assert.equal(h.vehicleRefreshMs({vehicle_refresh_ms: 250}), 250);
  assert.equal(h.vehicleRefreshMs({vehicle_refresh_ms: 5}), 100);
  assert.equal(h.vehicleRefreshMs({vehicle_refresh_ms: 60000}), 2000);
  for (const bad of [undefined, null, {}, {vehicle_refresh_ms: 0}, {vehicle_refresh_ms: 'x'}, {vehicle_refresh_ms: 250, static_only: true}]) {
    assert.equal(h.vehicleRefreshMs(bad), null);
  }
  assert.equal(h.vehicleBackoff(250, 0), 250);
  assert.equal(h.vehicleBackoff(250, 2), 1000);
  assert.equal(h.vehicleBackoff(250, 30), 2000);
});

test('vehicle samples: only newer data of the same server run replaces held data', () => {
  const h = helpers();
  const sample = (seq, over = {}) => h.vehicleSample({seq, server_epoch: 'e1', vehicles: [], vehicles_age_s: 0.1, vehicles_fresh: true, ...over});
  const held = sample(10);
  assert.equal(h.acceptVehicles(null, sample(1)), true);
  assert.equal(h.acceptVehicles(held, sample(11)), true);
  assert.equal(h.acceptVehicles(held, sample(10)), false);                         // repeated sample
  assert.equal(h.acceptVehicles(held, sample(9)), false);                          // out of order
  assert.equal(h.acceptVehicles(held, sample(10, {vehicles_fresh: false})), true); // same sample, now stale
  assert.equal(h.acceptVehicles(held, sample(1, {server_epoch: 'e2'})), true);     // server restarted: counter restarts
  assert.equal(h.acceptVehicles(held, null), false);
  // the full /live payload uses vehicles_seq; malformed samples are rejected
  assert.equal(h.vehicleSample({vehicles_seq: 3, server_epoch: 'e1', vehicles: []}).seq, 3);
  for (const bad of [null, {}, {seq: '3', server_epoch: 'e1', vehicles: []}, {seq: 3, vehicles: []}, {seq: 3, server_epoch: 'e1'}]) {
    assert.equal(h.vehicleSample(bad), null);
  }
  assert.equal(h.vehiclesGoneStale({fresh: true, heardAt: 0}, 5001), true);
  assert.equal(h.vehiclesGoneStale({fresh: true, heardAt: 0}, 4999), false);
  assert.equal(h.vehiclesGoneStale({fresh: false, heardAt: 0}, 60000), false);
  assert.equal(h.vehiclesGoneStale(null, 60000), false);
});

test('vehicle layer is a separate group; geometry and vehicles never mix', () => {
  const h = helpers();
  const field = Array.from({length: 40}, (_, i) => ({id: `p${i}`, position: i + 1, display_name: `Driver ${i}`}));
  const track = v2Track(field);
  const size = {width: 1000, height: 500};
  const svg = h.trackMapSvg(track, 'p3', 'original', h.trackRoles(field, 'p3'), size);
  const parts = h.trackMapParts(track, 'p3', 'original', h.trackRoles(field, 'p3'), size);
  assert.equal(svg, h.trackMapSvgOf(parts));
  assert.match(svg, /<g id="trk-vehicles">/);
  assert.equal((parts.vehicles.match(/<circle class="trk-(car|focus)"/g) || []).length, 40);
  assert.doesNotMatch(parts.vehicles, /trk-base|trk-sector|trk-yellow/);
  assert.doesNotMatch(parts.geometry, /trk-car|trk-focus|trk-label/);
  assert.equal(h.trackMapParts({geometry: {points: []}, vehicles: []}, null, 'auto', null), null);
  assert.match(h.trackMapSvg({geometry: {points: []}, vehicles: []}, null), /Waiting for position data/);
  // moving one car changes the layer only; geometry and view box stay byte-identical
  const moved = v2Track(field); moved.vehicles[4] = {...moved.vehicles[4], x: moved.vehicles[4].x + 1};
  const next = h.trackMapParts(moved, 'p3', 'original', h.trackRoles(field, 'p3'), size);
  assert.equal(next.geometry, parts.geometry); assert.equal(next.viewBox, parts.viewBox); assert.notEqual(next.vehicles, parts.vehicles);
});

async function vehicleHarness({track, vehicles = () => ({ok: false, status: 503, json: async () => ({})}), hidden = false, live = true} = {}) {
  const field = Array.from({length: 40}, (_, i) => ({id: `p${i}`, position: i + 1, display_name: `Driver ${i}`}));
  const timers = []; let timerId = 0, clock = 1000;
  const counters = {rootRenders: 0, layerWrites: 0, areaWrites: 0, liveRequests: 0, vehicleRequests: [], listeners: {}};
  let root = '', layerHtml = null, areaHtml = null;
  const mapOf = html => html.match(/<div class="map-area">([\s\S]*?)<\/div><\/section>/)?.[1] ?? '';
  const layer = {get innerHTML() { return layerHtml ?? (mapOf(root).match(/<g id="trk-vehicles">([\s\S]*?)<\/g><\/svg>/)?.[1] ?? ''); },
    set innerHTML(value) { layerHtml = value; counters.layerWrites++; }};
  const area = {get innerHTML() { return areaHtml ?? mapOf(root); }, set innerHTML(value) { areaHtml = value; counters.areaWrites++; },
    querySelector: name => name === 'svg' && mapOf(root).startsWith('<svg') && areaHtml === null ? {
      getAttribute: attr => attr === 'viewBox' ? mapOf(root).match(/viewBox="([^"]*)"/)?.[1] : null,
      querySelector: id => id === '#trk-vehicles' ? layer : null} : null};
  const rootEl = {get innerHTML() { return root; }, set innerHTML(value) { root = value; layerHtml = areaHtml = null; counters.rootRenders++; },
    textContent: '', addEventListener() {}};
  const selector = {innerHTML: '', value: '', addEventListener() {}};
  const doc = {hidden, activeElement: null,
    addEventListener: (name, fn) => { counters.listeners[name] = fn; },
    querySelector: name => name === '#root' ? rootEl : name === '#focus' ? selector : name === '.map-area' ? area : name === '#fuel' ? {textContent: '', innerHTML: ''} : null};
  const state = {current: {live, session: {id: syntheticId(99), track_name: 'T', session_type: 'Race'}, participants: field,
    track_map: track ?? {...v2Track(field), server_epoch: 'e1', vehicles_seq: 10, vehicle_refresh_ms: 250}}};
  const context = vm.createContext({URL, location: {href: 'http://localhost/sessions/x/live'}, history: {replaceState() {}}, document: doc,
    performance: {now: () => clock}, AbortController,
    setTimeout: (fn, ms) => { const id = ++timerId; timers.push({id, fn, ms}); return id; },
    clearTimeout: id => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
    fetch: async (url, options) => {
      if (url.includes('/vehicles')) { counters.vehicleRequests.push({url, options}); return vehicles(url, counters); }
      if (url.includes('/live')) { counters.liveRequests++; return {ok: true, json: async () => JSON.parse(JSON.stringify(state.current))}; }
      return {ok: false, status: 503, json: async () => ({})};
    }});
  vm.runInContext(spectatorScript(), context);
  const settle = () => new Promise(resolve => setImmediate(resolve));
  const fire = async predicate => { const i = timers.findIndex(predicate); assert.ok(i >= 0, 'expected timer'); const [t] = timers.splice(i, 1); t.fn(); await settle(); await settle(); };
  await settle(); await settle();
  const isRefresh = t => t.fn.name === 'refresh', isPoll = t => !isRefresh(t) && t.ms !== 1500;   // 1500 ms: request time-out
  return {counters, timers, state, doc, settle, fire, root: () => root, layer, advance: ms => { clock += ms; },
    poll: () => fire(isRefresh),                                 // the unchanged full /live refresh
    vehicleTimer: () => timers.find(isPoll),
    tick: () => fire(isPoll)};                                   // the next vehicles poll
}
const vehicleBody = (seq, over = {}) => ({session_id: syntheticId(99), live: true, seq, server_epoch: 'e1', vehicles_age_s: 0.1, vehicles_fresh: true,
  vehicles: Array.from({length: 40}, (_, i) => ({participant_id: `p${i}`, x: 100 + i + seq, z: 50, in_pits: false, position: i + 1, name: `Driver ${i}`})), ...over});
const reply = body => ({ok: true, json: async () => body});
const dots = html => (html.match(/<circle class="trk-(car|focus)/g) || []).length;

test('vehicles refresh starts only when the server advertises it and polls the lightweight endpoint', async () => {
  const none = await vehicleHarness({track: {...v2Track([{id: 'p0', position: 1, display_name: 'A'}]), vehicles_seq: 1, server_epoch: 'e1'}});
  assert.equal(none.counters.vehicleRequests.length, 0);          // older server: behaviour unchanged
  const stored = await vehicleHarness({track: {geometry: {state: 'complete', complete: true, closed: true, points: ellipse(250, 600, 0, 40)},
    vehicles: [], static_only: true, vehicle_refresh_ms: 250}});
  assert.equal(stored.counters.vehicleRequests.length, 0);        // stored track of a historical session: no positions
  const offline = await vehicleHarness({live: false});
  assert.equal(offline.counters.vehicleRequests.length, 0);
  const h = await vehicleHarness({vehicles: () => reply(vehicleBody(11))});
  assert.equal(h.counters.vehicleRequests.length, 1);
  assert.match(h.counters.vehicleRequests[0].url, new RegExp(`/api/sessions/${syntheticId(99)}/vehicles$`));
  assert.equal(h.counters.vehicleRequests[0].options.cache, 'no-store');
  assert.ok(h.counters.vehicleRequests[0].options.signal, 'every request can time out');
});

test('a newer vehicles response redraws only the vehicle layer, 40 dots, without rebuilding the dashboard', async () => {
  const h = await vehicleHarness({vehicles: () => reply(vehicleBody(11))});
  assert.equal(h.counters.rootRenders, 1);
  assert.ok(h.counters.layerWrites >= 1);
  assert.equal(h.counters.areaWrites, 0);
  assert.equal(dots(h.layer.innerHTML), 40);
  const writes = h.counters.layerWrites;
  await h.tick();                                                  // the same sample again
  assert.equal(h.counters.layerWrites, writes);                    // is not redrawn
  assert.equal(h.counters.rootRenders, 1);
});

test('the next vehicles poll is scheduled at the advertised cadence, never overlapping the previous request', async () => {
  let release, calls = 0;
  const h = await vehicleHarness({vehicles: () => { calls++; return new Promise(resolve => { release = () => resolve(reply(vehicleBody(10 + calls))); }); }});
  assert.equal(calls, 1);
  await h.poll(); await h.poll();                                   // full refreshes while the request is in flight
  assert.equal(calls, 1, 'a running request is never doubled by the full refresh');
  h.advance(40); release(); await h.settle(); await h.settle();
  const next = h.vehicleTimer();
  assert.ok(next && next.ms <= 250 && next.ms >= 200, 'next poll scheduled at the cadence minus the request time');
});

test('older, repeated or foreign responses never overwrite newer positions', async () => {
  const bodies = [vehicleBody(20), vehicleBody(15), vehicleBody(20), vehicleBody(30, {session_id: syntheticId(7)}), vehicleBody(31, {live: false}),
    vehicleBody(21, {vehicles: []}), vehicleBody(25)];
  const h = await vehicleHarness({vehicles: () => reply(bodies.shift())});
  const first = h.layer.innerHTML;                                  // seq 20 drawn
  assert.equal(dots(first), 40);
  for (let i = 0; i < 4; i++) { await h.tick(); assert.equal(h.layer.innerHTML, first, `response ${i + 2} must be ignored`); }
  await h.tick(); assert.equal(h.layer.innerHTML, '');               // a newer sample 21 without vehicles is a real statement
  await h.tick(); assert.equal(dots(h.layer.innerHTML), 40);         // 25 draws again
});

test('a slow full /live response older than the held vehicles keeps the newer positions', async () => {
  const h = await vehicleHarness({vehicles: () => reply(vehicleBody(40))});
  assert.equal(dots(h.layer.innerHTML), 40);
  h.state.current.track_map.vehicles_seq = 12;                       // the full payload was sampled before seq 40
  h.state.current.track_map.vehicles = v2Track(h.state.current.participants).vehicles.map(v => ({...v, x: 9999}));
  await h.poll();
  assert.doesNotMatch(h.root(), /cx="9999/);
  assert.equal(dots(h.root()), 40);
  h.state.current.track_map.vehicles_seq = 41;                       // and a newer full payload does replace them
  h.state.current.track_map.vehicles = v2Track(h.state.current.participants).vehicles.map(v => ({...v, x: 0, z: 0}));
  await h.poll();
  assert.match(h.root(), /cx="0\.0"/);
});

test('a restarted server (new epoch, restarted counter) is accepted', async () => {
  const bodies = [vehicleBody(50), vehicleBody(51), vehicleBody(2, {server_epoch: 'e2'})];
  const h = await vehicleHarness({vehicles: () => reply(bodies.shift())});
  await h.tick();
  const before = h.layer.innerHTML;
  await h.tick();
  assert.notEqual(h.layer.innerHTML, before);
  assert.match(h.layer.innerHTML, /cy="102\.0"/);                    // first car of seq 2 (x = 100 + i + 2; AUTO orientation turns x into cy)
  assert.doesNotMatch(h.layer.innerHTML, /cy="151\.0"/);
});

test('failures back off, positions turn stale after silence, and the page recovers', async () => {
  let mode = 'ok', n = 0;
  const h = await vehicleHarness({vehicles: () => { n++; if (mode === 'fail') throw new Error('network'); return reply(vehicleBody(60 + n)); }});
  assert.doesNotMatch(h.root(), /POSITIONS STALE/);
  mode = 'fail';
  const delays = [];
  for (let i = 0; i < 4; i++) { await h.tick(); delays.push(h.vehicleTimer().ms); }
  assert.deepEqual(delays, [500, 1000, 2000, 2000]);                 // exponential, capped
  h.advance(6000);
  await h.tick();                                                    // silence beyond five seconds
  assert.match(h.root(), /POSITIONS STALE/);
  assert.match(h.root(), /trk-car stale/);
  mode = 'ok';
  await h.tick();
  assert.doesNotMatch(h.root(), /POSITIONS STALE/);
  assert.ok(h.vehicleTimer().ms <= 250, 'back to the normal cadence after recovery');
});

test('a hidden page stops polling and resumes when visible again; late answers of the old run are ignored', async () => {
  let release, calls = 0;
  const h = await vehicleHarness({vehicles: () => { calls++; return calls === 1 ? new Promise(resolve => { release = () => resolve(reply(vehicleBody(80))); }) : reply(vehicleBody(81)); }});
  const before = h.layer.innerHTML;
  h.doc.hidden = true; h.counters.listeners.visibilitychange();
  release(); await h.settle(); await h.settle();
  assert.equal(h.layer.innerHTML, before, 'the answer of a stopped run is dropped');
  assert.equal(h.vehicleTimer(), undefined, 'no timer while hidden');
  h.doc.hidden = false; h.counters.listeners.visibilitychange(); await h.settle(); await h.settle();
  assert.equal(calls, 2);
  assert.notEqual(h.layer.innerHTML, before);
});

test('a session that stops being live ends the vehicles refresh', async () => {
  const h = await vehicleHarness({vehicles: () => reply(vehicleBody(90))});
  const requests = h.counters.vehicleRequests.length;
  h.state.current.live = false;
  await h.poll();
  assert.equal(h.vehicleTimer(), undefined);
  await h.settle();
  assert.equal(h.counters.vehicleRequests.length, requests);
});

test('load probe summary reports rate, errors and percentiles without inventing values', () => {
  const { summarise } = require('../tools/trackmap_load.cjs');
  const report = summarise([5, 1, 3, 2, 4, 100], 2, 2, 3);
  assert.equal(report.requests, 6);
  assert.equal(report.requests_per_s, 3);
  assert.equal(report.errors, 2);
  assert.equal(report.response_ms.median, 4);               // nearest rank of the sorted samples, as in the other probe
  assert.equal(report.response_ms.max, 100);
  assert.deepEqual(summarise([], 4, 2, 1).response_ms, {median: null, p95: null, max: null});
});

// ---- Pre-race planner (#66)
function preraceUI() {
  const context = vm.createContext({URL, URLSearchParams, Date});
  vm.runInContext(readFileSync(path.join(__dirname, '../server/static/prerace.js'), 'utf8') + ';this.PreRaceUI=PreRaceUI;', context);
  return context.PreRaceUI;
}
const fakeStorage = (initial = {}) => { const m = new Map(Object.entries(initial));
  return {m, getItem: k => m.has(k) ? m.get(k) : null, setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k)}; };
const planOf = (over = {}) => ({status: 'ready', recommendation_available: true, issues: [], sources: {duration_minutes: 'manual'},
  reserve_laps: 1, pace_margin: .02, start: {fuel_l: 99, ve_percent: null}, energy: {capable: false},
  distance: {kind: 'timed', duration_minutes: 60, laps_min: 30, laps_planning: 32, pace_s: 120},
  fuel: {per_lap_l: 3, required_l: 99, tank_capacity_l: 100, full_tank_laps: 33.3, single_stint_feasible: true}, ...over});

test('pre-race plan storage is per driver, validated and survives corrupt data', () => {
  const ui = preraceUI(), store = fakeStorage();
  const state = {v: 1, mode: 'time', values: {duration_minutes: 60, lap_time_s: 'x', bogus: 1}, ve_capable: false,
    sources: {duration_minutes: 'manual', lap_time_s: 'hack'}, context: {track_name: 'Spa', car_name: 'Car'}};
  assert.equal(ui.write(store, 'one', state), true);
  const back = ui.read(store, 'one');
  assert.deepEqual({...back.values}, {duration_minutes: 60});
  assert.deepEqual({...back.sources}, {duration_minutes: 'manual'});
  assert.equal(back.ve_capable, false);
  assert.deepEqual({...ui.read(store, 'two').values}, {});            // another driver never sees this plan
  store.setItem('stintara:prerace:v1:one', '{not json');
  assert.deepEqual({...ui.read(store, 'one').values}, {});
  assert.equal(ui.write(null, 'one', state), false);
  assert.equal(ui.read(null, 'one').mode, 'time');
});

test('pre-race query sends only the selected race-length field and the origin of every value', () => {
  const ui = preraceUI();
  const base = {v: 1, values: {duration_minutes: 60, race_laps: 20, lap_time_s: 120.5}, ve_capable: true,
    sources: {lap_time_s: 'observed', ve_capable: 'observed'}, context: null};
  const timed = new URLSearchParams(ui.query({...base, mode: 'time'}));
  assert.equal(timed.get('duration_minutes'), '60'); assert.equal(timed.get('race_laps'), null);
  assert.equal(timed.get('ve_capable'), 'true');
  assert.match(timed.get('sources'), /lap_time_s:observed/); assert.match(timed.get('sources'), /duration_minutes:manual/);
  const laps = new URLSearchParams(ui.query({...base, mode: 'laps'}));
  assert.equal(laps.get('race_laps'), '20'); assert.equal(laps.get('duration_minutes'), null);
});

test('driver summary escapes content, hides a recommendation it does not have and flags a changed context', () => {
  const ui = preraceUI();
  const empty = ui.summary({plan: planOf({status: 'incomplete', start: null}), context: null}, ui.read(null, 'x'), '/sessions/s/live#prerace');
  assert.match(empty, /No race plan/); assert.match(empty, /Open planner/);
  const state = {v: 1, mode: 'time', values: {duration_minutes: 60}, ve_capable: false, sources: {duration_minutes: 'manual'},
    stamps: {duration_minutes: {track_name: 'Spa', car_name: 'Car A'}}};
  const html = ui.summary({plan: planOf(), context: {track_name: '<img onerror=x>', car_name: 'Car A'}}, state, null);
  assert.match(html, /99\.0 L/); assert.match(html, /30–32 laps/); assert.match(html, /Not verified for this car\/track/);
  assert.doesNotMatch(html, /<img/);
  const blocked = ui.summary({plan: planOf({status: 'incomplete', start: null, issues: [{code: 've_capability_unknown', field: 've_capable'}]}), context: null}, state, null);
  assert.doesNotMatch(blocked, /99\.0 L/); assert.match(blocked, /Unknown whether this car uses Virtual Energy/);
  const tank = ui.summary({plan: planOf({status: 'stop_required', start: null}), context: null}, state, null);
  assert.match(tank, /More than one load/); assert.match(tank, /does not cover the race/);
});

const evidenceOf = (over = {}) => ({session_type: 'Qualify', representative_of_race: null, race_rules: {available: false},
  lap_time: {value: 101.234, sample_count: 5}, fuel_per_lap: {value: 2.5, sample_count: 4},
  ve_per_lap_percent: {value: null}, ve_capable: true, tank_capacity_l: 90, ...over});
const SPA = {track_name: 'Spa', car_name: 'Car A'};
const respOf = (sessionId, over = {}) => ({plan: planOf({status: 'incomplete', start: null, fuel: null}), evidence: evidenceOf(),
  context: {session_id: sessionId, ...SPA}, ...over});

test('engineer planner offers observed values as suggestions and marks qualifying data as not race-representative', () => {
  const ui = preraceUI();
  const html = ui.engineer(respOf('S1'), ui.read(null, 'x'), {sessionId: 'S1', context: SPA});
  assert.match(html, /not available/); assert.match(html, /enter it manually/);
  assert.match(html, /data-adopt="lap_time_s" data-value="101.234" data-session="S1"/);
  assert.match(html, /Qualify session, not race-representative/);
  assert.match(html, /data-adopt-ve="true"/);
  assert.match(html, /No recommendation: data missing/);
  assert.doesNotMatch(html, /99\.0 L/);
});

test('evidence of another session is hidden and cannot be adopted (two splits, driver moved on)', () => {
  const ui = preraceUI();
  // The page shows session A; the driver's live session is now B.
  const html = ui.engineer(respOf('SESSION-B'), ui.read(null, 'x'), {sessionId: 'SESSION-A', context: SPA});
  assert.match(html, /another session of this driver and are not applicable/);
  assert.doesNotMatch(html, /data-adopt/); assert.doesNotMatch(html, /Observed/);
  // A response without any session identity is not trusted either.
  assert.doesNotMatch(ui.engineer(respOf(undefined, {context: {}}), ui.read(null, 'x'), {sessionId: 'SESSION-A', context: SPA}), /data-adopt/);
  // Qualify -> Race of the same driver is a different session: the Qualifying page gets no race evidence.
  assert.doesNotMatch(ui.engineer(respOf('RACE'), ui.read(null, 'x'), {sessionId: 'QUALI', context: SPA}), /data-adopt/);
  assert.match(ui.engineer(respOf('RACE'), ui.read(null, 'x'), {sessionId: 'RACE', context: SPA}), /data-adopt="fuel_per_lap_l"/);
});

function harness(context = SPA, sessionId = 'S1') {
  const ui = preraceUI(), store = fakeStorage(), handlers = {}, fields = [], feedback = {textContent: ''};
  let current = context, rerendered = 0, refreshed = 0;
  const box = {addEventListener: (type, fn) => { handlers[type] = fn; }, querySelector: s => s === '#pr-feedback' ? feedback : null};
  ui.bind(box, {storage: store, slug: () => 'one', refresh: () => { refreshed++; }, rerender: () => { rerendered++; },
    context: () => current, sessionId: () => sessionId});
  const type = (f, value) => handlers.input({target: {dataset: {field: f}, value}});
  const adopt = (f, value, session = sessionId) => handlers.click({target: {dataset: {adopt: f, value, session}}});
  const submit = () => handlers.submit({preventDefault() {}});
  return {ui, store, handlers, feedback, type, adopt, submit, setContext: c => { current = c; },
    counts: () => ({rerendered, refreshed})};
}

test('Use changes only the chosen value; unsaved inputs survive repeated Use and Calculate', () => {
  const h = harness();
  h.type('duration_minutes', '45'); h.type('fuel_per_lap_l', '3,1'); h.type('reserve_laps', '2');
  h.adopt('lap_time_s', '101.234');
  assert.deepEqual({...h.ui.working('one').text}, {duration_minutes: '45', fuel_per_lap_l: '3,1', reserve_laps: '2', lap_time_s: '101.234'});
  assert.deepEqual({...h.ui.read(h.store, 'one').values}, {});               // Use alone saves nothing
  h.adopt('tank_capacity_l', '90.0'); h.adopt('lap_time_s', '101.234');       // repeated adopt, still no loss
  assert.equal(h.ui.working('one').text.duration_minutes, '45');
  // The rendered form shows every unsaved value, not only the adopted one.
  const html = h.ui.engineer(respOf('S1'), h.ui.read(h.store, 'one'), {sessionId: 'S1', context: SPA, draft: h.ui.working('one')});
  assert.match(html, /id="pr-duration_minutes"[^>]*value="45"/); assert.match(html, /id="pr-fuel_per_lap_l"[^>]*value="3,1"/);
  assert.match(html, /id="pr-lap_time_s"[^>]*value="101.234"/); assert.match(html, /observed, unsaved/);
  h.submit();
  let saved = h.ui.read(h.store, 'one');
  assert.deepEqual({...saved.values}, {duration_minutes: 45, fuel_per_lap_l: 3.1, reserve_laps: 2, lap_time_s: 101.234, tank_capacity_l: 90});
  assert.deepEqual({...saved.sources}, {duration_minutes: 'manual', fuel_per_lap_l: 'manual', reserve_laps: 'manual', lap_time_s: 'observed', tank_capacity_l: 'confirmed'});
  assert.deepEqual({...h.ui.working('one').text}, {});                         // draft consumed
  // A later adopt/Calculate round leaves the already saved values and their origin alone.
  h.adopt('fuel_per_lap_l', '2.50'); h.submit();
  saved = h.ui.read(h.store, 'one');
  assert.equal(saved.values.fuel_per_lap_l, 2.5); assert.equal(saved.sources.fuel_per_lap_l, 'observed');
  assert.equal(saved.values.duration_minutes, 45); assert.equal(saved.sources.duration_minutes, 'manual');
  assert.equal(saved.sources.lap_time_s, 'observed');
});

test('invalid text is rejected on Calculate without losing or saving anything', () => {
  const h = harness();
  h.type('duration_minutes', 'abc'); h.type('fuel_per_lap_l', '3');
  h.submit();
  assert.match(h.feedback.textContent, /not a number/);
  assert.deepEqual({...h.ui.read(h.store, 'one').values}, {});
  assert.deepEqual({...h.ui.working('one').text}, {duration_minutes: 'abc', fuel_per_lap_l: '3'});
  h.adopt('lap_time_s', 'NaN');
  assert.equal(h.ui.working('one').text.lap_time_s, undefined);                // a non-number is never adopted
});

test('Calculate and Use keep the car/track stamp of every untouched value (partial adoption)', () => {
  const h = harness({track_name: 'Spa', car_name: 'Car A'});
  h.type('fuel_per_lap_l', '3'); h.type('tank_capacity_l', '100'); h.submit();
  h.setContext({track_name: 'Monza', car_name: 'Car B'});                      // the driver now sits in another car/track
  h.adopt('lap_time_s', '90.5'); h.type('reserve_laps', '2'); h.submit();
  const saved = h.ui.read(h.store, 'one');
  assert.deepEqual({...saved.stamps.fuel_per_lap_l}, {track_name: 'Spa', car_name: 'Car A'});   // not overwritten
  assert.deepEqual({...saved.stamps.tank_capacity_l}, {track_name: 'Spa', car_name: 'Car A'});
  assert.deepEqual({...saved.stamps.lap_time_s}, {track_name: 'Monza', car_name: 'Car B'});    // only the new values
  assert.deepEqual({...saved.stamps.reserve_laps}, {track_name: 'Monza', car_name: 'Car B'});
  assert.deepEqual([...h.ui.staleFields(saved, {track_name: 'Monza', car_name: 'Car B'})].sort(), ['fuel_per_lap_l', 'tank_capacity_l']);
  // Re-typing the identical number is not a change: origin and stamp stay.
  h.type('fuel_per_lap_l', '3'); h.submit();
  assert.deepEqual({...h.ui.read(h.store, 'one').stamps.fuel_per_lap_l}, {track_name: 'Spa', car_name: 'Car A'});
});

test('values for another car or track are flagged, never shown as verified, and can be confirmed explicitly', () => {
  const h = harness();
  h.type('duration_minutes', '60'); h.type('fuel_per_lap_l', '3'); h.submit();
  const state = h.ui.read(h.store, 'one');
  const planStale = respOf('S1', {plan: planOf(), context: {session_id: 'S1', track_name: 'Spa', car_name: 'Car B'}});
  for (const [other, label] of [[{track_name: 'Spa', car_name: 'Car B'}, 'car'], [{track_name: 'Monza', car_name: 'Car A'}, 'track']]) {
    assert.deepEqual([...h.ui.staleFields(state, other)].sort(), ['duration_minutes', 'fuel_per_lap_l'], label);
    const html = h.ui.engineer(planStale, state, {sessionId: 'S1', context: other, draft: h.ui.working('one')});
    assert.match(html, /other car\/track/); assert.match(html, /data-confirm="fuel_per_lap_l"/);
    assert.match(html, /Not verified for this car\/track/); assert.doesNotMatch(html, /class="pr-ok"/);
    const card = h.ui.summary({...planStale, context: other}, state, null);
    assert.match(card, /Not verified for this car\/track/); assert.doesNotMatch(card, /value pr-ok/);
  }
  // Same car and track (Qualifying -> Race): nothing is flagged.
  assert.deepEqual([...h.ui.staleFields(state, SPA)], []);
  assert.deepEqual([...h.ui.staleFields(state, null)], []);
  // Explicit confirmation re-stamps just that value.
  h.setContext({track_name: 'Monza', car_name: 'Car A'});
  h.handlers.click({target: {dataset: {confirm: 'fuel_per_lap_l'}}});
  const confirmed = h.ui.read(h.store, 'one');
  assert.deepEqual([...h.ui.staleFields(confirmed, {track_name: 'Monza', car_name: 'Car A'})], ['duration_minutes']);
});

test('legacy plan-level context still marks its values and old data stays readable', () => {
  const ui = preraceUI(), store = fakeStorage({'stintara:prerace:v1:one': JSON.stringify({v: 1, mode: 'time',
    values: {duration_minutes: 60}, ve_capable: null, sources: {duration_minutes: 'manual'}, context: SPA})});
  const state = ui.read(store, 'one');
  assert.deepEqual({...state.stamps.duration_minutes}, SPA);
  assert.deepEqual([...ui.staleFields(state, {track_name: 'Imola', car_name: 'Car A'})], ['duration_minutes']);
});

test('hidden fields never block Calculate; their draft text survives for switching back', () => {
  const h = harness();
  const change = (t) => h.handlers.change({target: t});
  // Invalid duration, then Lap limit with valid inputs.
  h.type('duration_minutes', 'abc'); change({name: 'pr-mode', value: 'laps'});
  h.type('race_laps', '30'); h.type('lap_time_s', '120'); h.type('fuel_per_lap_l', '3');
  h.submit();
  let saved = h.ui.read(h.store, 'one');
  assert.equal(h.feedback.textContent, '');
  assert.equal(saved.mode, 'laps'); assert.equal(saved.values.race_laps, 30);
  assert.equal(saved.values.duration_minutes, undefined); assert.equal(saved.sources.duration_minutes, undefined);
  assert.equal(h.ui.working('one').text.duration_minutes, 'abc');              // kept for switching back
  // Switching back makes it active again: now it blocks and nothing is lost.
  change({name: 'pr-mode', value: 'time'}); h.submit();
  assert.match(h.feedback.textContent, /not a number/);
  assert.equal(h.ui.read(h.store, 'one').mode, 'laps');
  // Invalid VE consumption with VE switched to No.
  const g = harness();
  g.type('duration_minutes', '60'); g.type('lap_time_s', '120'); g.type('fuel_per_lap_l', '3');
  g.handlers.change({target: {id: 'pr-ve', value: 'yes'}}); g.type('ve_per_lap_percent', 'abc');
  g.handlers.change({target: {id: 'pr-ve', value: 'no'}});
  g.submit();
  saved = g.ui.read(g.store, 'one');
  assert.equal(g.feedback.textContent, ''); assert.equal(saved.ve_capable, false);
  assert.equal(saved.values.ve_per_lap_percent, undefined); assert.equal(saved.sources.ve_per_lap_percent, undefined);
  // An invalid value in an ACTIVE field still blocks and loses nothing.
  const k = harness(); k.type('duration_minutes', 'abc'); k.submit();
  assert.match(k.feedback.textContent, /not a number/); assert.equal(k.ui.working('one').text.duration_minutes, 'abc');
  // A hidden invalid draft leaves the saved value, origin and stamp of that field alone.
  const m = harness(); m.type('duration_minutes', '45'); m.submit();
  m.handlers.change({target: {name: 'pr-mode', value: 'laps'}}); m.type('duration_minutes', 'zzz'); m.type('race_laps', '20'); m.submit();
  saved = m.ui.read(m.store, 'one');
  assert.equal(saved.values.duration_minutes, 45); assert.equal(saved.sources.duration_minutes, 'manual');
  assert.deepEqual({...saved.stamps.duration_minutes}, SPA);
});

test('hidden saved values keep value, origin and stamp; adoption metadata survives postponed saves', () => {
  const h = harness();
  const ve = v => h.handlers.change({target: {id: 'pr-ve', value: v}});
  h.type('duration_minutes', '60'); h.type('lap_time_s', '120'); h.type('fuel_per_lap_l', '3');
  ve('yes'); h.type('ve_per_lap_percent', '2.5'); h.submit();
  // VE Yes -> No: the saved VE consumption stays (value, origin, stamp) but is not part of the query or stale flags.
  ve('no'); h.submit();
  let saved = h.ui.read(h.store, 'one');
  assert.equal(saved.ve_capable, false); assert.equal(saved.values.ve_per_lap_percent, 2.5);
  assert.equal(saved.sources.ve_per_lap_percent, 'manual'); assert.deepEqual({...saved.stamps.ve_per_lap_percent}, SPA);
  assert.equal(new URLSearchParams(h.ui.query(saved)).get('ve_per_lap_percent'), null);
  assert.doesNotMatch(new URLSearchParams(h.ui.query(saved)).get('sources'), /ve_per_lap_percent/);
  assert.deepEqual([...h.ui.staleFields(saved, {track_name: 'Monza', car_name: 'Car B'})].sort(), ['duration_minutes', 'fuel_per_lap_l', 'lap_time_s', 've_capable']);
  // ... and comes back when VE is switched on again.
  ve('yes'); h.submit();
  saved = h.ui.read(h.store, 'one');
  assert.equal(new URLSearchParams(h.ui.query(saved)).get('ve_per_lap_percent'), '2.5');
  assert.equal(saved.sources.ve_per_lap_percent, 'manual');
  // Use (confirmed duration) -> Lap limit -> Calculate -> Timed -> Calculate: origin and adoption context survive.
  const g = harness(SPA, 'S1');
  g.adopt('duration_minutes', '60');
  g.handlers.change({target: {name: 'pr-mode', value: 'laps'}}); g.type('race_laps', '20'); g.submit();
  g.setContext({track_name: 'Monza', car_name: 'Car B'});
  g.handlers.change({target: {name: 'pr-mode', value: 'time'}}); g.submit();
  saved = g.ui.read(g.store, 'one');
  assert.equal(saved.values.duration_minutes, 60); assert.equal(saved.sources.duration_minutes, 'confirmed');
  assert.deepEqual({...saved.stamps.duration_minutes}, SPA);
  assert.ok(g.ui.staleFields(saved, {track_name: 'Monza', car_name: 'Car B'}).includes('duration_minutes'));
});

test('state matrix: VE No -> Yes shows the kept value with origin and stale flag; Clear plan removes it with the draft', () => {
  const h = harness();
  const ve = v => h.handlers.change({target: {id: 'pr-ve', value: v}});
  h.type('duration_minutes', '60'); h.type('lap_time_s', '120'); h.type('fuel_per_lap_l', '3');
  ve('yes'); h.type('ve_per_lap_percent', '2.5'); h.submit(); ve('no'); h.submit(); ve('yes');
  const other = {track_name: 'Monza', car_name: 'Car B'};
  const state = h.ui.read(h.store, 'one');
  assert.deepEqual([...h.ui.staleFields({...state, ve_capable: true}, other)].includes('ve_per_lap_percent'), true);   // still unverified
  const html = h.ui.engineer(respOf('S1', {plan: planOf()}), state, {sessionId: 'S1', context: other, draft: h.ui.working('one')});
  assert.match(html, /id="pr-ve_per_lap_percent"[^>]*value="2.5"/); assert.match(html, /<option value="yes" selected>/);
  assert.match(html, /manual<\/small> <small class="pr-bad">· other car\/track/);
  // A hidden invalid draft plus a saved VE value: Clear plan wipes values, origins, stamps and the draft.
  h.type('race_laps', 'zzz'); h.handlers.click({target: {id: 'pr-clear', dataset: {}}});
  const cleared = h.ui.read(h.store, 'one');
  assert.deepEqual({...cleared.values}, {}); assert.deepEqual({...cleared.sources}, {}); assert.deepEqual({...cleared.stamps}, {});
  assert.deepEqual({...h.ui.working('one').text}, {});
});

test('state matrix: manual value survives Use of another field; Still valid confirms only the chosen value', () => {
  const h = harness();
  h.type('fuel_per_lap_l', '3'); h.type('duration_minutes', '60'); h.submit();
  h.setContext({track_name: 'Monza', car_name: 'Car B'});
  h.adopt('lap_time_s', '90'); h.submit();
  let saved = h.ui.read(h.store, 'one');
  assert.equal(saved.sources.fuel_per_lap_l, 'manual'); assert.equal(saved.values.fuel_per_lap_l, 3);
  h.handlers.click({target: {dataset: {confirm: 'fuel_per_lap_l'}}});
  saved = h.ui.read(h.store, 'one');
  assert.deepEqual([...h.ui.staleFields(saved, {track_name: 'Monza', car_name: 'Car B'})], ['duration_minutes']);
});

test('one activity definition: form uses the draft, query and Driver Live the saved state (full matrix)', () => {
  const ui = preraceUI();
  const OTHER = {track_name: 'Monza', car_name: 'Car B'};
  const stamps = Object.fromEntries(ui.FIELDS.concat('ve_capable').map(f => [f, SPA]));
  const values = {duration_minutes: 60, race_laps: 20, lap_time_s: 120, fuel_per_lap_l: 3, ve_per_lap_percent: 2.5, tank_capacity_l: 100, reserve_laps: 1};
  for (const savedMode of ['time', 'laps']) for (const savedVe of [true, false, null]) {
    const state = {v: 1, mode: savedMode, values, sources: {}, stamps, ve_capable: savedVe};
    for (const draft of [undefined, {text: {}, adopted: {}}, {text: {}, adopted: {}, mode: 'time'}, {text: {}, adopted: {}, mode: 'laps'},
      {text: {}, adopted: {}, ve: 'yes'}, {text: {}, adopted: {}, ve: 'no'}, {text: {}, adopted: {}, ve: 'unknown', mode: 'laps'}]) {
      const mode = draft?.mode ?? savedMode, ve = draft && 've' in draft ? draft.ve === 'yes' : savedVe === true;
      const active = ui.activeFields(state, draft), label = JSON.stringify({savedMode, savedVe, draft});
      assert.equal(active.has('race_laps'), mode === 'laps', label); assert.equal(active.has('duration_minutes'), mode !== 'laps', label);
      assert.equal(active.has('ve_per_lap_percent'), ve, label);
      // Warnings follow exactly the active (visible) fields of the same state.
      const stale = [...ui.staleFields(state, OTHER, draft)];
      assert.deepEqual(stale.filter(f => !active.has(f)), [], label);
      for (const f of active) if (f in values) assert.ok(stale.includes(f), `${f} ${label}`);
      // Rendered form: a field is shown iff active, and a shown saved value carries the warning.
      const html = ui.engineer(respOf('S1', {plan: planOf()}), state, {sessionId: 'S1', context: OTHER, draft: draft ? {...draft} : ui.working('none')});
      for (const f of ['duration_minutes', 'race_laps', 've_per_lap_percent'])
        assert.equal(html.includes(`id="pr-${f}"`), active.has(f), `${f} ${label}`);
      if (active.has('ve_per_lap_percent')) assert.match(html, /id="pr-ve_per_lap_percent"/);
    }
    // The calculation query sees only the saved state, never a draft.
    const q = new URLSearchParams(ui.query(state));
    assert.equal(q.get('race_laps') !== null, savedMode === 'laps'); assert.equal(q.get('duration_minutes') !== null, savedMode !== 'laps');
    assert.equal(q.get('ve_per_lap_percent') !== null, savedVe === true);
    assert.doesNotMatch(q.get('sources'), savedVe === true ? /^$/ : /ve_per_lap_percent/);
  }
});

test('Codex repro: restored VE value is flagged immediately after switching to Yes without Calculate', () => {
  const h = harness();
  const ve = v => h.handlers.change({target: {id: 'pr-ve', value: v}});
  h.type('duration_minutes', '60'); h.type('lap_time_s', '120'); h.type('fuel_per_lap_l', '3');
  ve('yes'); h.type('ve_per_lap_percent', '2.5'); h.submit();            // saved for Spa / Car A
  const other = {track_name: 'Monza', car_name: 'Car B'};
  h.setContext(other); ve('no'); h.submit(); ve('yes');                    // no Calculate after switching back
  let html = h.ui.engineer(respOf('S1', {plan: planOf()}), h.ui.read(h.store, 'one'), {sessionId: 'S1', context: other, draft: h.ui.working('one')});
  assert.match(html, /id="pr-ve_per_lap_percent"[^>]*value="2.5"/);
  assert.match(html, /for="pr-ve_per_lap_percent">[^<]*<small class="muted">· manual<\/small> <small class="pr-bad">· other car\/track<\/small>/);
  assert.match(html, /data-confirm="ve_per_lap_percent"/);
  // Same for the race-length mode: switching back exposes the kept value with its warning, before any Calculate.
  h.handlers.change({target: {name: 'pr-mode', value: 'laps'}}); h.type('race_laps', '20'); h.submit();
  h.handlers.change({target: {name: 'pr-mode', value: 'time'}});
  html = h.ui.engineer(respOf('S1', {plan: planOf()}), h.ui.read(h.store, 'one'), {sessionId: 'S1', context: other, draft: h.ui.working('one')});
  assert.match(html, /data-confirm="duration_minutes"/);
  // Driver Live (saved state only, no draft): hidden VE value is neither shown as stale nor queried.
  const saved = h.ui.read(h.store, 'one');
  assert.deepEqual([...h.ui.staleFields(saved, other)].includes('ve_per_lap_percent'), saved.ve_capable === true);
});

test('Use ignores a suggestion that belongs to another session than the one viewed', () => {
  const h = harness(SPA, 'SESSION-A');
  h.adopt('fuel_per_lap_l', '2.5', 'SESSION-B');
  assert.equal(h.ui.working('one').text.fuel_per_lap_l, undefined);
  assert.equal(h.counts().refreshed, 1);                                       // reloads instead of adopting
  h.adopt('fuel_per_lap_l', '2.5', 'SESSION-A');
  assert.equal(h.ui.working('one').text.fuel_per_lap_l, '2.5');
});

test('adopting race rules switches the mode in the draft and VE adoption keeps other inputs', () => {
  const h = harness();
  h.type('fuel_per_lap_l', '3');
  h.adopt('race_laps', '30');
  assert.equal(h.ui.working('one').mode, 'laps');
  h.handlers.click({target: {dataset: {adoptVe: 'true', session: 'S1'}}});
  assert.equal(h.ui.working('one').ve, 'yes'); assert.equal(h.ui.working('one').text.fuel_per_lap_l, '3');
  h.submit();
  const saved = h.ui.read(h.store, 'one');
  assert.equal(saved.mode, 'laps'); assert.equal(saved.values.race_laps, 30); assert.equal(saved.sources.race_laps, 'confirmed');
  assert.equal(saved.ve_capable, true); assert.equal(saved.sources.ve_capable, 'observed');
  h.handlers.click({target: {id: 'pr-clear', dataset: {}}});
  assert.deepEqual({...h.ui.read(h.store, 'one').values}, {});
  assert.deepEqual({...h.ui.working('one').text}, {});
});

test('driver live shows the race prep summary and keeps rendering when the plan endpoint fails', async () => {
  for (const planOk of [true, false]) {
    const root = {innerHTML: '', textContent: '', className: ''};
    const live = {live: true, driver: {display_name: 'Synthetic'}, session: {id: 's1', track_name: 'Spa', session_type: 'Qualify', weather: {}},
      participants: [{participant_id: 'p1', is_stintara_driver: true, position: 1}], focus: null, strategy: null};
    const prerace = {driver: {slug: 'synthetic'}, plan: planOf(), evidence: null, context: null};
    let done;
    const script = readFileSync(path.join(__dirname, '../server/static/live.html'), 'utf8').match(/<script>([\s\S]*?)<\/script>/)[1]
      .replace('__WEATHER_UI__', weatherScript()).replace('/*__PRERACE_UI__*/', readFileSync(path.join(__dirname, '../server/static/prerace.js'), 'utf8'))
      .replace('__DRIVER_SLUG__', '"synthetic"');
    const wait = new Promise(resolve => { done = resolve; });
    const storage = fakeStorage({'stintara:prerace:v1:synthetic': JSON.stringify({v: 1, mode: 'time', values: {duration_minutes: 60}, sources: {duration_minutes: 'manual'}, ve_capable: false})});
    vm.runInNewContext(script, {document: {querySelector: () => root, activeElement: null}, localStorage: storage, URL, URLSearchParams, Date,
      fetch: async url => url.includes('/prerace') ? {ok: planOk, status: planOk ? 200 : 500, json: async () => prerace} : {ok: true, json: async () => live},
      setTimeout: done});
    await wait;
    assert.match(root.innerHTML, /Standings/);
    if (planOk) { assert.match(root.innerHTML, /Race prep/); assert.match(root.innerHTML, /99\.0 L/); assert.match(root.innerHTML, /\/sessions\/s1\/live\?focus=p1#prerace/); }
    else assert.doesNotMatch(root.innerHTML, /Race prep/);
  }
});

// --- Start/finish marker (#71): drawn only from a valid server marker; AUTO/ORIGINAL, stored sessions, label clearance ---
const sfLineOf = html => { const m = html.match(/<line class="trk-sf" x1="(-?[\d.]+)" y1="(-?[\d.]+)" x2="(-?[\d.]+)" y2="(-?[\d.]+)"/);
  return m ? {centre: [(+m[1] + +m[3]) / 2, (+m[2] + +m[4]) / 2], from: [+m[1], +m[2]], to: [+m[3], +m[4]]} : null; };
const sfMarker = ring => ({point: ring[0], direction: [0, 1], arc_m: 24.5, basis: 'lap_distance'});
function sfPanel(field, over = {}, mode = 'original', extra = {}) {
  const track = v2Track(field, {...extra});
  track.geometry = {...track.geometry, start_finish_marker: sfMarker(ellipse(250, 600, 0, 40)), ...over};
  return helpersWith().trackMapPanel({track_map: track, participants: field, session: {track_name: 'T'}}, field[1].id, mode);
}

test('trackmap #71: the start/finish line is labelled, sits at the server point and follows AUTO/ORIGINAL', () => {
  const field = v2Field([1, 2, 3]), ring = ellipse(250, 600, 0, 40);
  const original = sfPanel(field, {}, 'original');
  assert.match(original, /Start\/Ziel \(aus Rundenabstand\)/);
  assert.match(original, /class="trk-sf-dash"/);
  const line = sfLineOf(original);
  assert.deepEqual(line.centre.map(v => +v.toFixed(1)), [+ring[0][0].toFixed(1), +(-ring[0][1]).toFixed(1)]);   // ORIGINAL: identity (x, -z)
  const auto = sfPanel(field, {}, 'auto'), autoLine = sfLineOf(auto), base = baseVertices(auto);
  assert.ok(base.some(b => Math.hypot(b[0] - autoLine.centre[0], b[1] - autoLine.centre[1]) < 40), 'AUTO line stays on the rotated centerline');
  // The line is longer than a sector tick: it is recognisably not one.
  const tick = (html) => { const m = html.match(/<line class="trk-sector" x1="(-?[\d.]+)" y1="(-?[\d.]+)" x2="(-?[\d.]+)" y2="(-?[\d.]+)"/); return Math.hypot(+m[1] - +m[3], +m[2] - +m[4]); };
  assert.ok(Math.hypot(line.from[0] - line.to[0], line.from[1] - line.to[1]) > tick(original));
});

test('trackmap #71: missing, invalid, learning or non-lap-distance markers draw no start/finish line', () => {
  const field = v2Field([1, 2, 3]), ring = ellipse(250, 600, 0, 40), good = sfMarker(ring);
  const drawn = over => /trk-sf"/.test(sfPanel(field, over));
  assert.equal(drawn({}), true);
  for (const bad of [null, undefined, [], 'x', {...good, basis: 'guess'}, {...good, basis: undefined}, {...good, point: [NaN, 0]}, {...good, point: [1]},
    {...good, direction: [0, 0]}, {...good, direction: [5, 5]}, {...good, arc_m: 0}, {...good, arc_m: -3}, {...good, arc_m: null}, {...good, arc_m: Infinity}])
    assert.equal(drawn({start_finish_marker: bad}), false, JSON.stringify(bad));
  assert.equal(drawn({complete: false, closed: false, state: 'learning'}), false);
  assert.equal(drawn({closed: false}), false);
  const none = sfPanel(field, {start_finish_marker: null});
  assert.doesNotMatch(none, /Rundenabstand/);       // no label either
});

test('trackmap #71: a stored (static-only) session draws the line without vehicles; a new session carries nothing over', () => {
  const field = v2Field([1, 2, 3]);
  const stored = sfPanel(field, {}, 'original', {static_only: true, vehicles: [], vehicles_fresh: false, vehicles_age_s: null});
  assert.match(stored, /trk-sf"/); assert.match(stored, /STORED TRACK/); assert.equal(circlesOf(stored).length, 0);
  const next = helpersWith().trackMapPanel({track_map: {geometry: {state: 'unknown', complete: false, closed: false, points: []}, vehicles: [], vehicles_fresh: false},
    participants: v2Field([1, 2]), session: {track_name: 'Other'}}, syntheticId(1), 'auto');
  assert.doesNotMatch(next, /trk-sf|Rundenabstand/);
});

test('trackmap #71: labels keep clear of the start/finish line and the sector ticks', () => {
  const h = helpersWith();
  const obstacle = {x0: 101, x1: 220, y0: 40, y1: 160};   // everything right of the focus is taken
  const items = [{key: 0, role: 'focus', at: [100, 100], r: 8, text: 'P12'}];
  const placed = h.layoutTrackLabels(items, 14, [{key: 0, at: [100, 100], r: 6}], [obstacle])[0];
  assert.ok(!(placed.x0 < obstacle.x1 && obstacle.x0 < placed.x1 && placed.y0 < obstacle.y1 && obstacle.y0 < placed.y1), 'label does not cover the line');
  // With the real panel: neither the focus label box nor the line centre is covered when vehicles sit on the line.
  const field = v2Field([1, 2, 3]), ring = ellipse(250, 600, 0, 40);
  const html = sfPanel(field, {}, 'original', {vehicles: field.map((p, i) => ({participant_id: p.id, x: ring[i][0], z: ring[i][1], in_pits: false, position: p.position, name: p.display_name}))});
  const line = sfLineOf(html), texts = [...html.matchAll(/<text class="trk-label (\w+)" x="(-?[\d.]+)" y="(-?[\d.]+)" text-anchor="(\w+)" font-size="([\d.]+)">([^<]*)</g)];
  assert.ok(texts.length >= 1);
  for (const [, , x, y, anchor, size, label] of texts) {
    const em = +size, width = (label.length * 0.6 + 0.6) * em, x0 = anchor === 'start' ? +x : anchor === 'end' ? +x - width : +x - width / 2;
    const inside = line.centre[0] >= x0 && line.centre[0] <= x0 + width && line.centre[1] >= +y - em && line.centre[1] <= +y + 0.3 * em;
    assert.equal(inside, false, `label ${label} covers the start/finish line`);
  }
});

// --- #72 Strategy UX: state explanations come only from the API status, the resource states and known session facts ---
test('strategy hints name the waiting resource and what to check, per real state', () => {
  const h = helpers();
  const d = strategyDemo(); d.status = 'collecting_or_stale'; d.provider_pit_settings = null; d.at_pit = [];
  Object.assign(d.resources[0], {state: 'collecting', available: false, sample_count: 2, consumption_per_lap: null, range_laps: null});
  Object.assign(d.resources[1], {state: 'stale', available: false, fresh: false, range_laps: null});
  const html = h.strategyWidget(d);
  assert.match(html, /Waiting for: Fuel is collecting laps \(2\/3 valid\); VE has no fresh telemetry\./);
  assert.match(html, /A valid lap is a full lap without a pit stop\./);
  assert.match(html, /Check that the agent is connected and the car is live\./);
  Object.assign(d.resources[0], {state: 'ready', available: true, fresh: true});
  Object.assign(d.resources[1], {state: 'no_current_value', current: null, fresh: true});
  const unknown = h.strategyWidget(d);
  assert.match(unknown, /Waiting for: VE has no valid current value\./);
  assert.doesNotMatch(unknown, /collecting laps|A valid lap is/);          // nothing is explained that is not the case
  assert.doesNotMatch(unknown, /NaN|undefined|null/);
});

test('inactive strategy explains why from known session facts and never guesses', () => {
  const h = helpers(), d = strategyDemo(); d.status = 'inactive'; d.provider_pit_settings = null;
  assert.match(h.strategyWidget(d, {live: false, sessionType: 'Race'}), /session is not live: stored data only/);
  const practice = h.strategyWidget(d, {live: true, sessionType: 'Qualifying'});
  assert.match(practice, /Qualifying session: the next-stop plan runs only in a live Race\. For the start load use the Pre-Race planner/);
  assert.match(h.strategyWidget(d, {live: true, sessionType: 'Race', finishStatus: 1}), /finished or is out/);
  assert.match(h.strategyWidget(d, {live: true, sessionType: 'Race', finishStatus: 0}), /No fresh scoring for the focused car yet/);
  assert.match(h.strategyWidget(d), /No fresh scoring for the focused car yet/);           // no context: the generic remaining cause
  assert.doesNotMatch(h.strategyWidget(d, {live: true, sessionType: '<img onerror=x>'}), /<img/);
});

test('capability, finish and stop states carry one plain sentence; unknown statuses carry none', () => {
  const h = helpers(), d = strategyDemo(); d.provider_pit_settings = null;
  d.status = 'capability_unknown'; assert.match(h.strategyWidget(d), /not reported yet whether this car uses Virtual Energy\. No stop is planned until it does/);
  d.status = 'finish_unknown'; assert.match(h.strategyWidget(d), /confirmed lap limit, or the session end time plus at least 3 clean laps/);
  d.status = 'stop_required'; d.plan_source = 'auto'; assert.match(h.strategyWidget(d), /stop no later than the latest resource-safe stop lap/);
  d.status = 'no_stop_required'; assert.match(h.strategyWidget(d), /estimated pace the modeled finish and reserve are covered/);
  d.status = 'something_new'; const other = h.strategyWidget(d);
  assert.match(other, /Resource strategy unavailable/); assert.doesNotMatch(other, /strategy-why/);
});

test('resource cards label now, per lap and range; the legend separates in-race from pre-race and stays provider-aware', () => {
  const h = helpers(), d = strategyDemo(), html = h.strategyWidget(d);
  assert.match(html, /63\.0%<\/strong> <small class="muted">now<\/small> · 10\.2%\/lap/);
  assert.match(html, /range 6\.2 laps/);
  assert.match(html, /id="strategy-help"[^>]*>[\s\S]*How to read this panel/);
  for (const text of ['median of the last 5 valid laps', 'at least 3 are needed', 'LIMIT', 'Latest resource-safe stop', 'LMU PIT SETTINGS',
    'Expected added', 'information only', 'Collecting', 'Stale', 'UNKNOWN', 'Not the pre-race plan', 'Pre-Race planner']) assert.ok(html.includes(text), text);
  const unavailable = structuredClone(d); unavailable.resources[1] = {...unavailable.resources[1], available: false, range_laps: null};
  assert.match(h.strategyWidget(unavailable), /range —/);
  // fuel-only LMU car: no VE wording in the legend; another provider: no LMU pit-settings wording.
  const fuelOnly = strategyDemo(); fuelOnly.resources = fuelOnly.resources.slice(0, 1); fuelOnly.provider_pit_settings = {provider: 'lmu', energy_kind: 'NONE', fuel_target_l: 42, expected_fuel_added_l: 20};
  assert.doesNotMatch(h.strategyWidget(fuelOnly), /Virtual Energy|VE/);
  const other = strategyDemo(); other.simulator_provider = 'synthetic-provider'; other.provider_pit_settings = null;
  assert.doesNotMatch(h.strategyWidget(other), /LMU PIT SETTINGS/);
});

test('the Strategy refresh passes session facts to the widget and keeps the legend open across refreshes', () => {
  const source = spectatorScript();
  assert.match(source, /strategyWidget\(data,\{live:latestData\?\.live,sessionType:latestData\?\.session\?\.session_type,finishStatus:own\?\.finish_status\}\)/);
  assert.match(source, /helpOpen=document\.querySelector\('#strategy-help'\)\?\.open/);
  assert.match(source, /helpDetails\.open=helpOpen/);
});

test('Fuel collecting progress comes from the estimate diagnostics, like the real API response (review of #83)', () => {
  const h = helpers(), d = strategyDemo(); d.status = 'collecting_or_stale'; d.provider_pit_settings = null; d.at_pit = [];
  d.diagnostics = {fuel: {estimate: {status: 'collecting', consumption_l_per_lap: null, sample_count: 0, available_sample_count: 2, minimum_samples: 3, window_size: 5}, samples: [], current: {fuel_l: 70, capacity_l: 100, fresh: true}, provider: {}},
    energy_history_samples: 0, energy: {sample_count: 3, minimum_samples: 3}};
  Object.assign(d.resources[0], {state: 'collecting', available: false, sample_count: 0, consumption_per_lap: null, range_laps: null});   // as lmu_resources copies the zero count
  const html = h.strategyWidget(d);
  assert.match(html, /Waiting for: Fuel is collecting laps \(2\/3 valid\)/);
  assert.match(html, /Collecting laps · 2\/3 valid/);
  assert.doesNotMatch(html, /\(0\/3 valid\)/);
  delete d.diagnostics.fuel;   // diagnostics missing: fall back to the resource count, never NaN/undefined
  assert.match(h.strategyWidget(d), /Fuel is collecting laps \(0\/3 valid\)/); assert.doesNotMatch(h.strategyWidget(d), /NaN|undefined/);
});

test('stop_required does not claim a range shortfall for a manually planned stop (review of #83)', () => {
  const h = helpers(), d = strategyDemo(); d.provider_pit_settings = null; d.status = 'stop_required';
  d.plan_source = 'manual'; d.planned_stop_lap = 20; d.effective_range_laps = 50;
  const manual = h.strategyWidget(d);
  assert.match(manual, /A stop is planned \(see Plan\)/); assert.doesNotMatch(manual, /range ends before the finish/);
  d.plan_source = 'auto';
  assert.match(h.strategyWidget(d), /The range ends before the finish: stop no later than the latest resource-safe stop lap/);
});

// #70: verified Stintara drivers on live session cards. The data comes only from `verified_drivers`.
const liveItem = (over={}) => ({id:'01938a7e-0000-7000-8000-000000000001', track_name:'Synthetic Ring', session_type:'Race',
  simulator_provider:'lmu', started_at:'2026-12-06T10:00:00Z', participant_count:24, verified_drivers:[], ...over});
const liveCards = async items => (await render('index.html', url => url.includes('recent-results') ? {items:[]} : items)).innerHTML;
const chipLinks = html => [...html.matchAll(/<a class="chip" href="([^"]*)"/g)].map(m => m[1]);

test('live card: no verified driver means no chip and never a participant name', async () => {
  for (const verified_drivers of [[], undefined, null, 'x', [{}], [{slug:''}], [{slug:'..', display_name:'Dots'}]]) {
    const html = await liveCards([liveItem({verified_drivers})]);
    assert.doesNotMatch(html, /class="chip|class="drivers/, JSON.stringify(verified_drivers));
    assert.match(html, /Synthetic Ring/);
  }
});

test('live card: one, two and three verified drivers link to Driver Live, two chips then +N', async () => {
  const d = n => ({slug:`driver-${n}`, display_name:`Driver ${n}`});
  const one = await liveCards([liveItem({verified_drivers:[d(1)]})]);
  assert.deepEqual(chipLinks(one), ['/drivers/driver-1/live']);
  assert.match(one, /Driver 1<\/a>/);
  const two = await liveCards([liveItem({verified_drivers:[d(1), d(2)]})]);
  assert.deepEqual(chipLinks(two), ['/drivers/driver-1/live', '/drivers/driver-2/live']);
  assert.doesNotMatch(two, /chip more/);
  const three = await liveCards([liveItem({verified_drivers:[d(1), d(2), d(3)]})]);
  assert.deepEqual(chipLinks(three), ['/drivers/driver-1/live', '/drivers/driver-2/live']);
  assert.match(three, /<span class="chip more" title="Driver 3">\+1<\/span>/);
});

test('live card: driver names are escaped and slugs are URL-encoded inside the attribute', async () => {
  const html = await liveCards([liveItem({verified_drivers:[
    {slug:'a b/"><img src=x onerror=alert(1)>', display_name:'<script>alert(1)</script>'},
    {slug:'x?y=1&z#f', display_name:'" onmouseover="alert(1)'},
    {slug:'c', display_name:'c'}, {slug:'d', display_name:'<b>hidden</b>'}]})]);
  assert.doesNotMatch(html, /<script>|<img|<b>|onmouseover="alert/);
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  const links = chipLinks(html);
  assert.equal(links[0], '/drivers/a%20b%2F%22%3E%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E/live');
  assert.equal(links[1], '/drivers/x%3Fy%3D1%26z%23f/live');
  assert.match(html, /title="c, &lt;b&gt;hidden&lt;\/b&gt;">\+2/);
});

test('live card: type and track stay prominent, the session id is shortened, separate splits stay separate', async () => {
  const html = await liveCards([
    liveItem({id:'01938a7e-aaaa-7000-8000-000000000001', verified_drivers:[{slug:'one', display_name:'One'}]}),
    liveItem({id:'01938a7e-bbbb-7000-8000-000000000002', verified_drivers:[{slug:'two', display_name:'Two'}]})]);
  assert.match(html, /<span class="stype">Race<\/span>/);
  assert.match(html, /Session 01938a7e…/);
  const [first, second] = html.split('live-card').slice(1);
  assert.match(first, /\/drivers\/one\/live/); assert.doesNotMatch(first, /\/drivers\/two\/live/);
  assert.match(second, /\/drivers\/two\/live/); assert.doesNotMatch(second, /\/drivers\/one\/live/);
  assert.match(first, /\/sessions\/01938a7e-aaaa-7000-8000-000000000001\/live/);
});

test('live card: a malformed driver entry is skipped alone and never breaks other chips or cards', async () => {
  const good = {slug:'good', display_name:'Good Driver'};
  const html = await liveCards([
    liveItem({id:'card-1', verified_drivers:[{slug:'lone-\uD800', display_name:'Surrogate'}, {slug:'obj', display_name:{toString:null}},
      {slug:42, display_name:'Number'}, {slug:'nil', display_name:null}, good]}),
    liveItem({id:'card-2', track_name:'Second Track', verified_drivers:[good]})]);
  assert.deepEqual(chipLinks(html), ['/drivers/good/live', '/drivers/good/live']);
  assert.match(html, /Second Track/);
  assert.doesNotMatch(html, /Surrogate|Number|Live session unavailable/);
  // A card that cannot be rendered at all is replaced on its own; the other cards stay.
  const broken = await liveCards([{id:{toString:null}}, liveItem({track_name:'Still Here'})]);
  assert.match(broken, /Live session unavailable/);
  assert.match(broken, /Still Here/);
});

test('Driver Live names a lap without a valid time instead of inventing one (#101)', async () => {
  const base = {live:true, driver:{display_name:'Driver'}, session:{track_name:'Track',session_type:'Race'},
    participants:[{is_stintara_driver:true, total_laps:5}]};
  const focus = extra => ({participant_id:'p', completed_laps:5, last_lap_number:5, last_lap_time:null, last_lap:null, ...extra});
  const invalid = await render('live.html', {...base, focus:focus({last_lap_status:'invalid'})});
  assert.match(invalid.innerHTML, /L5 · no valid time/);
  const unknown = await render('live.html', {...base, focus:focus({last_lap_status:'unknown'})});
  assert.doesNotMatch(unknown.innerHTML, /no valid time|NaN|-0:01/);
  const valid = await render('live.html', {...base, focus:focus({last_lap_status:'valid', last_lap_time:91.234})});
  assert.doesNotMatch(valid.innerHTML, /no valid time/);
});

test('sectors of a lap without a valid time are marked and never shown as a timed lap (#101)', async () => {
  for (const [status, note] of [['invalid', 'no valid time'], ['unknown', 'lap time unknown'], ['valid', null]]) {
    const field=syntheticField(1);
    Object.assign(field[0],{sector_lap_number:7,sector_lap_status:status,sector1:30.5,sector2:31.25,sector3:29});
    const page=await sessionHarness({...sessionData(field),session:{session_type:'Race'}},`?focus=${field[0].id}`);
    const html=page.root.innerHTML;
    assert.ok(html.includes(`checkpoint lap 7${note ? ' · ' + note : ''}</p>`), status);
    assert.equal(/<span title="Lap 7 · [^"]*">\*<\/span>/.test(html), note !== null, status);
  }
});
