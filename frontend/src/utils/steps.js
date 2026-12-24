// Il passo successivo sulle fatture scelte: date, proposte e testo del
// messaggio. Solo funzioni pure, senza React: si provano con node
// (frontend/tests/steps.test.mjs).
import { COMPANY, fmtDate, fmtEur, invoiceLabel } from './messages.js'

const DAY_MS = 86400000
const WEEKDAYS = ['dom', 'lun', 'mar', 'mer', 'gio', 'ven', 'sab']
const WEEKDAYS_LONG = ['domenica', 'lunedì', 'martedì', 'mercoledì', 'giovedì', 'venerdì', 'sabato']
const MONTHS = ['gen', 'feb', 'mar', 'apr', 'mag', 'giu', 'lug', 'ago', 'set', 'ott', 'nov', 'dic']
const MONTHS_LONG = ['gennaio', 'febbraio', 'marzo', 'aprile', 'maggio', 'giugno', 'luglio', 'agosto', 'settembre', 'ottobre', 'novembre', 'dicembre']
const ORDINALS = ['', 'Primo', 'Secondo', 'Terzo', 'Quarto', 'Quinto']
const FIXED_HOLIDAYS = ['01-01', '01-06', '04-25', '05-01', '06-02', '08-15', '11-01', '12-08', '12-25', '12-26']

// Le date sono stringhe YYYY-MM-DD e si calcolano in UTC: niente sorprese
// col cambio dell'ora né a mezzanotte.
const D = (iso) => new Date(`${iso}T00:00:00Z`)
const toIso = (d) => d.toISOString().slice(0, 10)

export function todayIso(now = new Date()) {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}
export function addDays(iso, n) {
  const d = D(iso)
  d.setUTCDate(d.getUTCDate() + n)
  return toIso(d)
}
export const daysBetween = (from, to) => Math.round((D(to) - D(from)) / DAY_MS)
export const mondayOf = (iso) => addDays(iso, -((D(iso).getUTCDay() + 6) % 7))
export const dayNumber = (iso) => D(iso).getUTCDate()
export const monthShort = (iso) => MONTHS[D(iso).getUTCMonth()]
export const shortDay = (iso) => `${WEEKDAYS[D(iso).getUTCDay()]} ${dayNumber(iso)} ${monthShort(iso)}`
export const longDay = (iso) => `${WEEKDAYS_LONG[D(iso).getUTCDay()]} ${dayNumber(iso)} ${MONTHS_LONG[D(iso).getUTCMonth()]}`
export const capital = (t) => (t ? t.charAt(0).toUpperCase() + t.slice(1) : t)
// Giorno italiano di un orario salvato dal server in UTC senza fuso.
export function localDay(stamp) {
  if (!stamp) return null
  if (stamp.length === 10) return stamp
  return todayIso(new Date(/[zZ]|[+-]\d\d:\d\d$/.test(stamp) ? stamp : `${stamp}Z`))
}

function easterMonday(year) {
  const a = year % 19, b = Math.floor(year / 100), c = year % 100
  const d = Math.floor(b / 4), e = b % 4, f = Math.floor((b + 8) / 25), g = Math.floor((b - f + 1) / 3)
  const h = (19 * a + b - d - g + 15) % 30, i = Math.floor(c / 4), k = c % 4
  const l = (32 + 2 * e + 2 * i - h - k) % 7, m = Math.floor((a + 11 * h + 22 * l) / 451)
  const month = Math.floor((h + l - 7 * m + 114) / 31), day = ((h + l - 7 * m + 114) % 31) + 1
  return addDays(`${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`, 1)
}
export const isHoliday = (iso) => FIXED_HOLIDAYS.includes(iso.slice(5)) || iso === easterMonday(Number(iso.slice(0, 4)))
export const isWeekend = (iso) => [0, 6].includes(D(iso).getUTCDay())
export function nextWorkday(iso) {
  let d = iso
  while (isWeekend(d) || isHoliday(d)) d = addDays(d, 1)
  return d
}

