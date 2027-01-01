// Messages of record-only circles on the Notifications page (pure Node, zero dependencies).
//   node tests/sol-frontend/record-messages.test.mjs
//
// Loads the REAL pages/notifications.js and pages/records.js in a vm sandbox with made-up
// messages, as the Sol API returns them. Not covered here: layout and real clicks.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(join(HERE, '..', '..', 'frontend', 'sol', 'app', p), 'utf8');
let pass = 0, fail = 0;
const ok = (cond, msg) => { if (cond) pass++; else { fail++; console.log('  ✗ FAIL:', msg); } };

const TYPES = ['RECORD_SCHEDULE_PROPOSED', 'RECORD_ANSWER_REMINDER', 'RECORD_MARKED_SILENT', 'RECORD_SCHEDULE_AGREED',
  'RECORD_PAYMENT_DUE', 'RECORD_PAYMENT_MISSED', 'RECORD_PAYMENT_RECORDED', 'RECORD_PAYMENT_DISPUTED'];
const INFO = ['RECORD_SCHEDULE_AGREED', 'RECORD_PAYMENT_DUE'];   // nothing to answer
const ONE = '11111111-1111-4111-8111-111111111111', TWO = '22222222-2222-4222-8222-222222222222';
const note = (type, over = {}) => ({ id: '33333333-3333-4333-8333-333333333333', type, title: 'A title', body: 'Some words.', read_at: null,
  related_group_id: TWO, related_payment_id: null, created_at: '2027-01-01T15:00:00Z', ...over });

const helper = (name) => read('core/api.js').match(new RegExp('^function ' + name.replace('$', '\\$') + '\\(.*$', 'm'))[0];
const went = [], box = { console, document: { getElementById: () => null, querySelector: () => null } };
box.window = box;
vm.createContext(box);
Object.assign(box, { SOL_FEATURES: { record_only: true }, nav: (p) => went.push(p), showGroup: (g) => went.push('group:' + g), _aborted: () => false });
box.featureOn = (n) => !!box.SOL_FEATURES[n];
vm.runInContext([helper('esc'), helper('fmt$'), read('pages/records.js'), read('pages/notifications.js')].join('\n'), box);
const run = (expr) => vm.runInContext(expr, box);
const norm = (n) => { box.__n = n; return run('normalizeNotification(__n)'); };
const press = (html) => run(html.match(/onclick="(notifGo\([^"]*\))"/)[1]);

for (const type of TYPES) {
  const n = norm(note(type));
  ok(n.catKey === 'CIRCLES' && n.action && n.action.label === 'Open circle' && n.action.gid === TWO, type + ' is a circle update that names its circle');
  ok(n.needsAttention === !INFO.includes(type), type + ' asks for attention only when there is something to do');
  box.__c = n;
  run(`_recGroupId = '${ONE}'`);
  went.length = 0;
  press(run('notifCard(__c)'));
  ok(went.join() === 'records' && run('_recGroupId') === TWO, type + ' opens the Records page on that circle');
}
ok(norm(note(TYPES[0], { read_at: '2027-01-01T16:00:00Z' })).needsAttention === false, 'a read message no longer asks for attention');

// A payload cannot choose where a button goes.
const odd = norm(note(TYPES[0], { related_group_id: "x');alert(1);('", title: '<img src=x>' }));
ok(odd.action.gid === null, 'an id that is not one is dropped');
box.__c = odd;
ok(!run('notifCard(__c)').includes('<img') && !run('notifCard(__c)').includes('alert'), 'titles are escaped and a bad id never reaches the button');
run(`_recGroupId = '${ONE}'`);
press(run('notifCard(__c)'));
ok(run('_recGroupId') === ONE, 'without a circle the page keeps the one it shows');

// Records switched off: the words show, with no button to a page that is not there.
box.SOL_FEATURES.record_only = false;
ok(TYPES.every(t => norm(note(t)).action === null && norm(note(t)).body === 'Some words.'), 'records off: no button');

// The other messages are as before.
went.length = 0;
box.__c = norm(note('CIRCLE_FULL'));
press(run('notifCard(__c)'));
box.__c = norm(note('PAYMENT_FAILURE'));
press(run('notifCard(__c)'));
ok(went.join() === `group:${TWO},payments`, 'bank circle messages still open the circle and Payments');
const other = norm(note('SOMETHING_NEW'));
ok(other.catLabel === 'Update' && other.action === null, 'an unknown type stays a plain update');

console.log(`\n${fail ? '✗' : '✓'} record messages: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
