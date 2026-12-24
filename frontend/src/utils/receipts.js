// Regolarità di incasso, in una frase. I numeri arrivano dal server
// (backend/engine/receipts.py): la data è il giorno in cui l'incasso è stato
// registrato in FatturaPro, e lo storico parte dal 19/08/2026.

const days = (n) => (n === 1 ? '1 giorno' : `${n} giorni`)
const itDate = (iso) => iso.split('-').reverse().join('/')
export const daysAgo = (n) => (n <= 0 ? 'oggi' : n === 1 ? 'ieri' : `${n} giorni fa`)
export const delayText = (n) => (n === null || n === undefined ? '' : n <= 0 ? 'entro la scadenza' : `${days(n)} dopo la scadenza`)

// «Negli ultimi 12 mesi» solo quando lo storico copre davvero 12 mesi.
export const periodText = (r) => (r.history_from ? `dal ${itDate(r.history_from)}` : 'negli ultimi 12 mesi')

export function regularityText(r) {
  if (!r) return 'Incassi non disponibili in questo momento.'
  if (!r.last.length) return `Nessun incasso registrato dal ${itDate(r.first_date)}.`
  const delay = r.delay_days == null ? '' : `, ${r.delay_days > 0 ? 'circa ' : ''}${delayText(r.delay_days)}`
  if (r.silent) {
    return r.every_days
      ? `Non paga da ${days(r.since_last)}. Di solito paga ogni ${days(r.every_days)}${delay}.`
      : `Non paga da ${days(r.since_last)}.`
  }
  const last = `Ultimo incasso ${daysAgo(r.since_last)}.`
  if (r.every_days) return `Paga in media ogni ${days(r.every_days)}${delay}. ${last}`
  if (!r.year_count) return last
  return `${r.year_count === 1 ? 'Un solo incasso' : `${r.year_count} incassi`} ${periodText(r)}${delay}. ${last}`
}
