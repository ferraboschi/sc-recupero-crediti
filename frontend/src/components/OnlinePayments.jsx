import React, { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import client from '../api/client'

// PAGAMENTI ONLINE (link Revolut): cosa è arrivato e cosa resta da registrare
// su FatturaPro. La piattaforma non scrive su FatturaPro: l'incasso lo
// registra una persona; quando il sync vede la fattura chiusa la riga diventa
// «Registrata» da sola. Ciò che non torna aspetta qui una decisione.

const fmtEur = (n) => new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' }).format(n || 0)

const day = (iso) => (iso ? new Date(iso).toLocaleDateString('it-IT', { day: '2-digit', month: '2-digit', year: 'numeric' }) : '—')
const moment = (iso) => (iso ? new Date(iso).toLocaleString('it-IT', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—')

const STATUS = {
  da_registrare: ['Da registrare su FatturaPro', 'bg-accent-amber/15 text-accent-amber'],
  fatta: ['Registrata su FatturaPro', 'bg-accent-green/15 text-accent-green'],
  da_verificare: ['Da verificare', 'bg-accent-red/15 text-accent-red'],
  rimborsata: ['Rimborsata', 'bg-[rgba(148,163,184,0.15)] text-txt-muted'],
}
const METHOD = { banca: 'dalla banca', carta: 'con carta' }
const button = 'min-h-[36px] px-3 rounded-lg text-sm disabled:opacity-50'

const OPEN = ['da_registrare', 'da_verificare']

function Payment({ order, showCustomer, busy, onAct }) {
  const waiting = order.registrations.filter((r) => r.status === 'da_registrare')
  const moving = order.state !== 'completed'
  return (
    <div className="rounded-lg bg-dark-surface p-4" data-testid="online-payment">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <span className="text-base font-bold text-txt-primary tabular-nums">{fmtEur(order.amount)}</span>
        {showCustomer && <Link to={`/customers/${order.customer_id}`} className="text-sm text-accent-teal hover:underline">{order.customer}</Link>}
        <span className="text-sm text-txt-secondary flex-1">
          {moving ? `Pagamento partito il ${day(order.created_at)}: la banca lo sta confermando, può servire un giorno lavorativo` : `Pagato il ${day(order.completed_at)}${METHOD[order.method] ? ` ${METHOD[order.method]}` : ''}`}
        </span>
      </div>
      {waiting.length > 0 && <p className="mt-1 text-[13px] text-txt-secondary">I soldi sono sul conto Revolut. Registra l&rsquo;incasso su FatturaPro: al prossimo aggiornamento la riga si chiude da sola.</p>}
      <ul className="mt-2 divide-y divide-dark-border">
        {(moving ? order.invoices.map((i) => ({ id: `f${i.id}`, invoice_number: i.number, amount: i.amount })) : order.registrations).map((r) => (
          <li key={r.id} className="py-2 text-sm">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="font-semibold text-txt-primary">{r.invoice_number}</span>
              <span className="text-txt-secondary tabular-nums">{fmtEur(r.amount)}</span>
              {r.status && <span className={`sc-badge text-xs ${STATUS[r.status]?.[1] || ''}`}>{STATUS[r.status]?.[0] || r.status}</span>}
            </div>
            {r.message && <p className={`mt-1 text-[13px] ${r.status === 'da_verificare' ? 'text-[#fca5a5]' : 'text-txt-secondary'}`}>{r.message}</p>}
            {OPEN.includes(r.status) && (
              <div className="mt-2 flex flex-wrap gap-2">
                <button disabled={busy} onClick={() => window.confirm(`Hai già registrato tu su FatturaPro l'incasso della ${r.invoice_number}?`) && onAct(`/payments/registrations/${r.id}/resolve`, { how: 'a_mano' })} className={`${button} bg-dark-card text-txt-secondary hover:text-txt-primary`}>L&rsquo;ho registrata io</button>
                <button disabled={busy} onClick={() => window.confirm(`Hai rimborsato il cliente da Revolut? ${r.already_covered ? `La ${r.invoice_number} resta pagata: il cliente non riceve altri solleciti.` : `La ${r.invoice_number} torna fra quelle da pagare.`}`) && onAct(`/payments/registrations/${r.id}/resolve`, { how: 'rilascia' })} className={`${button} bg-dark-card text-txt-secondary hover:text-txt-primary`}>Ho rimborsato</button>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  )
}

export default function OnlinePayments({ customerId = null, refresh = null, onChange }) {
  const [data, setData] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const res = await client.get('/payments/orders', { params: customerId ? { customer_id: customerId } : { limit: 30 } })
      setData(res.data)
    } catch (e) {
      setData(null)
    }
  }, [customerId])

  useEffect(() => { load() }, [load, refresh])      // `refresh`: la scheda si è aggiornata

  const act = async (url, body) => {
    setBusy(true)
    try {
      await client.post(url, body)
      await load()
      if (onChange) await onChange()
    } catch (err) {
      alert(err.response?.data?.detail || 'Operazione non riuscita')
    } finally {
      setBusy(false)
    }
  }

  const orders = data?.orders || []
  const last = data?.links?.[0]
  if (!orders.length && !last) return null
  const attention = (data.summary && !customerId && (data.summary.to_register || data.summary.to_check))
    || orders.some((o) => o.registrations.some((r) => OPEN.includes(r.status)))

  return (
    <div className={`sc-card p-6 ${attention ? 'border border-accent-amber/40' : ''}`} data-testid="online-payments">
      <h2 className="text-base font-bold text-txt-primary">Pagamenti online</h2>
      {last && (
        <p className="mt-1 text-sm text-txt-secondary">
          Ultimo link {last.channel === 'automatica' ? 'inviato con l\u2019email automatica' : 'mandato'} il {day(last.created_at)} per {last.invoices === 1 ? '1 fattura' : `${last.invoices} fatture`}: {last.opens ? `aperto ${last.opens === 1 ? '1 volta' : `${last.opens} volte`}, l\u2019ultima il ${moment(last.last_opened_at)}` : 'non ancora aperto'}.
        </p>
      )}
      {orders.length > 0 && <div className="mt-3 space-y-3">{orders.map((o) => <Payment key={o.id} order={o} showCustomer={!customerId} busy={busy} onAct={act} />)}</div>}
    </div>
  )
}
