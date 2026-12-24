// Dati dell'azienda e formati usati nei messaggi. Il testo
// del sollecito si compone in steps.js (composeFollowUp).

export const COMPANY = {
  name: 'Sake Company srl',
  iban: 'IT44N0200801671000105175151',
}

// Numero come lo legge il cliente: FatturaPro accoda « - Fattura» al numero
// («2026/00001804/SAK - Fattura»); nei testi resta «2026/00001804/SAK».
// Stessa regola di invoice_label nel backend.
export function invoiceLabel(number) {
  const raw = String(number || '')
  return raw.replace(/\s*-\s*(fattura|nota di credito|nota di debito)\s*$/i, '').trim() || raw
}

export function fmtEur(value) {
  const n = Number(value || 0)
  const s = Math.abs(n).toLocaleString('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: true })
  return `${n < 0 ? '−' : ''}${s} €`
}

export function fmtDate(iso) {
  if (!iso) return '—'
  const [y, m, d] = String(iso).slice(0, 10).split('-')
  return `${d}/${m}/${y}`
}
