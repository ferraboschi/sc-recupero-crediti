// node --test frontend/tests/
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  addDays, composeFollowUp, inDays, isHoliday, localDay, mondayOf, nextWorkday, previousContact, proposeStep, shortNumbers,
} from '../src/utils/steps.js'

const today = '2026-12-23'
const inv = (id, due, amount, extra = {}) => ({
  id, invoice_number: `${id}/2026`, due_date: due, issue_date: '2026-06-30', due_date_source: 'real', amount_due: amount, history: [], ...extra,
})
const contact = (date, n = 1, channel = 'whatsapp_link') => ({ action_type: n > 1 ? 'second_contact' : 'first_contact', date, channel, n })
const old = [inv(612, '2026-07-31', 3850), inv(634, '2026-07-31', 420.5), inv(655, '2026-07-31', 118.4)]
const others = [inv(742, '2026-08-31', 1240), inv(803, '2026-09-30', 1310.8)]
const soon = [inv(1290, '2026-12-31', 1430), inv(1312, '2026-12-31', 1720.6), inv(1355, '2027-01-31', 1060)]

test('date: festivi, fine settimana, cambio dell\'ora', () => {
  assert.equal(nextWorkday('2026-12-25'), '2026-12-28')
  assert.equal(nextWorkday('2027-01-01'), '2027-01-04')
  assert.ok(isHoliday('2027-03-29')) // lunedì dell'Angelo
  assert.ok(isHoliday('2026-04-06'))
  assert.equal(addDays('2027-03-27', 2), '2027-03-29')
  assert.equal(mondayOf('2026-12-27'), '2026-12-21')
  assert.equal(inDays(-1), 'in ritardo di 1 giorno')
  assert.equal(localDay('2026-12-23'), '2026-12-23')
})

test('proposta: 7 giorni dopo il primo, 14 e avvocato dal secondo', () => {
  const a = proposeStep(old, 'whatsapp', today)
  assert.deepEqual([a.type, a.date, a.labels.sollecito], ['sollecito', '2026-12-30', 'Secondo sollecito'])
  const b = proposeStep(old.map((i) => ({ ...i, history: [contact('2026-12-10T10:00:00')] })), 'whatsapp', today)
  assert.deepEqual([b.type, b.date, b.labels.sollecito], ['avvocato', '2027-01-07', 'Terzo sollecito'])
  assert.equal(proposeStep(old, 'promemoria', today).labels.sollecito, 'Primo sollecito')
  assert.equal(proposeStep([{ ...old[2], history: [contact('2026-12-10T10:00:00')] }], 'email', today).type, 'sollecito')
})

test('messaggio: le scelte in primo piano, le altre a margine', () => {
  const t = composeFollowUp({ name: 'Trattoria Prova srl', selected: old, others, upcoming: soon, today })
  assert.match(t, /^Buongiorno, Trattoria Prova srl\.\n\nQueste 3 fatture sono scadute e non risultano pagate:\n- 612\/2026, scaduta il 31\/07\/2026 \(145 giorni\): 3\.850,00 €/)
  assert.match(t, /Totale da saldare: 4\.388,90 €/)
  assert.match(t, /sono scadute anche altre 2 fatture, per 2\.550,80 €\./)
  assert.match(t, /- 2 fatture tra 8 giorni \(31\/12\/2026\): 3\.150,60 €\n- 1 fattura tra 39 giorni \(31\/01\/2027\): 1\.060,00 €/)
  assert.ok(!t.includes('742/2026'))
  assert.match(composeFollowUp({ name: 'X', selected: old, others, upcoming: soon, detail: true, today }), /- 742\/2026, scaduta il 31\/08\/2026: 1\.240,00 €/)
  const solo = composeFollowUp({ name: 'X', selected: old.slice(0, 1), today })
  assert.ok(solo.includes('Questa fattura è scaduta') && !solo.includes('Prossime scadenze') && !solo.includes('Vi segnaliamo'))
})

test('messaggio: «Vi abbiamo scritto» solo se è vero per tutte', () => {
  const h = [contact('2026-12-16T09:00:00')]
  const all = old.map((i) => ({ ...i, history: h }))
  assert.match(composeFollowUp({ name: 'X', selected: all, today }), /Vi abbiamo scritto il 16\/12\/2026 per queste 3 fatture, che risultano ancora da saldare/)
  assert.match(composeFollowUp({ name: 'X', selected: [all[0], old[1]], today }), /Queste 2 fatture sono scadute/)
  const phone = [{ ...old[0], history: [contact('2026-12-16T09:00:00', 1, 'phone')] }]
  assert.match(composeFollowUp({ name: 'X', selected: phone, today }), /Vi abbiamo telefonato il 16\/12\/2026 per questa fattura, che risulta ancora/)
  assert.equal(previousContact([{ ...old[0], history: [contact('2026-12-23T09:00:00')] }], today), null)
})

test('messaggio: le scadenze stimate non si scrivono al cliente', () => {
  const est = { due_date_source: 'estimated' }
  const t = composeFollowUp({ name: 'X', selected: [inv(1, '2026-07-31', 10, est)], upcoming: [inv(2, '2026-12-31', 10, est)], today })
  assert.ok(t.includes('- 1/2026, emessa il 30/06/2026: 10,00 €') && !t.includes('31/07/2026') && !t.includes('31/12/2026'))
})

test('messaggio: col link di pagamento l\'IBAN resta, senza link il testo non cambia', () => {
  const url = 'https://paga.example.test/p/Abc_def-123456xy'
  const t = composeFollowUp({ name: 'X', selected: old, payLink: url, today })
  assert.ok(t.includes(`Potete pagare online, con la vostra banca o con carta, qui:\n${url}\n\nOppure con bonifico: IBAN `))
  const plain = composeFollowUp({ name: 'X', selected: old, today })
  assert.ok(!plain.includes('online') && plain.includes('\n\nIBAN '))
})

test('numeri brevi', () => {
  assert.equal(shortNumbers(old), '612, 634, 655')
  assert.equal(shortNumbers([...old, ...others]), '612, 634, 655, 742 e un\u2019altra')
  assert.equal(shortNumbers([{ invoice_number: '5/2025' }, { invoice_number: '6/2026' }]), '5/2025, 6/2026')
})

test('Sake: numeri come li legge il cliente, ordine accanto, IBAN di Sake', () => {
  const sake = [
    inv(1, '2026-08-29', 338.25, { invoice_number: '2026/00001804/SAK - Fattura', shopify_order_number: '#4521' }),
    inv(2, '2026-09-10', 100, { invoice_number: '2026/00001900/SAK - Fattura' }),
  ]
  const t = composeFollowUp({ name: 'Trattoria Prova srl', selected: sake, payLink: 'https://paga.sakecompany.com/p/abc', today: '2026-12-24' })
  assert.ok(t.includes('- 2026/00001804/SAK [Ordine #4521], scaduta il 29/08/2026 (117 giorni): 338,25 €'))
  assert.ok(!t.includes(' - Fattura') && !/recupero/i.test(t))
  assert.ok(t.includes('Potete pagare online, con la vostra banca o con carta, qui:\nhttps://paga.sakecompany.com/p/abc\n\nOppure con bonifico: IBAN IT44N0200801671000105175151, intestato a Sake Company srl\n\nSake Company srl, Amministrazione'))
  assert.equal(shortNumbers(sake), '1804, 1900')
  assert.equal(shortNumbers([sake[0], { invoice_number: '2025/00000012/SAK - Fattura' }]), '1804/2026, 12/2025')
})
