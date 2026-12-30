import React, { useState, useEffect, useCallback } from 'react'
import client from '../api/client'

// Corrispettivi mensili: gli incassi B2C giorno per giorno, una colonna per
// circuito, come nel foglio dell'amministrazione. Le regole stanno nel
// backend (engine/corrispettivi.py): qui si sceglie il mese, si guarda e si
// scarica. Una colonna non collegata resta VUOTA e lo dice: mai uno zero che
// sembra un dato.

// Migliaia col punto anche sotto 10.000 (il formato italiano del browser lo
// ometterebbe: «1556,30»).
const fmt = (v) => {
  const [int, dec] = Math.abs(v).toFixed(2).split('.')
  return `${v < 0 ? '-' : ''}${int.replace(/\B(?=(\d{3})+(?!\d))/g, '.')},${dec}`
}
const eur = (v) => (v === null || v === undefined || Math.abs(v) < 0.005 ? '' : fmt(v))
const eurTotal = (v) => fmt(v ?? 0)

// Solo a video: «Shopify» da solo sembra «tutto il negozio», mentre la colonna
// tiene i soli pagamenti con carta (Shopify Payments); PayPal, Scalapay e
// Satispay hanno la loro. Nel file Excel le intestazioni restano quelle del
// foglio dell'amministrazione.
const SCREEN_LABELS = { shopify: 'Carte (Shopify Payments)', shopify_ssa: 'Carte SSA (Shopify Payments)' }
const SCREEN_HINTS = {
  shopify: 'Solo i pagamenti con carta. PayPal, Stripe e Satispay stanno nella loro colonna.',
  shopify_ssa: 'Solo i pagamenti con carta dei corsi. PayPal SSA, Scalapay SSA e Satispay SSA stanno nella loro colonna.',
}