export const countLabel = (n, one = 'fattura', many = 'fatture') => `${n} ${n === 1 ? one : many}`
export const inDays = (n) => (n === 0 ? 'oggi' : n === 1 ? 'domani' : n < 0 ? `in ritardo di ${countLabel(-n, 'giorno', 'giorni')}` : `tra ${n} giorni`)
export const sumDue = (invoices) => (invoices || []).reduce((s, i) => s + Number(i.amount_due || 0), 0)

export const CHANNELS = {
  whatsapp: { label: 'WhatsApp', message: true },
  email: { label: 'Email', message: true },
  telefono: { label: 'Telefonata' },
  promemoria: { label: 'Solo promemoria' },
}

const contactsOf = (inv) => (inv.history || []).filter((h) => ['first_contact', 'second_contact'].includes(h.action_type))
export const contactCount = (inv) => contactsOf(inv).reduce((m, h) => Math.max(m, h.n || 0), 0)

// Ultimo contatto PRIMA di oggi sulle fatture scelte: serve al testo («Vi
// abbiamo scritto il…»). `all` = le ha toccate tutte lo stesso giorno.
export function previousContact(invoices, today) {
  const last = invoices.map((inv) => {
    const days = contactsOf(inv).map((h) => ({ day: localDay(h.date), channel: h.channel })).filter((x) => x.day && x.day < today)
    return days.sort((a, b) => a.day.localeCompare(b.day)).pop() || null
  })
  const some = last.filter(Boolean).sort((a, b) => a.day.localeCompare(b.day)).pop()
  if (!some) return null
  return { ...some, everyone: last.every(Boolean), sameDay: last.every((x) => x && x.day === some.day) }
}

// Proposta del passo successivo: dopo il primo contatto 7 giorni, dal secondo
// 14, sempre in un giorno lavorativo. L'avvocato si propone solo dopo due
// contatti e sopra i 1.500 €. L'operatore può cambiare tutto.
export function proposeStep(invoices, channel, today) {
  const done = invoices.length ? Math.min(...invoices.map(contactCount)) : 0
  const already = invoices.length > 0 && invoices.every((i) => i.sollecito_today)
  const after = done + (channel === 'promemoria' || already ? 0 : 1)
  return {
    done, after,
    type: after >= 2 && sumDue(invoices) > 1500 ? 'avvocato' : 'sollecito',
    date: nextWorkday(addDays(today, after >= 2 ? 14 : 7)),
    labels: {
      sollecito: `${ORDINALS[after + 1] || 'Nuovo'} sollecito`,
      telefonata: 'Telefonata',
      avvocato: 'Passaggio all\u2019avvocato',
    },
  }
}

const realDue = (inv) => (inv.due_date && (inv.due_date_source || 'real') === 'real' ? inv.due_date : null)
const byDue = (a, b) => String(a.due_date || a.issue_date || '').localeCompare(String(b.due_date || b.issue_date || '')) || a.id - b.id

// La fattura come la riconosce il cliente: il numero e, se c'è, il suo ordine.
const named = (inv) => `${invoiceLabel(inv.invoice_number)}${inv.shopify_order_number ? ` [Ordine ${inv.shopify_order_number}]` : ''}`

function overdueLine(inv, today, withDays) {
  const due = realDue(inv)
  // Una scadenza stimata non si scrive al cliente come se fosse vera.
  if (!due) return `- ${named(inv)}, emessa il ${fmtDate(inv.issue_date)}: ${fmtEur(inv.amount_due)}`
  const n = daysBetween(due, today)
  return `- ${named(inv)}, scaduta il ${fmtDate(due)}${withDays ? ` (${countLabel(n, 'giorno', 'giorni')})` : ''}: ${fmtEur(inv.amount_due)}`
}

