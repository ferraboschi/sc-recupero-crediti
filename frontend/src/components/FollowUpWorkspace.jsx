import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import client from '../api/client'
import { fmtDate, fmtEur, invoiceLabel } from '../utils/messages'
import {
  CHANNELS, addDays, capital, composeFollowUp, countLabel, dayNumber, daysBetween, inDays, isHoliday, isWeekend,
  localDay, longDay, mondayOf, monthShort, previousContact, proposeStep, shortDay, shortNumbers, sumDue, todayIso,
  upcomingForMessage,
} from '../utils/steps'

// La scheda di lavoro del recupero: a sinistra le fatture, una riga ciascuna e
// tutte in vista; a destra cosa si fa adesso con quelle scelte e in che giorno
// si riprendono. I messaggi si COPIANO sempre: la piattaforma non li spedisce.

const API_CHANNEL = { whatsapp: 'whatsapp_copy', email: 'email_copy', telefono: 'phone' }
const DONE_LABEL = { whatsapp_link: 'WhatsApp', whatsapp_copy: 'WhatsApp', email_copy: 'Email', phone: 'Telefonata' }

const pickClass = (on) => `min-h-[44px] px-1.5 py-1 rounded-lg border text-[13px] leading-tight transition-colors ${on
  ? 'border-accent-teal bg-[#134e4a] text-[#ccfbf1] font-bold'
  : 'border-[#3b5166] bg-dark-surface text-slate-300 font-medium hover:border-accent-teal/60'}`

const quickClass = 'min-h-[40px] px-3 rounded-lg border border-[#3b5166] bg-dark-surface text-sm text-slate-300 hover:border-accent-teal'

const errorText = (err, fallback) => {
  const d = err?.response?.data?.detail
  return typeof d === 'string' ? d : fallback
}

function Lane({ step, today, onPick, onMove, onRemove, onHandover, onDone }) {
  const [moving, setMoving] = useState(null)
  const late = step.date < today
  const n = step.invoices.length
  const total = sumDue(step.invoices)
  const followUp = step.action_type === 'lawyer' && step.title.startsWith('Sentire')
  const on = step.whole_customer ? 'Su tutte le scadute del cliente' : `${n === 1 ? 'Sulla fattura' : `Sulle ${step.origin ? 'stesse ' : ''}${n}:`} ${shortNumbers(step.invoices)}`
  const link = 'text-[13px] underline underline-offset-2 min-h-[32px]'
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5" data-testid="lane">
      <div className={`px-3.5 py-3 rounded-[10px] bg-dark-surface border flex flex-col gap-1 ${step.origin ? 'border-[#2f5a45]' : 'border-dark-border'}`}>
        {step.origin ? (
          <>
            <span className="text-[13px] font-semibold text-[#86efac]">Fatto {shortDay(step.origin.date)}</span>
            <span className="font-semibold text-txt-primary">{step.origin.title}{step.whole_customer ? '' : ` su ${countLabel(n + step.paid_count)}`}</span>
            <span className="text-[13px] text-txt-secondary">
              {[n > 0 && `${step.paid_count ? 'Ancora aperte: ' : ''}${shortNumbers(step.invoices)}`, step.origin.mentioned && `Citate anche ${step.origin.mentioned}`, step.origin.note].filter(Boolean).join('. ')}
            </span>
          </>
        ) : (
          <>
            <span className="text-[13px] font-semibold text-txt-secondary">Finora</span>
            <span className="text-txt-secondary">Nessun contatto su queste fatture</span>
          </>
        )}
      </div>
      <div className={`px-3.5 py-3 rounded-[10px] border flex flex-col gap-1 ${late ? 'bg-accent-red/10 border-accent-red/60' : 'bg-[#17324a] border-[#3f7cb4]'}`}>
        <span className={`text-[13px] font-semibold ${late ? 'text-[#fca5a5]' : 'text-[#a8d0fb]'}`}>Da fare {shortDay(step.date)} ({inDays(daysBetween(today, step.date))})</span>
        <span className="font-semibold text-txt-primary">{step.title}</span>
        <span className="text-[13px] text-[#bdd0e2]">
          {on}{n ? `, ${fmtEur(total)}` : ''}{followUp ? '' : n === 1 ? ', se non risulta pagata' : ', se non risultano pagate'}
          {step.paid_count ? `. ${step.paid_count === 1 ? 'Una è già stata pagata' : `${step.paid_count} sono già state pagate`}` : ''}
          {step.note ? `. ${step.note}` : ''}
        </span>
        {moving !== null ? (
          <div className="flex items-center gap-2 flex-wrap pt-1">
            <input type="date" value={moving} min={today} onChange={(e) => setMoving(e.target.value)} aria-label="Nuovo giorno" className="px-2 py-1 rounded bg-dark-bg border border-dark-border text-sm text-txt-primary" />
            <button type="button" disabled={!moving} onClick={async () => { await onMove(step.id, moving); setMoving(null) }} className="sc-btn-primary text-xs disabled:opacity-50">Sposta</button>
            <button type="button" onClick={() => setMoving(null)} className={`${link} text-txt-secondary`}>Lascia com&rsquo;è</button>
          </div>
        ) : (
          <div className="flex items-center gap-4 flex-wrap pt-0.5">
            {step.action_type === 'lawyer' && !followUp && n > 0 && <button type="button" onClick={() => onHandover(step.invoices)} className={`${link} text-[#ccfbf1] font-semibold`}>Consegna ora</button>}
            {followUp
              ? <button type="button" onClick={() => onDone(step.id)} className={`${link} text-[#ccfbf1] font-semibold`}>Sentito, segna fatto</button>
              : <button type="button" onClick={() => onPick(step)} className={`${link} text-[#ccfbf1] font-semibold`}>{n === 1 ? 'Riprendila' : 'Riprendile'}</button>}
            <button type="button" onClick={() => setMoving(step.date)} className={`${link} text-[#a8d0fb]`}>Sposta</button>
            <button type="button" onClick={() => onRemove(step)} className={`${link} text-txt-secondary`}>Togli</button>
          </div>
        )}
      </div>
    </div>
  )
}