export default function Corrispettivi() {
  const [month, setMonth] = useState('')
  const [status, setStatus] = useState(null)
  const [report, setReport] = useState(null)
  const [loading, setLoading] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [message, setMessage] = useState('')
  const [uploading, setUploading] = useState(false)
  const [uploadNote, setUploadNote] = useState('')

  useEffect(() => {
    let alive = true
    client.get('/corrispettivi/status')
      .then((resp) => {
        if (!alive) return
        setStatus(resp.data)
        setMonth((m) => m || resp.data.default_month)
      })
      .catch(() => { if (alive) setMessage('Stato non disponibile, riprova.') })
    return () => { alive = false }
  }, [])

  const genera = useCallback(async () => {
    if (!month) return
    setLoading(true)
    setMessage('')
    try {
      const resp = await client.get('/corrispettivi', { params: { month }, timeout: 180000 })
      setReport(resp.data)
    } catch (err) {
      setMessage(err?.response?.status === 400 ? 'Mese non valido.' : 'Prospetto non riuscito, riprova.')
    } finally {
      setLoading(false)
    }
  }, [month])

  const scarica = useCallback(async () => {
    if (!month) return
    setDownloading(true)
    setMessage('')
    try {
      const resp = await client.get('/corrispettivi/export', { params: { month }, responseType: 'blob', timeout: 180000 })
      const url = URL.createObjectURL(resp.data)
      const a = document.createElement('a')
      a.href = url
      a.download = `corrispettivi-${month}.xlsx`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
    } catch (err) {
      setMessage('Download non riuscito, riprova.')
    } finally {
      setDownloading(false)
    }
  }, [month])

  const caricaFlatpay = useCallback(async (e) => {
    const file = e.target.files?.[0]
    e.target.value = ''
    if (!file || !month) return
    setUploading(true)
    setUploadNote('')
    try {
      const body = new FormData()
      body.append('file', file)
      const resp = await client.post('/corrispettivi/flatpay', body, { params: { month }, timeout: 60000 })
      const d = resp.data
      setUploadNote(`Flatpay ${month}: ${d.counted} vendite, ${fmt(d.total)} €`
        + (d.review ? `, ${d.review} righe da verificare` : '') + '. Premi «Genera» per vederle nel prospetto.'
        + (d.notes?.length ? ` Attenzione: ${d.notes.join('; ')}.` : ''))
    } catch (err) {
      const detail = err?.response?.data?.detail
      setUploadNote(typeof detail === 'string' && err?.response?.status === 422
        ? `File non caricato. ${detail}` : 'File non caricato, riprova.')
    } finally {
      setUploading(false)
    }
  }, [month])

  const stale = report && report.month !== month
  const email = status?.email
  // Con Flatpay letto dal portale il file non serve: il caricamento torna
  // solo se quella lettura non riesce (è il ripiego), o se non è impostata.
  const flatpayColumn = report && !stale ? report.columns.find((c) => c.key === 'flatpay') : null
  const showFlatpayUpload = !status?.flatpay_auto || flatpayColumn?.status === 'error'

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-bold text-txt-primary">Corrispettivi</h2>
        <p className="text-xs text-txt-muted mt-0.5">
          Incassi degli ordini Shopify senza tag B2B/B2D, per circuito di pagamento, nel giorno dell'incasso.
          Le vendite con fattura sono escluse; i rimborsi sono in negativo. Ogni circuito ha la sua colonna: un ordine
          pagato con PayPal sta in «Paypal», non in «Carte». Il prospetto si rilegge da Shopify a ogni «Genera».
        </p>
      </div>

      <div className="sc-card">
        <div className="sc-card-body">
          <div className="flex flex-wrap items-end gap-3">
            <label className="block">
              <span className="sc-section-title block mb-1">Mese</span>
              <input
                type="month"
                className="sc-input"
                value={month}
                onChange={(e) => setMonth(e.target.value)}
              />
            </label>
            <button className="sc-btn-primary" onClick={genera} disabled={loading || !month}>
              {loading ? 'Leggo gli incassi…' : 'Genera'}
            </button>
            <button className="sc-btn-secondary" onClick={scarica} disabled={downloading || !month}>
              {downloading ? 'Preparo il file…' : 'Scarica Excel'}
            </button>
          </div>
          {/* Riga propria e sempre presente: il messaggio non sposta i pulsanti. */}
          <p className="text-xs text-txt-secondary mt-3 min-h-[1rem]">
            {message || (stale ? 'Il prospetto qui sotto è di un altro mese: premi «Genera».' : '')}
          </p>
          {showFlatpayUpload && (
          <>
          <div className="mt-3 pt-3 border-t border-dark-border flex flex-wrap items-center gap-3">
            <label className={`sc-btn-secondary cursor-pointer ${uploading || !month ? 'opacity-50 pointer-events-none' : ''}`}>
              {uploading ? 'Carico…' : 'Carica file Flatpay'}
              <input type="file" accept=".xlsx" className="hidden" onChange={caricaFlatpay} disabled={uploading || !month} />
            </label>
            <span className="text-xs text-txt-muted">
              Dal portale Flatpay: Transazioni → mese intero → Scarica → Excel, senza rinominare il file. Vale per il mese
              scelto qui sopra. Un file caricato dopo l'invio automatico del mese non viene rispedito.
            </span>
          </div>
          <p className="text-xs text-txt-secondary mt-2 min-h-[1rem]">
            {status?.flatpay_auto
              ? 'La lettura automatica di Flatpay non è riuscita: per questo mese si può caricare il file. ' + uploadNote
              : uploadNote}
          </p>
          </>
          )}
          {!showFlatpayUpload && (
            <p className="text-xs text-txt-muted mt-3 pt-3 border-t border-dark-border">
              Flatpay: letto in automatico dal portale, nessun file da caricare.
            </p>
          )}
          {email && (
            <p className="text-xs text-txt-muted mt-1">
              {email.enabled
                ? `Invio automatico: dal giorno ${email.day} di ogni mese, il mese precedente, a ${email.to.join(', ') || '—'}.`
                : 'Invio automatico spento: il file si scarica da qui.'}
              {email.sent_months?.length ? ` Ultimo inviato: ${email.sent_months[email.sent_months.length - 1]}.` : ''}
            </p>
          )}
        </div>
      </div>

      {report && (
        <>
          {!report.complete && (
            <div className="sc-card">
              <div className="sc-card-body">
                <p className="text-sm font-semibold text-txt-primary">
                  Prospetto incompleto: {report.missing.length} colonne non compilate dalla piattaforma
                </p>
                <ul className="mt-2 space-y-1">
                  {report.columns.filter((c) => c.status !== 'ok' && c.status !== 'manual').map((c) => (
                    <li key={c.key} className="text-xs text-txt-secondary">
                      <span className="font-semibold">{c.label}</span>: {c.detail}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          <div className="sc-card overflow-hidden">
            <div className="sc-card-header">
              <span className="sc-section-title">{report.label}</span>
              <span className="text-xs text-txt-muted">letto il {report.generated_at}</span>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full min-w-[1280px] text-xs">
                <thead className="bg-dark-surface border-b border-dark-border">
                  <tr>
                    <th className="px-3 py-2 text-left font-semibold text-txt-label">Giorno</th>
                    {report.columns.map((c) => (
                      <th
                        key={c.key}
                        title={c.status === 'ok' ? SCREEN_HINTS[c.key] : c.detail}
                        className={`whitespace-nowrap px-3 py-2 text-right font-semibold ${c.status === 'ok' ? 'text-txt-label' : 'text-txt-muted'}`}
                      >
                        {SCREEN_LABELS[c.key] || c.label}{c.status === 'ok' ? '' : ' —'}
                      </th>
                    ))}
                    <th className="px-3 py-2 text-right font-semibold text-txt-label">Totale</th>
                    <th className="px-3 py-2 text-right font-semibold text-txt-label">corr.sake</th>
                    <th className="px-3 py-2 text-right font-semibold text-txt-label">corr.corsi</th>
                  </tr>
                </thead>
                <tbody>
                  {report.rows.map((row) => {
                    const sum = (flow) => report.columns
                      .filter((c) => !flow || c.flow === flow)
                      .reduce((acc, c) => acc + (row.values[c.key] || 0), 0)
                    return (
                      <tr key={row.day} className="sc-table-row">
                        <td className="px-3 py-1.5 text-txt-secondary">{row.day}</td>
                        {report.columns.map((c) => (
                          <td key={c.key} className="px-3 py-1.5 text-right tabular-nums text-txt-primary">
                            {c.status === 'ok' ? eur(row.values[c.key]) : ''}
                          </td>
                        ))}
                        <td className="px-3 py-1.5 text-right tabular-nums text-txt-primary">{eur(sum())}</td>
                        <td className="px-3 py-1.5 text-right tabular-nums text-txt-secondary">{eur(sum('sake'))}</td>
                        <td className="px-3 py-1.5 text-right tabular-nums text-txt-secondary">{eur(sum('corsi'))}</td>
                      </tr>
                    )
                  })}
                </tbody>
                <tfoot className="border-t border-dark-border">
                  <tr className="font-semibold">
                    <td className="px-3 py-2 text-txt-label">Totale</td>
                    {report.columns.map((c) => (
                      <td key={c.key} className="px-3 py-2 text-right tabular-nums text-txt-primary">
                        {c.status === 'ok' ? eurTotal(report.totals[c.key]) : '—'}
                      </td>
                    ))}
                    <td className="px-3 py-2 text-right tabular-nums text-txt-primary">{eurTotal(report.total)}</td>
                    <td className="px-3 py-2 text-right tabular-nums text-txt-primary">{eurTotal(report.corr_sake)}</td>
                    <td className="px-3 py-2 text-right tabular-nums text-txt-primary">{eurTotal(report.corr_corsi)}</td>
                  </tr>
                </tfoot>
              </table>
            </div>
          </div>

          {report.pending?.length > 0 && (
            <div className="sc-card">
              <div className="sc-card-body space-y-1">
                <p className="text-xs font-semibold text-txt-primary">
                  {report.pending.length === 1
                    ? '1 ordine in attesa di pagamento, non contato'
                    : `${report.pending.length} ordini in attesa di pagamento, non contati`}
                </p>
                {report.pending.map((p) => (
                  <p key={`${p.store}-${p.order}`} className="text-xs text-txt-secondary">
                    {p.store} · {p.order} del {p.day.split('-').reverse().join('/')} · {eurTotal(p.amount)} €
                  </p>
                ))}
                <p className="text-xs text-txt-muted">Entrano nel prospetto il giorno in cui vengono incassati, nella colonna del circuito usato. Se sono pagati con bonifico o segnati pagati a mano, finiscono in «Da verificare».</p>
              </div>
            </div>
          )}

          {report.info.length > 0 && (
            <div className="sc-card">
              <div className="sc-card-body space-y-1">
                {report.info.map((line) => (
                  <p key={line} className="text-xs text-txt-secondary">{line}</p>
                ))}
              </div>
            </div>
          )}

          {report.review.length > 0 && (
            <div className="sc-card overflow-hidden">
              <div className="sc-card-header">
                <span className="sc-section-title">Da verificare: {report.review.length} movimenti fuori dai totali</span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full min-w-[820px] text-xs">
                  <thead className="bg-dark-surface border-b border-dark-border">
                    <tr>
                      {['Negozio', 'Ordine', 'Giorno', 'Circuito', 'Importo', 'Perché non è nel prospetto'].map((h, i) => (
                        <th key={h} className={`px-3 py-2 font-semibold text-txt-label ${i === 4 ? 'text-right' : 'text-left'}`}>{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {report.review.map((r, i) => (
                      <tr key={`${r.order}-${i}`} className="sc-table-row">
                        <td className="px-3 py-1.5 text-txt-secondary">{r.store}</td>
                        <td className="px-3 py-1.5 text-txt-primary">{r.order}</td>
                        <td className="px-3 py-1.5 text-txt-secondary">{r.day ? r.day.split('-').reverse().join('/') : '—'}</td>
                        <td className="px-3 py-1.5 text-txt-secondary">{r.gateway}</td>
                        <td className="px-3 py-1.5 text-right tabular-nums text-txt-primary">{r.amount === null ? '—' : eurTotal(r.amount)}</td>
                        <td className="px-3 py-1.5 text-txt-secondary">{r.why}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}