function opening(invoices, today) {
  const n = invoices.length
  const prev = previousContact(invoices, today)
  if (prev && prev.everyone) {
    const what = n === 1 ? 'questa fattura, che risulta ancora' : `queste ${n} fatture, che risultano ancora`
    const wrote = prev.channel !== 'phone'
    if (prev.sameDay) return `Vi abbiamo ${wrote ? 'scritto' : 'telefonato'} il ${fmtDate(prev.day)} per ${what} da saldare:`
    return `Vi abbiamo già contattato per ${what} da saldare:`
  }
  return n === 1 ? 'Questa fattura è scaduta e non risulta pagata:' : `Queste ${n} fatture sono scadute e non risultano pagate:`
}

export const upcomingForMessage = (upcoming, today) => (upcoming || []).filter((i) => realDue(i) && i.due_date >= today).sort(byDue)

export function composeFollowUp({ name, selected, others = [], upcoming = [], detail = false, payLink = null, today }) {
  const chosen = [...selected].sort(byDue)
  if (!chosen.length) return ''
  const n = (name || 'Cliente').trim() || 'Cliente'
  const out = [/[.!?]$/.test(n) ? `Buongiorno, ${n}` : `Buongiorno, ${n}.`]
  out.push([opening(chosen, today), ...chosen.map((i) => overdueLine(i, today, true)), `Totale da saldare: ${fmtEur(sumDue(chosen))}`].join('\n'))
  if (others.length) {
    const head = (others.length === 1 ? 'Vi segnaliamo che è scaduta anche un\u2019altra fattura, per ' : `Vi segnaliamo che sono scadute anche altre ${others.length} fatture, per `) + fmtEur(sumDue(others))
    out.push(detail ? [`${head}:`, ...[...others].sort(byDue).map((i) => overdueLine(i, today, false))].join('\n') : `${head}.`)
  }
  const soon = upcomingForMessage(upcoming, today)
  if (soon.length) {
    const lines = detail
      ? soon.map((i) => `- ${named(i)}, scade ${inDays(daysBetween(today, i.due_date))} (${fmtDate(i.due_date)}): ${fmtEur(i.amount_due)}`)
      : [...new Set(soon.map((i) => i.due_date))].map((due) => {
        const rows = soon.filter((i) => i.due_date === due)
        return `- ${countLabel(rows.length)} ${inDays(daysBetween(today, due))} (${fmtDate(due)}): ${fmtEur(sumDue(rows))}`
      })
    out.push(['Prossime scadenze:', ...lines].join('\n'))
  }
  if (payLink) out.push(`Potete pagare online, con la vostra banca o con carta, qui:\n${payLink}`)
  out.push(`${payLink ? 'Oppure con bonifico: ' : ''}IBAN ${COMPANY.iban}, intestato a ${COMPANY.name}`)
  out.push(`${COMPANY.name}, Amministrazione`)
  return out.join('\n\n')
}

// «612, 634, 655 e altre 2»: numeri brevi, l'anno solo se non è lo stesso per tutte.
export function shortNumbers(invoices, max = 4) {
  const nums = (invoices || []).map((i) => invoiceLabel(i.invoice_number))
  // FatturaPro: «2026/00001804/SAK» → «1804» (o «1804/2026» se gli anni sono diversi).
  const fp = nums.map((x) => x.match(/^(\d{4})\/0*(\d+)\/[A-Za-z]+$/))
  const years = new Set(fp.every(Boolean) ? fp.map((m) => m[1]) : nums.map((x) => (x.match(/\/(\d{4})$/) || [])[1]))
  const same = years.size === 1 && !years.has(undefined)
  const clean = fp.every(Boolean) ? fp.map((m) => (same ? m[2] : `${m[2]}/${m[1]}`)) : same ? nums.map((x) => x.replace(/\/\d{4}$/, '')) : nums
  const rest = clean.length - max
  return clean.slice(0, max).join(', ') + (rest > 0 ? ` e ${rest === 1 ? 'un\u2019altra' : `altre ${rest}`}` : '')
}