const isWorkable = (i) => i.status !== 'disputed' && !i.in_incasso

// Una riga = una fattura. Tutta la riga si clicca, e la scelta si vede.
function InvoiceRow({ inv, late, today, on, step, onToggle, onDownload, downloading }) {
  const days = inv.due_date ? daysBetween(inv.due_date, today) : null
  const last = inv.last_action_at ? `${DONE_LABEL[inv.last_channel] || (inv.stage === 'lawyer' ? 'Avvocato' : 'Contatto')} ${shortDay(localDay(inv.last_action_at))}` : ''
  const warn = inv.suspect_bounce ? 'Riaperta: verifica se l\u2019assegno è insoluto'
    : inv.in_incasso ? `In incasso, ${inv.paid_online ? 'pagata online' : inv.paid_via_bank ? 'bonifico' : 'assegno'}${inv.payment_pending_expected && !inv.paid_online ? ` atteso il ${fmtDate(inv.payment_pending_expected)}` : ''}`
      : inv.status === 'disputed' ? 'Contestata'
        : inv.bank_hint_note ? 'Bonifico da verificare' : ''
  const contacts = (
    <>
      {warn && <span className="block text-[#fcd34d]">{warn}</span>}
      {last && <span className="text-[#86efac]">{last}</span>}
      {last && step ? <span className="text-txt-secondary">, poi </span> : null}
      {step && <span className="text-[#a8d0fb]">{last ? step.title.toLowerCase() : step.title} {shortDay(step.date)}</span>}
    </>
  )
  const touched = warn || last || step
  return (
    <tr onClick={late ? () => onToggle(inv.id) : undefined} data-testid={late ? 'invoice-row' : 'invoice-row-later'}
      className={`border-t border-dark-border ${late ? 'cursor-pointer' : ''} ${on ? 'bg-[#143a3a] shadow-[inset_4px_0_0_#2dd4bf]' : late ? 'hover:bg-dark-surface' : ''}`}>
      <td className="w-10 sm:w-12 pl-3 sm:pl-4 align-middle">
        {late && <input type="checkbox" checked={on} onChange={() => onToggle(inv.id)} onClick={(e) => e.stopPropagation()} aria-label={`Fattura ${invoiceLabel(inv.invoice_number)}`} className="block w-[18px] h-[18px] accent-[#2dd4bf] [color-scheme:dark] cursor-pointer" />}
      </td>
      <th scope="row" className="px-2 py-2.5 text-left font-semibold text-txt-primary whitespace-nowrap">{invoiceLabel(inv.invoice_number)}</th>
      <td className="px-2 py-2.5 text-slate-300">
        <span className="whitespace-nowrap">{inv.due_date ? fmtDate(inv.due_date) : 'senza data'}</span>{' '}
        {days !== null && <span className={`whitespace-nowrap text-[13px] ${days > 60 ? 'text-[#fca5a5]' : days > 0 ? 'text-[#fcd34d]' : 'text-txt-secondary'}`}>{days > 0 ? `da ${countLabel(days, 'giorno', 'giorni')}` : inDays(-days)}</span>}
        {touched && <span className="sm:hidden block text-[13px]">{contacts}</span>}
      </td>
      <td className="px-2 py-2.5 pr-4 sm:pr-2 text-right font-semibold text-txt-primary tabular-nums whitespace-nowrap">{fmtEur(inv.amount_due)}</td>
      <td className="hidden sm:table-cell pl-4 pr-2 py-2.5 text-[13px]">
        {touched ? contacts : <span className="text-txt-secondary">{late ? 'Nessun contatto' : ''}</span>}
      </td>
      <td className="hidden sm:table-cell w-14 pr-3 text-right">
        <button type="button" onClick={(e) => { e.stopPropagation(); onDownload([inv]) }} disabled={!!downloading} title="Scarica la fattura in PDF" aria-label={`Scarica la fattura ${inv.invoice_number}`}
          className="w-9 h-9 inline-grid place-items-center rounded-lg text-txt-secondary hover:text-[#5eead4] hover:bg-dark-surface disabled:opacity-40">
          <DownloadIcon />
        </button>
      </td>
    </tr>
  )
}

