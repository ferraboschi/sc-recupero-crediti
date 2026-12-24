import React, { useCallback, useEffect, useState } from 'react'
import client from '../api/client'

/**
 * Link di pagamento: si incolla qui, una volta, la chiave API di Revolut.
 * Da lì in poi il link entra da solo nei messaggi copiati; per le email
 * automatiche c'è un interruttore a parte, spento.
 */
const when = (iso) => (iso ? new Date(iso).toLocaleString('it-IT', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : null)

function Switch({ on, disabled, onToggle, title, children }) {
  return (
    <div className="flex items-start gap-3">
      <button type="button" role="switch" aria-checked={on} aria-label={title} disabled={disabled} onClick={onToggle}
        className={`relative mt-0.5 inline-flex h-6 w-11 flex-shrink-0 items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-60 ${on ? 'bg-accent-green' : 'bg-txt-muted'}`}>
        <span className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${on ? 'translate-x-6' : 'translate-x-1'}`} />
      </button>
      <div>
        <p className="font-semibold text-txt-primary">{title}: {on ? 'acceso' : 'spento'}</p>
        <div className="text-txt-secondary">{children}</div>
      </div>
    </div>
  )
}

const eur = (n) => new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' }).format(n)

/** Un pagamento vero da 1 € verso Sake Company: né cliente, né fattura. */
function Trial({ trial, busy, canEdit, onStart, onCheck }) {
  const open = trial && ['pending', 'processing', 'authorised'].includes(trial.state)
  const paid = trial?.state === 'completed'
  useEffect(() => {
    if (!open || !canEdit) return undefined
    const look = () => { if (document.visibilityState === 'visible') onCheck() }
    const timer = setInterval(look, 10000)
    window.addEventListener('focus', look)
    return () => { clearInterval(timer); window.removeEventListener('focus', look) }
  }, [open, canEdit, onCheck])

  return (
    <div className="rounded-xl border border-dark-border p-4 space-y-2" data-testid="revolut-trial">
      <p className="font-semibold text-txt-primary">Prova con 1 €</p>
      {paid ? (
        <p className="text-accent-green">
          Riuscita il {when(trial.completed_at)}: {eur(trial.amount)} {trial.method === 'banca' ? 'dalla banca' : trial.method === 'carta' ? 'con carta' : 'ricevuto'}
          {trial.fee ? `, commissione Revolut ${eur(trial.fee)}` : ''}.
        </p>
      ) : trial?.state === 'pending' ? <p className="text-accent-amber">In attesa del pagamento. Appena paghi, qui compare «Riuscita».</p>
        : open ? <p className="text-accent-amber">Pagamento partito: la banca lo sta confermando, può servire qualche ora.</p>
          : <p className="text-txt-secondary">Paghi 1 € a Sake Company con la tua carta o dalla tua banca, come farà un cliente. Nessuna fattura viene toccata.</p>}
      {paid && (
        <p className="text-txt-secondary">
          {trial.noticed ? 'L\u2019avviso di Revolut è arrivato: la piattaforma saprà subito quando un cliente paga.'
            : 'L\u2019avviso di Revolut non è ancora arrivato: i pagamenti si vedono lo stesso, con il controllo periodico.'}
        </p>
      )}
      {canEdit && (
        <div className="flex items-center gap-4 flex-wrap">
          {trial?.url ? <a href={trial.url} target="_blank" rel="noreferrer" className="sc-btn-primary px-4 py-2">Vai a pagare 1 €</a>
            : !open && <button type="button" disabled={busy} onClick={onStart} className={`${paid ? 'sc-btn-secondary' : 'sc-btn-primary'} px-4 py-2 disabled:opacity-50`}>{busy ? 'Preparo…' : paid ? 'Rifai la prova' : 'Prepara la prova da 1 €'}</button>}
        </div>
      )}
    </div>
  )
}

/** Con la chiave pubblica la pagina del cliente mette la banca per prima. */
function BankFirst({ on, busy, canEdit, onSave }) {
  const [key, setKey] = useState('')
  const save = async (e) => {
    e.preventDefault()
    if (await onSave(key.trim())) setKey('')
  }
  if (on) {
    return (
      <div className="rounded-xl border border-dark-border p-4 space-y-1" data-testid="revolut-bank-first">
        <p className="font-semibold text-txt-primary">Prima la banca, poi la carta: attivo</p>
        <p className="text-txt-secondary">Il cliente trova «Paga dalla banca» come primo pulsante e «Paga con carta» sotto.</p>
        {canEdit && <button type="button" disabled={busy} onClick={() => window.confirm('Togliere il pulsante della banca? I clienti torneranno alla pagina di Revolut, con le carte per prime.') && onSave('')} className="underline text-xs text-txt-muted">Togli</button>}
      </div>
    )
  }
  if (!canEdit) return null
  return (
    <form onSubmit={save} className="rounded-xl border border-accent-amber/40 p-4 space-y-3" data-testid="revolut-bank-first" autoComplete="off">
      <div>
        <p className="font-semibold text-txt-primary">Metti la banca per prima</p>
        <p className="text-txt-secondary">Oggi il cliente vede prima le carte. La banca costa al massimo 5 € a pagamento, una carta aziendale il 2,8%.</p>
      </div>
      <label className="block max-w-md">
        <span className="text-xs text-txt-muted">Chiave pubblica di Revolut (comincia con pk_)</span>
        <input type="text" required value={key} onChange={(e) => setKey(e.target.value)} placeholder="pk_…" className="sc-input w-full mt-1" name="revolut-public-key" autoComplete="off" spellCheck={false} />
      </label>
      <button type="submit" disabled={busy} className="sc-btn-primary px-4 py-2 disabled:opacity-50">{busy ? 'Salvo…' : 'Attiva «Paga dalla banca»'}</button>
      <p className="text-xs text-txt-muted">È già pronta nella <a href="https://developer.revolut.com/console/keys" target="_blank" rel="noreferrer" className="underline">Console API di Revolut</a>. Non è segreta: si può copiare quando serve.</p>
    </form>
  )
}

export default function RevolutConnection({ canEdit = true }) {
  const [data, setData] = useState(null)
  const [editing, setEditing] = useState(false)
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  const load = useCallback(async () => {
    try { setData((await client.get('/payments/status')).data) } catch { setData(null) }
  }, [])
  useEffect(() => { load() }, [load])
  const checkTrial = useCallback(async () => {
    try { setData((await client.post('/payments/trial/check')).data) } catch { /* si riprova al prossimo giro */ }
  }, [])
  if (!data) return null

  const run = async (request) => {
    setBusy(true)
    setError(null)
    try {
      setData((await request()).data)
      return true
    } catch (err) {
      const d = err.response?.data?.detail
      setError(typeof d === 'string' ? d : 'Non riuscito: riprova')
      return false
    } finally {
      setBusy(false)
    }
  }
  const connect = async (e) => {
    e.preventDefault()
    if (await run(() => client.post('/payments/connect', { api_key: key.trim() }))) setEditing(false)
    setKey('')
  }
  const badge = data.ready ? ['Collegato', 'text-accent-green bg-accent-green/10']
    : data.configured ? ['Serve la chiave', 'text-accent-red bg-accent-red/10'] : ['Da collegare', 'text-accent-amber bg-accent-amber/10']

  return (
    <div className="sc-card overflow-hidden" data-testid="revolut-connection">
      <div className="sc-card-header bg-dark-surface flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h3 className="sc-section-title">Link di pagamento (Revolut)</h3>
          <p className="text-xs text-txt-muted mt-0.5">Ogni sollecito porta un link con cui il cliente paga dalla sua banca o con carta. I soldi arrivano sul conto Revolut di Sake Company.</p>
        </div>
        <span className={`text-xs font-medium px-2.5 py-1 rounded-full ${badge[1]}`} data-testid="revolut-status">{badge[0]}</span>
      </div>
      <div className="p-6 space-y-5 text-sm">
        {data.message && <p className="text-accent-amber">{data.message}</p>}
        {data.ready && !data.address && (
          <p className="text-accent-amber" data-testid="revolut-no-address">
            Manca l&rsquo;indirizzo della pagina di pagamento (paga.sakecompany.com): finché non è impostato sul server i link restano spenti e i messaggi escono come oggi, con il solo IBAN.
          </p>
        )}
        {data.ready && (
          <>
            <Switch title="Link nei messaggi copiati" on={data.links_on} disabled={!canEdit || busy || !data.address} onToggle={() => run(() => client.put('/payments/settings', { links_on: !data.links_on }))}>
              Compare da solo nel testo di WhatsApp ed email quando scegli le fatture.
            </Switch>
            <Switch title="Link nelle email automatiche" on={data.emails_on} disabled={!canEdit || busy || !data.links_on} onToggle={() => run(() => client.put('/payments/settings', { emails_on: !data.emails_on }))}>
              Aggiunge questa riga dopo le coordinate del bonifico, nella prima email e nel secondo avviso:
              <span className="block mt-1 px-3 py-2 rounded-lg bg-dark-surface text-txt-primary">Se preferisce, può pagare online, dalla Sua banca o con carta: {data.address || 'https://paga.sakecompany.com'}/p/…</span>
            </Switch>
            <p className="text-txt-secondary">
              Quando un cliente paga, le sue fatture escono dai solleciti e arriva un&rsquo;email interna. L&rsquo;incasso va registrato a mano su FatturaPro: l&rsquo;elenco è in «Pagamenti online», nel cruscotto e nella scheda del cliente.
            </p>
            <BankFirst on={data.bank_first} busy={busy} canEdit={canEdit} onSave={(k) => run(() => client.put('/payments/settings', { public_key: k }))} />
            <Trial trial={data.trial} busy={busy} canEdit={canEdit} onCheck={checkTrial} onStart={() => run(() => client.post('/payments/trial'))} />
            <p className="text-xs text-txt-muted">Collegato da {data.connected_by} il {when(data.connected_at)}{data.last_ok_at ? ` · ultima risposta di Revolut ${when(data.last_ok_at)}` : ''}</p>
          </>
        )}
        {error && <p className="text-accent-red" role="alert">{error}</p>}
        {canEdit && (!data.ready || editing) && (
          <form onSubmit={connect} className="space-y-3 max-w-md" autoComplete="off">
            <label className="block">
              <span className="text-xs text-txt-muted">Chiave API di Revolut</span>
              <input type="password" required minLength={10} value={key} onChange={(e) => setKey(e.target.value)} className="sc-input w-full mt-1" autoComplete="new-password" name="revolut-key" />
            </label>
            <div className="flex items-center gap-3">
              <button type="submit" disabled={busy} className="sc-btn-primary px-4 py-2 disabled:opacity-50">{busy ? 'Collego…' : 'Collega Revolut'}</button>
              {editing && <button type="button" onClick={() => setEditing(false)} className="text-txt-muted underline text-xs">Annulla</button>}
            </div>
            <p className="text-xs text-txt-muted">
              Si crea nella <a href="https://developer.revolut.com/console/keys" target="_blank" rel="noreferrer" className="underline">Console API di Revolut</a>: «New», solo «Merchant»,
              con Orders e Webhooks su «Write» e Payments su «Read». Revolut la mostra una volta sola: copiala subito.
            </p>
            <p className="text-xs text-txt-muted">Si inserisce una volta sola e resta cifrata. Finché non c&rsquo;è, i messaggi restano come oggi, con il solo IBAN.</p>
          </form>
        )}
        {canEdit && data.ready && !editing && (
          <div className="flex gap-4 text-xs">
            <button onClick={() => setEditing(true)} className="underline text-txt-muted">Cambia chiave</button>
            <button disabled={busy} onClick={() => window.confirm('Scollegare Revolut? I link già mandati mostreranno solo l\u2019IBAN e la chiave salvata viene cancellata.') && run(() => client.post('/payments/disconnect'))} className="underline text-txt-muted">Scollega</button>
          </div>
        )}
      </div>
    </div>
  )
}
