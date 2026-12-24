import React from 'react'
import { delayText, periodText, regularityText } from '../utils/receipts'

// In cima alla scheda: quanto deve ancora e quando ha pagato le ultime volte.

const invoices = (n) => (n === 1 ? '1 fattura' : `${n} fatture`)
const fmtEur = (v) => new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' }).format(v || 0)
const fmtDate = (iso) => (iso ? iso.slice(0, 10).split('-').reverse().join('/') : '-')
const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1)

function Tile({ tone, title, value, children }) {
  return (
    <div className={`rounded-lg border px-3.5 py-3 min-w-0 ${tone}`}>
      <p className="text-[13px] text-slate-300">{title}</p>
      <p className="text-lg font-bold text-txt-primary tabular-nums whitespace-nowrap">{value}</p>
      <p className="text-xs text-txt-secondary">{children}</p>
    </div>
  )
}

export default function CustomerMoney({ overdue, notDue, receipts }) {
  const sum = (list) => list.reduce((t, i) => t + (i.amount_due || 0), 0)
  const nextDue = notDue.map((i) => i.due_date).filter(Boolean).sort()[0]
  const last = receipts?.last || []
  return (
    <div className="mt-6 grid grid-cols-1 xl:grid-cols-5 gap-x-6 gap-y-4" data-testid="customer-money">
      <section className="xl:col-span-2">
        <h2 className="text-sm font-semibold text-txt-primary mb-2">Da pagare</h2>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <Tile tone={overdue.length ? 'bg-accent-red/10 border-accent-red/40' : 'bg-dark-surface border-dark-border'} title="Scaduto" value={fmtEur(sum(overdue))}>{overdue.length ? invoices(overdue.length) : 'niente di scaduto'}</Tile>
          <Tile tone="bg-dark-surface border-dark-border" title="Non ancora scaduto" value={fmtEur(sum(notDue))}>{notDue.length ? `${invoices(notDue.length)}${nextDue ? `, la prima il ${fmtDate(nextDue)}` : ''}` : 'nessuna fattura'}</Tile>
        </div>
      </section>
      <section className="xl:col-span-3" data-testid="last-receipts">
        <div className="flex flex-wrap items-baseline justify-between gap-x-4 mb-2">
          <h2 className="text-sm font-semibold text-txt-primary" title="La data è il giorno in cui l'incasso è stato registrato in FatturaPro">
            Ultimi incassi <span className="font-normal text-xs text-txt-secondary">registrati in FatturaPro</span>
          </h2>
          {receipts?.year_count > 0 && <span className="text-xs text-txt-secondary">{capital(periodText(receipts))}: {fmtEur(receipts.year_total)}</span>}
        </div>
        {last.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
            {last.map((d) => (
              <Tile key={d.date} tone="bg-accent-green/10 border-accent-green/35" title={<strong className="font-semibold text-accent-green">{fmtDate(d.date)}</strong>} value={fmtEur(d.amount)}>
                <span title={`Fatture ${d.invoices.join(', ')}`}>{invoices(d.invoices.length)}{delayText(d.delay_days) && `, ${delayText(d.delay_days)}`}</span>
              </Tile>
            ))}
          </div>
        )}
        <p className={`text-sm ${last.length ? 'mt-2' : ''} ${receipts?.silent ? 'text-accent-amber' : 'text-txt-secondary'}`}>{regularityText(receipts)}</p>
      </section>
    </div>
  )
}