// Alto quanto il testo: il messaggio si legge tutto, senza scorrere nel riquadro.
function AutoTextarea(props) {
  const ref = useRef(null)
  useLayoutEffect(() => {
    const fit = () => {
      const el = ref.current
      if (!el) return
      el.style.height = 'auto'
      el.style.height = `${el.scrollHeight + 2}px`
    }
    fit()
    window.addEventListener('resize', fit)
    return () => window.removeEventListener('resize', fit)
  }, [props.value])
  return <textarea ref={ref} rows={6} {...props} />
}

const DownloadIcon = () => (
  <svg aria-hidden="true" width="17" height="17" viewBox="0 0 18 18" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d="M9 2.5v9M5.5 8L9 11.5 12.5 8M3 15.5h12" /></svg>
)

// Gli allegati ci sono sempre: per le fatture scelte, o per tutte le scadute.
function Attachments({ invoices, all, onDownload, onSummary, downloading }) {
  const n = invoices.length
  if (!n) return null
  const button = 'min-h-[44px] px-3 rounded-lg border border-[#3b5166] bg-dark-surface text-sm font-medium text-txt-primary hover:border-accent-teal disabled:opacity-50 flex items-center justify-center gap-2'
  return (
    <div className="flex flex-col gap-2" data-testid="attachments">
      <h3 className="text-sm font-semibold text-txt-primary">{all ? 'Allegati di tutte le scadute' : 'Allegati'}</h3>
      <div className="grid grid-cols-2 gap-2">
        <button type="button" disabled={!!downloading} onClick={() => onDownload(invoices)} className={button}><DownloadIcon />{downloading === 'fatture' ? 'Scarico…' : n === 1 ? 'Fattura in PDF' : `${n} fatture in PDF`}</button>
        <button type="button" disabled={!!downloading} onClick={() => onSummary(invoices)} className={button}><DownloadIcon />{downloading === 'riepilogo' ? 'Scarico…' : 'Riepilogo in PDF'}</button>
      </div>
      <p className="text-xs text-txt-secondary">Copie di cortesia con gli importi di oggi. La fattura fiscale resta su FatturaPro.</p>
    </div>
  )
}

function DayPicker({ value, today, dues, onChange }) {
  const start = mondayOf(today)
  const [weeks, setWeeks] = useState(0)
  useEffect(() => {
    const k = Math.floor(daysBetween(start, value) / 7)
    setWeeks((w) => (k < w ? k : k > w + 2 ? k - 2 : w))
  }, [value, start])
  const first = addDays(start, weeks * 7)
  const arrow = 'h-8 px-2.5 rounded-lg text-[13px] text-txt-secondary hover:text-txt-primary disabled:opacity-30'
  return (
    <div>
      <div className="flex items-center justify-between mb-1">
        <button type="button" className={arrow} disabled={weeks === 0} onClick={() => setWeeks(Math.max(0, weeks - 3))}>&larr; Prima</button>
        <span className="text-[13px] text-slate-300">{capital(longDay(value))}</span>
        <button type="button" className={arrow} disabled={weeks > 45} onClick={() => setWeeks(weeks + 3)}>Dopo &rarr;</button>
      </div>
      <div className="grid grid-cols-7 gap-1">
        {['lun', 'mar', 'mer', 'gio', 'ven', 'sab', 'dom'].map((d) => <span key={d} className="text-center text-xs text-txt-secondary">{d}</span>)}
        {Array.from({ length: 21 }, (_, k) => {
          const d = addDays(first, k)
          const on = d === value, past = d <= today, due = dues[d] || 0, dim = isWeekend(d) || isHoliday(d)
          const tag = d === today ? 'oggi' : due ? `${due} scad.` : isHoliday(d) ? 'festa' : dayNumber(d) === 1 || k === 0 ? monthShort(d) : ''
          return (
            <button key={d} type="button" disabled={past} aria-pressed={on} aria-label={longDay(d)} onClick={() => onChange(d)}
              className={`h-[46px] rounded-lg border flex flex-col items-center justify-center gap-0.5 ${on ? 'bg-accent-teal border-accent-teal text-dark-bg'
                : d === today ? 'bg-dark-surface border-accent-green text-[#86efac]'
                  : past ? 'bg-dark-surface border-[#2c3f50] text-[#8093a5]'
                    : `${dim ? 'bg-dark-surface' : 'bg-[#1f3140]'} ${due ? 'text-[#fcd34d]' : dim ? 'text-[#93a5b5]' : 'text-txt-primary'} border-[#2c3f50] hover:border-accent-teal`}`}>
              <span className="text-sm font-semibold leading-none">{dayNumber(d)}</span>
              <span className="text-[10px] leading-none min-h-[10px]">{tag}</span>
            </button>
          )
        })}
      </div>
    </div>
  )
}

export default function FollowUpWorkspace({
  customerId, data, selected, onSelect, overdue, notDue, upcoming, readOnly = false,
  copyText, isTokenExpired, onChanged, onHandover, onCompleteStep, onMoveStep, onDownload, onSummary, downloading, moreActions, children,
}) {
  const navigate = useNavigate()
  const today = todayIso()
  const steps = useMemo(() => data.steps || [], [data])
  // Nell'elenco ci sono TUTTE le scadute; si sollecitano quelle non contestate né in incasso.
  const byDue = (a, b) => (a.due_date || '9999').localeCompare(b.due_date || '9999') || a.id - b.id
  const late = useMemo(() => [...overdue].sort(byDue), [overdue])
  const later = useMemo(() => [...notDue].sort(byDue), [notDue])
  const workable = useMemo(() => late.filter(isWorkable), [late])
  const chosen = useMemo(() => workable.filter((i) => selected.has(i.id)), [workable, selected])
  const others = useMemo(() => workable.filter((i) => !selected.has(i.id)), [workable, selected])
  const soon = useMemo(() => upcomingForMessage(upcoming, today), [upcoming, today])
  const selKey = [...selected].sort((a, b) => a - b).join(',')

  const [channel, setChannel] = useState('whatsapp')
  const [mention, setMention] = useState({ others: true, soon: true, detail: false })
  const [text, setText] = useState(null)
  const [note, setNote] = useState('')
  const [nextDate, setNextDate] = useState(null)
  const [nextType, setNextType] = useState(null)
  const [done, setDone] = useState(null)
  const panel = useRef(null)
  // Il riquadro si accorcia dopo la registrazione: la conferma resta in vista.
  useEffect(() => {
    if (done && panel.current?.getBoundingClientRect().top < 60) panel.current.scrollIntoView({ block: 'start' })
  }, [done])
  const [failed, setFailed] = useState(null)
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)

  // Cambiando le fatture, testo e passo si ricalcolano su quelle nuove.
  useEffect(() => { setText(null); setNextDate(null); setNextType(null); setDone(null); setFailed(null); setNote('') }, [selKey, customerId])

  const stepOf = (id) => steps.find((s) => s.whole_customer || s.invoices.some((i) => i.id === id))
  const uncovered = workable.filter((i) => !stepOf(i.id) && i.stage !== 'lawyer' && !i.suspect_bounce)
  const proposal = proposeStep(chosen, channel, today)
  const type = nextType || proposal.type
  const date = nextDate || proposal.date
  const nextLabel = proposal.labels[type]
  const n = chosen.length

  // Un link di pagamento per ogni sollecito: si prepara da solo quando si
  // scelgono le fatture; dopo la registrazione il prossimo è nuovo.
  const chosenKey = chosen.map((i) => i.id).join(',')
  const wantsLink = !!data.payment_links && !readOnly && !!CHANNELS[channel].message && n > 0 && !done
  const [link, setLink] = useState(null)
  const [linkRound, setLinkRound] = useState(0)
  useEffect(() => {
    if (!wantsLink) return undefined
    let stale = false            // la risposta di una selezione precedente non conta
    const arrive = (l) => !stale && setLink((old) => (old?.key === chosenKey && old.round === linkRound && old.url ? old : { ...l, key: chosenKey, round: linkRound }))
    const ask = setTimeout(() => {
      client.post('/payments/links', { customer_id: Number(customerId), invoice_ids: chosenKey.split(',').map(Number), channel }, { timeout: 15000 })
        .then((r) => arrive({ url: r.data.url, code: r.data.code }), () => arrive({}))
    }, 350)
    const giveUp = setTimeout(() => arrive({}), 9000)      // il testo parte comunque, con l'IBAN
    return () => { stale = true; clearTimeout(ask); clearTimeout(giveUp) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wantsLink, chosenKey, customerId, linkRound])
  const payLink = link?.key === chosenKey && link.round === linkRound ? link : null
  const linkPending = wantsLink && !payLink

  const message = useMemo(() => composeFollowUp({
    name: data.ragione_sociale, selected: chosen, others: mention.others ? others : [], upcoming: mention.soon ? soon : [], detail: mention.detail,
    payLink: wantsLink ? payLink?.url : null, today,
  }), [data.ragione_sociale, chosen, others, soon, mention, wantsLink, payLink?.url, today])
  const body = text ?? message
  const dues = soon.reduce((m, i) => ({ ...m, [i.due_date]: (m[i.due_date] || 0) + 1 }), {})

  const pickIds = (ids) => onSelect(new Set(ids))
  const flip = (id) => { const s = new Set(selected); if (s.has(id)) s.delete(id); else s.add(id); onSelect(s) }
  const free = workable.filter((i) => !i.suspect_bounce)
  const over60 = free.filter((i) => i.days_overdue > 60)
  const allOn = free.length > 0 && free.every((i) => selected.has(i.id))
  const rowProps = { today, onToggle: flip, onDownload, downloading }

  const register = async (payload) => {
    const ids = payload.invoices.map((i) => i.id)
    const next_step = { type: payload.type, date: payload.date }
    if (payload.channel === 'promemoria') {
      const r = await client.post(`/recovery/customers/${customerId}/steps`, { invoice_ids: ids, next_step, note: payload.note || null })
      return { next: r.data.next_action }
    }
    const r = await client.post(`/recovery/customers/${customerId}/solleciti`, {
      invoice_ids: ids, channel: API_CHANNEL[payload.channel], next_step, note: payload.note || null,
      mentioned_overdue: payload.others, mentioned_upcoming: payload.soon, payment_link: payload.linkCode || null,
    })
    setLinkRound((x) => x + 1)
    if (!r.data.registered) throw new Error(r.data.message || 'Nessuna fattura sollecitabile nella selezione')
    return { next: r.data.next_action, actionId: r.data.action_id, n: r.data.sollecito_n, already: !!r.data.already_registered_today }
  }

  const save = async (payload) => {
    setBusy(true)
    setFailed(null)
    try {
      const res = await register(payload)
      setDone({ ...payload, ...res })
      await onChanged()
    } catch (err) {
      console.error('Errore nella registrazione:', err)
      setFailed({ payload, detail: errorText(err, err?.response ? 'errore del server' : err.message) })
    } finally {
      setBusy(false)
    }
  }

  const flashCopied = () => { setCopied(true); setTimeout(() => setCopied(false), 2000) }
  const copyAgain = async () => {
    if (await copyText(done.body)) flashCopied()
    else alert('Il browser non ha permesso di copiare il testo.')
  }

  const confirm = async () => {
    if (!n || busy || linkPending) return
    if (isTokenExpired()) {
      alert('Sessione scaduta: effettua di nuovo l\u2019accesso prima di continuare, altrimenti il sollecito non verrebbe registrato.')
      window.location.reload()
      return
    }
    const isMessage = CHANNELS[channel].message
    const payload = {
      channel, invoices: chosen, type, date, note: note.trim(), label: nextLabel,
      others: isMessage && mention.others ? others.length : 0, soon: isMessage && mention.soon ? soon.length : 0,
    }
    if (isMessage) {
      payload.body = body
      payload.linkCode = payLink?.url && body.includes(payLink.url) ? payLink.code : null
      if (!(await copyText(body))) {
        // Il browser può negare gli appunti: resta la copia a mano.
        setFailed({ payload: data.excluded ? null : payload, manual: true, detail: 'il browser non ha permesso di copiare il testo. Copialo a mano dal riquadro' })
        return
      }
      if (data.excluded) {
        flashCopied()
        return
      }
    }
    await save(payload)
  }

  const undo = async () => {
    setBusy(true)
    try {
      if (done.actionId) await client.delete(`/recovery/customers/${customerId}/solleciti/${done.actionId}`)
      else await client.delete(`/recovery/customers/${customerId}/steps/${done.next.id}`)
      setDone(null)
      await onChanged()
    } catch (err) {
      alert(errorText(err, 'Annullamento non riuscito'))
    } finally {
      setBusy(false)
    }
  }

  const removeStep = async (step) => {
    if (!window.confirm(`Togliere dal calendario «${step.title}» del ${fmtDate(step.date)}?`)) return
    try {
      await client.delete(`/recovery/customers/${customerId}/steps/${step.id}`)
      await onChanged()
    } catch (err) {
      alert(errorText(err, 'Il promemoria non è stato tolto'))
    }
  }

  const hinted = chosen.filter((i) => i.bank_hint_note)
  const prev = previousContact(chosen, today)
  const todayDone = n > 0 && chosen.every((i) => i.sollecito_today)
  const dueStep = steps.find((s) => s.date <= today && s.invoices.some((i) => selected.has(i.id)))
  const context = todayDone
    ? `Già sollecitat${n === 1 ? 'a' : 'e'} oggi. Se confermi di nuovo, cambia solo il passo successivo.`
    : prev
      ? `${capital(shortDay(prev.day))}: ${DONE_LABEL[prev.channel] || 'contatto'} già fatto${prev.everyone ? '' : ' su una parte di queste'}. ${dueStep
        ? `${dueStep.date === today ? 'Oggi è il giorno' : 'È passato il giorno'} di: ${dueStep.title.toLowerCase()}. ${n === 1 ? 'Non risulta pagata' : 'Non risultano pagate'}.`
        : `Questo sarebbe il ${proposeStep(chosen, 'promemoria', today).labels.sollecito.toLowerCase()}.`}`
      : ''

  const mentionText = (o, s) => [o ? countLabel(o, 'scaduta', 'scadute') : '', s ? `${s} in scadenza` : ''].filter(Boolean).join(' e ')
  const nextText = (label, k) => `${label} ${k === 1 ? 'sulla stessa fattura, se non risulta pagata' : `sulle stesse ${k} fatture, se non risultano pagate`}.`
  const check = 'flex items-center gap-2.5 min-h-[32px] cursor-pointer text-sm text-txt-primary'
  const box = 'w-[18px] h-[18px] accent-[#2dd4bf] [color-scheme:dark] cursor-pointer'
  const confirmLabel = data.excluded ? (copied ? 'Copiato' : 'Copia il messaggio') : { whatsapp: 'Copia il messaggio e metti in calendario', email: 'Copia l\u2019email e metti in calendario', telefono: 'Registra e metti in calendario', promemoria: 'Metti in calendario' }[channel]
  const extraSelected = selected.size > n
  const attachments = (list, all = false) => <Attachments invoices={list} all={all} onDownload={onDownload} onSummary={onSummary} downloading={downloading} />

  return (
    <div id="lavoro" className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_400px] 2xl:grid-cols-[minmax(0,1fr)_440px] lg:grid-rows-[auto_1fr] gap-4 items-start">
      <div className="min-w-0 flex flex-col gap-4">
        {steps.length > 0 && (
          <section className="sc-card px-5 py-4 flex flex-col gap-3">
            <h2 className="text-base font-semibold text-txt-primary">A che punto siamo</h2>
            {steps.map((s) => (
              <Lane key={s.id} step={s} today={today} onPick={(x) => pickIds(x.whole_customer ? free.map((i) => i.id) : x.invoices.map((i) => i.id))}
                onMove={onMoveStep} onRemove={removeStep} onDone={(id) => onCompleteStep(id, 'contacted')}
                onHandover={(invs) => onHandover(invs.map((i) => i.id), workable.filter((w) => invs.some((i) => i.id === w.id)))} />
            ))}
            {uncovered.length > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-sm">
                <span className="text-[#fcd34d]">{countLabel(uncovered.length, 'fattura scaduta', 'fatture scadute')} senza un prossimo passo, {fmtEur(sumDue(uncovered))}</span>
                <button type="button" onClick={() => pickIds(uncovered.map((i) => i.id))} className="min-h-[44px] px-3.5 rounded-lg border border-[#3b5166] text-txt-primary hover:border-accent-teal">{uncovered.length === 1 ? 'Selezionala' : 'Selezionale'}</button>
              </div>
            )}
          </section>
        )}

        <section className="sc-card overflow-hidden" data-testid="invoice-list">
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2.5 px-5 py-3.5">
            <h2 className="text-base font-semibold text-txt-primary">{late.length ? `${countLabel(late.length, 'fattura scaduta', 'fatture scadute')}, ${fmtEur(sumDue(late))}` : 'Nessuna fattura scaduta'}</h2>
            {free.length > 1 && (
              <div className="flex flex-wrap gap-2">
                {over60.length > 0 && over60.length < free.length && <button type="button" onClick={() => pickIds(over60.map((i) => i.id))} className={quickClass}>Oltre 60 giorni</button>}
                <button type="button" onClick={() => pickIds(allOn ? [] : free.map((i) => i.id))} className={quickClass}>{allOn ? 'Togli tutte' : 'Seleziona tutte'}</button>
              </div>
            )}
          </div>
          {late.length + later.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead><tr className="text-xs text-txt-secondary border-t border-dark-border bg-dark-surface">
                  <th className="w-10 sm:w-12"><span className="sr-only">Scelta</span></th>
                  <th scope="col" className="text-left px-2 py-2 font-medium">Fattura</th>
                  <th scope="col" className="text-left px-2 py-2 font-medium">Scadenza</th>
                  <th scope="col" className="text-right px-2 pr-4 sm:pr-2 py-2 font-medium">Da pagare</th>
                  <th scope="col" className="hidden sm:table-cell text-left pl-4 pr-2 py-2 font-medium">Contatti</th>
                  <th scope="col" className="hidden sm:table-cell w-14 text-right pr-4 py-2 font-medium">PDF</th>
                </tr></thead>
                <tbody>
                  {late.map((i) => <InvoiceRow key={i.id} inv={i} late on={selected.has(i.id)} step={stepOf(i.id)} {...rowProps} />)}
                  {later.length > 0 && (
                    <tr className="border-t border-dark-border bg-dark-surface">
                      <td colSpan={6} className="px-5 py-2 text-[13px] font-semibold text-slate-300">Non ancora scadute: {later.length}, per {fmtEur(sumDue(later))}</td>
                    </tr>
                  )}
                  {later.map((i) => <InvoiceRow key={i.id} inv={i} {...rowProps} />)}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>

      <aside ref={panel} aria-label="Azione sulle fatture selezionate" data-testid="step-panel"
        className="lg:col-start-2 lg:row-start-1 lg:row-span-2 scroll-mt-4 bg-dark-card border border-[#2c7a72] rounded-xl">
        {done ? (
          <div className="p-5 flex flex-col gap-3.5" data-testid="step-done">
            <h2 className="text-lg font-semibold text-[#86efac]">{done.channel === 'promemoria' ? 'Messo in calendario' : 'Registrato e messo in calendario'}</h2>
            {done.channel !== 'promemoria' && (
              <div className="px-3.5 py-3 rounded-[10px] bg-dark-surface border border-[#2f5a45]">
                <p className="text-[13px] font-semibold text-[#86efac]">Fatto oggi</p>
                <p className="text-txt-primary">{CHANNELS[done.channel].label} su {countLabel(done.invoices.length)} ({shortNumbers(done.invoices)}){mentionText(done.others, done.soon) ? `, con un cenno ad altre ${mentionText(done.others, done.soon)}` : ''}.</p>
              </div>
            )}
            {done.next?.scheduled_date && (
              <div className="px-3.5 py-3 rounded-[10px] bg-[#17324a] border border-[#3f7cb4]">
                <p className="text-[13px] font-semibold text-[#a8d0fb]">{capital(longDay(done.next.scheduled_date))}</p>
                <p className="text-txt-primary">{nextText(done.next.title || done.label, done.invoices.length)}</p>
              </div>
            )}
            {done.body && (
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-sm">
                <span className="text-slate-300">{done.channel === 'whatsapp' ? 'Testo copiato: incollalo nella chat.' : 'Testo copiato: incollalo nell\u2019email.'}</span>
                <button type="button" onClick={copyAgain} className="min-h-[36px] text-accent-teal underline underline-offset-2">{copied ? 'Copiato' : 'Copia di nuovo'}</button>
              </div>
            )}
            {attachments(done.invoices)}
            <p className="text-sm text-txt-secondary">Se {done.invoices.length === 1 ? 'la paga' : 'le pagano'} prima, il promemoria si chiude da solo.{done.invoices.length > 1 ? ' Se ne pagano una parte, resta solo per le altre.' : ''}</p>
            <button type="button" onClick={() => navigate(`/attivita?giorno=${done.next?.scheduled_date || today}`)} className="min-h-[44px] rounded-lg bg-accent-teal text-dark-bg font-semibold hover:brightness-110">Vedi nel calendario</button>
            <div className="grid grid-cols-2 gap-2">
              <button type="button" onClick={() => pickIds([])} className="min-h-[44px] rounded-lg border border-[#3b5166] text-txt-primary hover:border-accent-teal">Scegli altre fatture</button>
              {!done.already && <button type="button" onClick={undo} disabled={busy} className="min-h-[44px] rounded-lg border border-[#3b5166] text-txt-secondary hover:text-txt-primary disabled:opacity-50">Annulla</button>}
            </div>
          </div>
        ) : !n ? (
          <div className="p-5 flex flex-col gap-2">
            <h2 className="text-lg font-semibold text-txt-primary">{extraSelected ? `${countLabel(selected.size)} ${selected.size === 1 ? 'selezionata' : 'selezionate'}` : 'Nessuna fattura selezionata'}</h2>
            <p className="text-sm text-txt-secondary">{extraSelected ? 'Non sono da sollecitare: sono in incasso, contestate o non ancora scadute.' : 'Clicca nell\u2019elenco le fatture da sollecitare: qui compare il messaggio pronto e scegli quando riprenderle.'}</p>
            {extraSelected && <div className="pt-2">{moreActions}</div>}
            {!extraSelected && free.length > 1 && <button type="button" onClick={() => pickIds(free.map((i) => i.id))} className="min-h-[44px] mt-1 rounded-lg border border-accent-teal text-[#ccfbf1] font-semibold hover:bg-[#143a3a]">Seleziona tutte e {free.length}</button>}
            <div className="pt-2">{extraSelected ? attachments(late.filter((i) => selected.has(i.id))) : attachments(late, true)}</div>
          </div>
        ) : (
          <div className="px-5 py-[18px] flex flex-col gap-[18px]">
              <div className="flex flex-col gap-2">
                <h2 className="text-lg font-semibold text-txt-primary">{countLabel(n)}, {fmtEur(sumDue(chosen))}</h2>
                <p className="-mt-1.5 text-sm text-[#99f6e4]">{shortNumbers(chosen)}</p>
                {context && <p className="px-3 py-2.5 rounded-lg bg-[#17324a] text-sm text-[#d6e6f7]">{context}</p>}
                {hinted.length > 0 && <p className="px-3 py-2.5 rounded-lg bg-accent-amber/15 text-sm text-[#fcd34d]">Bonifico recente da verificare per {shortNumbers(hinted)}: controlla prima di sollecitare, {hinted.length === 1 ? 'potrebbe essere già pagata' : 'potrebbero essere già pagate'}.</p>}
                {data.excluded && <p className="px-3 py-2.5 rounded-lg bg-accent-amber/15 text-sm text-accent-amber">Cliente escluso dal recupero: puoi copiare il messaggio, ma non si registra nulla.</p>}
              </div>

              <div className="flex flex-col gap-2">
                <h3 className="text-sm font-semibold text-txt-primary">Cosa fai adesso</h3>
                <div className="grid grid-cols-2 sm:grid-cols-[1fr_.8fr_1.05fr_1.2fr] gap-1.5">
                  {Object.entries(CHANNELS).map(([k, c]) => (
                    <button key={k} type="button" aria-pressed={channel === k} onClick={() => { setChannel(k); setText(null); setNextDate(null); setNextType(null) }} className={pickClass(channel === k)}>{c.label}</button>
                  ))}
                </div>
              </div>

              {CHANNELS[channel].message ? (
                <div className="flex flex-col gap-1.5">
                  <h3 className="text-sm font-semibold text-txt-primary">{channel === 'email' ? 'Cosa dice l\u2019email' : 'Cosa dice il messaggio'}</h3>
                  {others.length > 0 && <label className={check}><input type="checkbox" className={box} checked={mention.others} onChange={() => { setText(null); setMention({ ...mention, others: !mention.others }) }} />{others.length === 1 ? 'Segnala l\u2019altra scaduta' : `Segnala le altre ${others.length} scadute`}</label>}
                  {soon.length > 0 && <label className={check}><input type="checkbox" className={box} checked={mention.soon} onChange={() => { setText(null); setMention({ ...mention, soon: !mention.soon }) }} />{soon.length === 1 ? 'Segnala quella in scadenza' : `Segnala le ${soon.length} in scadenza`}</label>}
                  {((mention.others && others.length > 0) || (mention.soon && soon.length > 0)) && <label className={check}><input type="checkbox" className={box} checked={mention.detail} onChange={() => { setText(null); setMention({ ...mention, detail: !mention.detail }) }} />Elencale una per una</label>}
                  <AutoTextarea value={body} onChange={(e) => setText(e.target.value)} aria-label="Testo del messaggio" className="w-full px-3 py-2.5 rounded-lg bg-dark-bg border border-[#3b5166] text-[13px] leading-relaxed text-txt-primary resize-none overflow-hidden" />
                  {text !== null && text !== message && <button type="button" onClick={() => setText(null)} className="self-start text-[13px] text-accent-teal underline underline-offset-2">Rimetti il testo proposto</button>}
                  {wantsLink && payLink && !payLink.url && <p className="text-[13px] text-[#fcd34d]">Il link di pagamento non è arrivato: nel testo c&rsquo;è solo l&rsquo;IBAN. <button type="button" onClick={() => setLinkRound((x) => x + 1)} className="underline underline-offset-2">Riprova</button></p>}
                </div>
              ) : (
                <label className="flex flex-col gap-1.5 text-sm font-semibold text-txt-primary">{channel === 'telefono' ? 'Cosa vi siete detti' : 'Nota per quel giorno'}
                  <textarea value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} rows={3} placeholder={channel === 'telefono' ? 'Facoltativo: la ritrovi nel calendario' : 'Facoltativo'} className="w-full px-3 py-2.5 rounded-lg bg-dark-bg border border-[#3b5166] text-sm font-normal text-txt-primary resize-y" />
                </label>
              )}

              {attachments(chosen)}

              <div className="flex flex-col gap-2">
                <h3 className="text-sm font-semibold text-txt-primary">E poi, {n === 1 ? 'sulla stessa fattura' : `sulle stesse ${n} fatture`}</h3>
                <div className="grid grid-cols-3 gap-1.5">
                  {['sollecito', 'telefonata', 'avvocato'].map((k) => (
                    <button key={k} type="button" aria-pressed={type === k} onClick={() => setNextType(k)} className={pickClass(type === k)}>{k === 'avvocato' ? 'Avvocato' : proposal.labels[k]}</button>
                  ))}
                </div>
                <DayPicker value={date} today={today} dues={dues} onChange={setNextDate} />
              </div>

              <div className="flex flex-col gap-2.5 border-t border-dark-border pt-4">
              {failed && (
                <div className="px-3 py-2.5 rounded-lg border border-accent-red/60 bg-accent-red/10 text-sm text-[#fca5a5]" role="alert">
                  {failed.manual ? 'Non ancora registrato' : 'Non registrato'}: {failed.detail}.
                  {failed.payload && !failed.manual && CHANNELS[failed.payload.channel].message && ' Il messaggio è già stato copiato: non rimandarlo, riprova solo la registrazione.'}
                  {failed.payload && <button type="button" disabled={busy} onClick={() => save(failed.payload)} className="block mt-1.5 font-semibold underline underline-offset-2">{failed.manual ? 'L\u2019ho copiato, registra' : 'Riprova la registrazione'}</button>}
                </div>
              )}
              <p className="text-sm text-slate-300">
                <strong className="text-txt-primary">Oggi:</strong> {channel === 'promemoria' ? 'nessun contatto, solo un promemoria.' : `${CHANNELS[channel].label} su ${countLabel(n)}, ${fmtEur(sumDue(chosen))}.`}<br />
                <strong className="text-txt-primary">{capital(longDay(date))}:</strong> {nextText(nextLabel.toLowerCase(), n)}
              </p>
              <button type="button" onClick={confirm} disabled={busy || linkPending || readOnly || (data.excluded && !CHANNELS[channel].message)} className="min-h-[48px] rounded-lg bg-accent-teal text-dark-bg font-bold hover:brightness-110 disabled:opacity-50" data-testid="step-confirm">
                {busy ? 'Registro…' : confirmLabel}
              </button>
              {readOnly && <p className="text-xs text-txt-secondary">Il tuo accesso è di sola lettura.</p>}
              </div>

              {moreActions && (
                <details>
                  <summary className="cursor-pointer text-sm text-txt-secondary hover:text-txt-primary">Altro: assegno, avvocato subito</summary>
                  <div className="pt-3">{moreActions}</div>
                </details>
              )}
          </div>
        )}
      </aside>

      {/* Sotto l'elenco, di fianco al riquadro (sul telefono: dopo il riquadro). */}
      {children && <div className="flex flex-col gap-4 min-w-0">{children}</div>}
    </div>
  )
}
