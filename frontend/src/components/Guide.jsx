import PhotoHelper, { preparePhoto } from './PhotoHelper'
import ChatPhotoPicker from './ChatPhotoPicker'
import ItineraryOffer from './ItineraryOffer'
import React, { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Bot, Camera, ChevronDown, ExternalLink, Globe2, LoaderCircle, MessageCircle, SendHorizontal, ShieldCheck, Sparkles, Trash2 } from 'lucide-react'
import { api } from '../api'
import { errorText, useI18n } from '../i18n'
import { MESSAGES } from '../messages'
import { ErrorNote } from './Common'
import { getSession } from './Account'
import { likelyPaymentNumber, scrubPaymentNumber } from '../paymentSafety'
import { isCompatibleTripPlan } from '../tripValidation'
import { conversationLanguage, inferChatLanguage } from '../chatLanguage'
import { attractionMapUrl, downloadItinerary, itineraryDayPurpose } from '../itineraryExport'

function restoredConsultation() {
  // The pair must be validated together before the app shows restored days.
  try {
    const state = JSON.parse(sessionStorage.getItem('masr-guide-consult-state-v2') || 'null')
    const plan = JSON.parse(sessionStorage.getItem('masr-guide-consult-plan-v2') || 'null')
    return isCompatibleTripPlan(state, plan) ? { state, plan } : { state: null, plan: null }
  } catch { return { state: null, plan: null } }
}

const MODES = ['gemini-search-grounded', 'gemini-search-unverified', 'gemini-rag-no-live-citations', 'restaurant-search-unverified', 'llm-rag', 'openai-rag', 'gemini-rag', 'gemini-configured', 'openai-configured', 'local-planner', 'gemini-intent+local-planner', 'openai-intent+local-planner', 'gemini-dialogue+local-planner', 'openai-dialogue+local-planner', 'llm-configured', 'provider-error', 'offline-preview', 'local-assistant', 'offline-fallback', 'needs-clarification', 'hotel-editorial', 'hotel-gemini-assisted', 'hotel-openai-assisted', 'hotel-guide-limited', 'restaurant-guide-limited', 'unsupported-destination', 'trip-saved', 'needs-authentication']
const GEMINI_RESPONSE_MODES = new Set(['gemini-search-grounded', 'gemini-rag-no-live-citations', 'gemini-rag', 'gemini-dialogue+local-planner', 'hotel-gemini-assisted', 'gemini-photo'])
const OPENAI_RESPONSE_MODES = new Set(['openai-rag', 'openai-dialogue+local-planner', 'hotel-openai-assisted'])
const AI_CONFIGURED_MODES = new Set(['gemini-configured', 'openai-configured', 'llm-configured'])
const REFERENCE_LABELS = {
  Arabic: MESSAGES.ar['guide.refs'],
  English: MESSAGES.en['guide.refs'],
  French: 'Liens de référence',
}

export default function Guide({ prompt, setPrompt, composeFocusKey = 0, messages, setMessages, language, setLanguage, guideMode, setGuideMode, openTrip, onNavigate, initialConnection = null, home = false }) {
  const { t, lang, cityNameAr } = useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [photoOpen, setPhotoOpen] = useState(false)
  const [photoDraft, setPhotoDraft] = useState('')
  const [photoConsent, setPhotoConsent] = useState(false)
  const [photoPreparing, setPhotoPreparing] = useState(false)
  const [sentPhoto, setSentPhoto] = useState(null)
  const [savedConversations, setSavedConversations] = useState([])
  const [selectedConversation, setSelectedConversation] = useState('')
  const [currentConversation, setCurrentConversation] = useState(null)
  const [currentConversationVersion, setCurrentConversationVersion] = useState(null)
  const [cloudStatus, setCloudStatus] = useState('')
  const [connection, setConnection] = useState(initialConnection)
  useEffect(() => {
    if (!messages.length) return
    let active = true
    api('/health').then(data => { if (active) setConnection(data.gemini_connection || null) }).catch(() => {})
    return () => { active = false }
  }, [guideMode, messages.length])
  useEffect(() => {
    if (connection?.state !== 'verified' || !connection.checked_at) return
    const delay = Math.max(0, new Date(connection.checked_at).getTime() + 900000 - Date.now())
    const timer = setTimeout(() => setConnection(previous => ({ ...previous, state: 'stale' })), delay)
    return () => clearTimeout(timer)
  }, [connection])
  const [restored] = useState(restoredConsultation)
  const [tripState, setTripState] = useState(restored.state)
  const [itinerary, setItinerary] = useState(restored.plan)
  const [partnerOffers, setPartnerOffers] = useState([])
  const hasItinerary = Boolean(itinerary)
  useEffect(() => {
    if (!hasItinerary) return
    let active = true
    api('/partner-offers?itinerary_only=true')
      .then(data => { if (active) setPartnerOffers(data.offers || []) })
      .catch(() => { if (active) setPartnerOffers([]) })
    return () => { active = false }
  }, [hasItinerary])
  // Match only explicit catalogue placements, once per trip. The planner data stays independent.
  const firstVisit = new Map()
  for (const day of itinerary?.days || []) {
    if (day.travel) continue
    for (const { place } of day.stops) {
      if (!firstVisit.has(place.id)) firstVisit.set(place.id, day.day)
    }
  }
  const offersByDay = new Map()
  for (const offer of partnerOffers) {
    const day = firstVisit.get(offer.itinerary_place_id)
    if (day === undefined) continue
    const offers = offersByDay.get(day) || []
    if (offers.length < 2) offersByDay.set(day, [...offers, offer])
  }
  const messagesRef = useRef(null)
  const promptInputRef = useRef(null)
  useEffect(() => {
    const log = messagesRef.current
    if (log) log.scrollTop = log.scrollHeight
  }, [messages, busy])
  const mode = MODES.includes(guideMode) || GEMINI_RESPONSE_MODES.has(guideMode) ? guideMode : 'offline-preview'
  const serviceState = mode === 'provider-error' ? 'error'
    : mode === 'offline-fallback' ? 'fallback'
    : GEMINI_RESPONSE_MODES.has(mode) ? 'gemini'
    : OPENAI_RESPONSE_MODES.has(mode) ? 'openai'
    : mode === 'llm-rag' ? 'ai'
    : AI_CONFIGURED_MODES.has(mode) ? 'configured'
    : ['local-planner', 'gemini-intent+local-planner', 'openai-intent+local-planner'].includes(mode) ? 'planner'
    : 'local'
  const answerArabic = language === 'Arabic'
  const answerCity = city => answerArabic ? cityNameAr(city) : city
  useEffect(() => {
    if (prompt === t('guide.planningPrompt')) promptInputRef.current?.focus()
  }, [prompt, t])
  useEffect(() => {
    if (composeFocusKey > 0) promptInputRef.current?.focus()
  }, [composeFocusKey])

  const submitQuestion = async question => {
    if (busy || question.length < 2) return
    if (likelyPaymentNumber(question)) {
      setPrompt('')
      setError(lang === 'ar'
        ? 'لحماية بياناتك، لا ترسل رقم بطاقة بنكية في الشات. لا توجد مدفوعات مباشرة هنا.'
        : 'For your safety, do not enter card numbers in chat. Payments are not processed here.')
      return
    }
    const responseLanguage = inferChatLanguage(question, language)
    if (responseLanguage !== language) setLanguage(responseLanguage)
    const history = messages.map(m => ({ role: m.role, content: scrubPaymentNumber(m.text.slice(0, 1500)) })).slice(-8)
    setMessages(m => [...m, { role: 'user', text: question }]); setPrompt(''); setBusy(true); setError('')
    try {
      const result = await api('/consult', { method: 'POST', token: getSession()?.token, body: { message: question, language: responseLanguage, history, trip_state: tripState } })
      if (result.trip_state && result.itinerary) {
        if (!isCompatibleTripPlan(result.trip_state, result.itinerary)) {
          throw new Error('The assistant returned an invalid trip. Your previous trip is unchanged.')
        }
        setTripState(result.trip_state); setItinerary(result.itinerary)
        try {
          sessionStorage.setItem('masr-guide-consult-state-v2', JSON.stringify(result.trip_state))
          sessionStorage.setItem('masr-guide-consult-plan-v2', JSON.stringify(result.itinerary))
        } catch { /* private browsing */ }
      }
      if (result.saved_trip_id) setCloudStatus(lang === 'ar' ? 'تم حفظ الرحلة في حسابك ويمكنك العثور عليها من صفحة حسابي.' : 'Your trip was saved and is available in My Account.')
      setMessages(m => [...m, { role: 'assistant', text: result.answer, sources: result.sources, mode: result.mode, grounding: result.grounding, responseLanguage }])
      setGuideMode(result.mode)
    } catch (err) {
      // A failed request must not leave an unanswered user turn in the LLM history.
      setMessages(m => m.at(-1)?.role === 'user' && m.at(-1).text === question ? m.slice(0, -1) : m)
      setPrompt(p => p.trim() ? p : question)
      setError(errorText(err, t))
      if (['llm-configured', 'llm-rag', 'openai-configured', 'openai-rag', 'gemini-configured', 'gemini-rag', 'gemini-search-grounded', 'gemini-search-unverified'].includes(guideMode)) setGuideMode('provider-error')
    } finally { setBusy(false) }
  }
  const cloudToken = () => {
    const session = getSession()
    if (!session?.token) {
      setCloudStatus(lang === 'ar' ? 'سجّل الدخول لحفظ الرحلة أو المحادثة في حسابك. مسودتك موجودة في هذه الجلسة.' : 'Sign in to save your itinerary or conversation to your account. Your draft is kept in this session.')
      return null
    }
    return session.token
  }
  const refreshConversations = async () => {
    const token = cloudToken()
    if (!token) return
    try {
      const data = await api('/my/conversations', { token })
      setSavedConversations(data.conversations || [])
      setSelectedConversation(previous => previous || data.conversations?.[0]?.id || '')
      setCloudStatus('')
    } catch (err) { setCloudStatus(errorText(err, t)) }
  }
  const saveConversation = async () => {
    const token = cloudToken()
    if (!token || !messages.length || busy) return
    const record = {
      title: (messages.find(m => m.role === 'user')?.text || 'My Egypt conversation').slice(0, 110),
      messages: messages.slice(-100).map(m => ({ role: m.role, text: scrubPaymentNumber(m.text.slice(0, 1500)) })),
      trip_state: tripState,
      itinerary
    }
    try {
      const result = await api(currentConversation ? `/my/conversations/${currentConversation}` : '/my/conversations',
        { token, method: currentConversation ? 'PUT' : 'POST', body: record, ifMatch: currentConversation ? currentConversationVersion : undefined })
      if (!currentConversation) setCurrentConversation(result.id)
      if (result.updated_at) setCurrentConversationVersion(result.updated_at)
      setCloudStatus(lang === 'ar' ? 'تم حفظ المحادثة في حسابك.' : 'Conversation saved to your account.')
      const list = await api('/my/conversations', { token })
      setSavedConversations(list.conversations || [])
      if (!currentConversation) setSelectedConversation(result.id)
    } catch (err) { setCloudStatus(errorText(err, t)) }
  }
  const restoreConversation = async () => {
    const token = cloudToken()
    if (!token || !selectedConversation || busy) return
    try {
      const data = await api(`/my/conversations/${selectedConversation}`, { token })
      setMessages((data.messages || []).map(m => ({ role: m.role, text: m.text })))
      setLanguage(conversationLanguage(data.messages || [], language))
      const valid = isCompatibleTripPlan(data.trip_state, data.itinerary)
      const hasTrip = Boolean(data.trip_state || data.itinerary)
      setTripState(valid ? data.trip_state : null); setItinerary(valid ? data.itinerary : null)
      setCurrentConversation(data.id)
      setCurrentConversationVersion(data.updated_at)
      if (valid) sessionStorage.setItem('masr-guide-consult-state-v2', JSON.stringify(data.trip_state))
      else sessionStorage.removeItem('masr-guide-consult-state-v2')
      if (valid) sessionStorage.setItem('masr-guide-consult-plan-v2', JSON.stringify(data.itinerary))
      else sessionStorage.removeItem('masr-guide-consult-plan-v2')
      setCloudStatus(hasTrip && !valid
        ? (lang === 'ar' ? 'تم استرجاع النص، لكن بيانات الرحلة القديمة غير متوافقة ولم يتم تشغيلها.' : 'Messages restored. An outdated itinerary was not loaded for safety.')
        : (lang === 'ar' ? 'تم استرجاع المحادثة.' : 'Conversation restored.'))
    } catch (err) { setCloudStatus(errorText(err, t)) }
  }
  const deleteConversation = async () => {
    const token = cloudToken()
    if (!token || !selectedConversation || busy) return
    try {
      await api(`/my/conversations/${selectedConversation}`, { token, method: 'DELETE' })
      if (currentConversation === selectedConversation) { setCurrentConversation(null); setCurrentConversationVersion(null) }
      setSelectedConversation('')
      const list = await api('/my/conversations', { token })
      setSavedConversations(list.conversations || [])
      setSelectedConversation(list.conversations?.[0]?.id || '')
      setCloudStatus(lang === 'ar' ? 'تم حذف المحادثة المحفوظة.' : 'Saved conversation deleted.')
    } catch (err) { setCloudStatus(errorText(err, t)) }
  }
  const removePhoto = () => { setPhotoDraft(''); setPhotoConsent(false); setError('') }
  const closePhoto = () => { removePhoto(); setPhotoOpen(false) }
  const choosePhoto = async file => {
    removePhoto()
    setPhotoPreparing(true)
    try {
      setPhotoDraft(await preparePhoto(file))
      promptInputRef.current?.focus()
    } catch {
      setError(lang === 'ar' ? 'اختَر صورة JPG أو PNG أو WebP بحجم أقل من 10 ميجابايت.' : 'Choose a JPG, PNG or WebP image under 10 MB.')
    } finally { setPhotoPreparing(false) }
  }
  const sendDraft = async () => {
    if (busy || photoPreparing) return
    const question = prompt.trim()
    if (!photoDraft) return submitQuestion(question)
    if (!photoConsent) return
    if (likelyPaymentNumber(question)) {
      setError(lang === 'ar' ? 'احذف بيانات الدفع من سؤالك قبل إرسال الصورة.' : 'Remove payment details from your question before sending the photo.')
      return
    }
    const replyLanguage = question ? inferChatLanguage(question, language) : language
    if (replyLanguage !== language) setLanguage(replyLanguage)
    setBusy(true)
    setError('')
    try {
      const result = await api('/photo-helper/ask', {
        method: 'POST',
        body: { image_base64: photoDraft, provider_consent: true, question, language: replyLanguage },
      })
      if (typeof result.answer !== 'string' || !result.answer.trim()) throw new Error('Empty photo response')
      const label = { Arabic: 'صورة مرفقة', English: 'Attached photo', French: 'Photo jointe' }[replyLanguage]
      const turn = { role: 'user', text: question ? `${label}: ${question}` : label }
      setSentPhoto({ turn, image: photoDraft })
      setMessages(previous => [...previous, turn, { role: 'assistant', text: result.answer, mode: result.mode, responseLanguage: replyLanguage }])
      setGuideMode(result.mode)
      setPrompt('')
      closePhoto()
    } catch (err) {
      setError(err.status === 503
        ? (lang === 'ar' ? 'المرشد مش قادر يحلل الصور حاليًا.' : 'The guide cannot analyze photos right now.')
        : err.status === 422
          ? (lang === 'ar' ? 'راجع الصورة واحذف أي بيانات دفع من السؤال.' : 'Check the image and remove any payment details from the question.')
          : err.status === 502 || (!err.status && !err.code)
            ? (lang === 'ar' ? 'تعذر تحليل الصورة. جرّب مرة تانية.' : 'The guide could not analyze the photo. Try again.')
            : errorText(err, t))
    } finally { setBusy(false) }
  }
  const send = e => { e.preventDefault(); return sendDraft() }
  const clearChat = () => {
    closePhoto(); setSentPhoto(null)
    setMessages([]); setPrompt(''); setError(''); setTripState(null); setItinerary(null); setCurrentConversation(null); setCurrentConversationVersion(null); setCloudStatus('')
    try { sessionStorage.removeItem('masr-guide-consult-state-v2'); sessionStorage.removeItem('masr-guide-consult-plan-v2') } catch { /* private browsing */ }
  }
  const saveTrip = () => {
    if (!itinerary) return
    try {
      const payload = { ...itinerary, _request: null }
      sessionStorage.setItem('masr-guide-draft-v1', JSON.stringify(payload))
      openTrip?.()
    } catch { setError(lang === 'ar' ? 'تعذر حفظ الرحلة داخل المتصفح.' : 'Unable to save this itinerary locally.') }
  }
  // Explicit one-click cloud save. This uses the same ownership-enforcing API as
  // My Account and never pretends that browser storage is a server-side save.
  const saveTripToAccount = async () => {
    if (!itinerary || busy) return
    const token = cloudToken()
    if (!token) return
    try {
      const days = itinerary.days.length
      await api('/my/trips', {
        method: 'POST', token,
        body: {
          title: (lang === 'ar' ? `رحلتي في مصر - ${days} يوم` : `My Egypt trip - ${days} days`),
          itinerary
        }
      })
      setCloudStatus(lang === 'ar' ? 'تم حفظ الرحلة في حسابك. يمكنك عرضها من صفحة حسابي.' : 'Itinerary saved to your account. View it in My Account.')
    } catch (err) {
      setCloudStatus(errorText(err, t))
    }
  }
  const exportTrip = () => {
    if (itinerary) downloadItinerary(itinerary, { arabic: answerArabic, cityName: answerCity, dayOverrides: tripState?.day_overrides })
  }

  return (
    <main className={`page-wrap container guide-page ${home ? 'mg-guide-home' : ''}`}>
      <div className="page-intro">
        <span className="eyebrow">{home ? (lang === 'ar' ? 'مساعدك السياحي الشخصي' : 'YOUR PERSONAL TRAVEL COMPANION') : t('guide.eyebrow')}</span>
        <h1>{home ? (lang === 'ar' ? 'اكتشف مصر بطريقتك.' : 'Discover Egypt, your way.') : <>{t('guide.h1a')} <em>{t('guide.h1b')}</em></>}</h1>
        <p>{home ? (lang === 'ar' ? 'اسأل عن أي مكان في مصر، وخطط رحلتك مع مساعدك الذكي بسهولة.' : 'Ask about Egypt, discover places and plan your trip with your personal AI guide.') : t('guide.p')}</p>
      </div>
      <div className="guide-grid">
        <section className="chat-panel">
          <header className="chat-header">
            <span className="bot-avatar"><Bot size={21} /></span>
            <div>
              <h2>{t('guide.name')}</h2>
              <span><span className={`status-dot ${['ai', 'gemini', 'openai'].includes(serviceState) ? 'ready' : ''}`} />{serviceState === 'configured' && mode === 'gemini-configured' && connection?.state === 'verified' ? (lang === 'ar' ? 'Gemini متصل مؤخرًا · الرد التالي لم يُختبر بعد' : 'Gemini recently connected · next response not yet checked') : serviceState === 'configured' && mode === 'gemini-configured' && connection?.state === 'unavailable' ? (lang === 'ar' ? 'Gemini مُعدّ · آخر محاولة اتصال فشلت' : 'Gemini configured · last connection attempt failed') : t(`guide.availability.${serviceState}`)}</span>
            </div>
            <button type="button" className="chat-clear" onClick={clearChat} disabled={busy || photoPreparing || (!messages.length && !prompt && !itinerary && !photoDraft)} aria-label={t('guide.clear')} title={t('guide.clear')}><Trash2 size={16} />{t('guide.clear')}</button>
            <label className="lang-picker"><Globe2 size={17} />
              <select aria-label={t('guide.langAria')} value={language} onChange={e => setLanguage(e.target.value)}>
                {['English', 'Arabic', 'French'].map(l => <option key={l} value={l}>{t(`guide.lang.${l}`)}</option>)}
              </select><ChevronDown size={14} />
            </label>
          </header>
          <div className="chat-messages" ref={messagesRef} role="log" aria-label={t('guide.conversation')} aria-live="polite" aria-relevant="additions">
            {!messages.length && <div className="guide-welcome">
              <div className="welcome-icon"><Sparkles size={25} /></div>
              <h3>{t('guide.welcomeTitle')}</h3>
              <p>{t('guide.welcomeText')}</p>
              <div className="guide-start-actions">
                {[['plan', 'guide.action.plan'], ['explore', 'guide.action.explore'], ['reviews', 'guide.action.reviews'], ['essentials', 'guide.action.safety']].map(([route, key]) =>
                  <button key={route} type="button" onClick={() => route === 'plan' ? submitQuestion(t('guide.planningPrompt')) : onNavigate?.(route)}>{t(key)}</button>)}
              </div>
            </div>}
            {messages.map((m, i) => (
              <div className={`msg ${m.role}`} key={i}>
                <div className="msg-avatar">{m.role === 'assistant' ? <Bot size={17} /> : t('guide.you')}</div>
                <div className="msg-content">
                  <div className="msg-text" dir="auto">
                    {sentPhoto?.turn === m && <img className="guide-photo-sent" src={`data:image/jpeg;base64,${sentPhoto.image}`}
                      alt={lang === 'ar' ? 'الصورة المرسلة' : 'Sent photo'} />}
                    {m.text}
                  </div>
                  {m.role === 'assistant' && !!m.sources?.length && (
                    <details className="message-sources" open={m.sources.length <= 3}><summary dir="auto">{REFERENCE_LABELS[m.responseLanguage || language] || t('guide.refs')} ({m.sources.filter(s => typeof s.url === 'string' && /^https:\/\//i.test(s.url)).length})</summary>
                      <div>{m.sources.filter(s => typeof s.url === 'string' && /^https:\/\//i.test(s.url)).map((s, n) => (
                        <a href={s.url} key={s.id || s.url || n} target="_blank" rel="noopener noreferrer">
                          [{s.number ?? n + 1}] {(m.responseLanguage || language) === 'Arabic' && s.title_ar ? s.title_ar : s.title}<ExternalLink size={12} />
                        </a>))}
                      </div>
                    </details>
                  )}
                  {m.role === 'assistant' && !!m.grounding?.search_suggestions_html && (
                    <iframe title="Google Search suggestions" sandbox="allow-popups allow-popups-to-escape-sandbox"
                      srcDoc={m.grounding.search_suggestions_html} loading="lazy"
                      style={{ width: '100%', height: 95, border: 0 }} />
                  )}
                </div>
              </div>
            ))}
            {busy && <div className="thinking"><LoaderCircle size={19} className="spin" /> {t('guide.thinking')}</div>}
          </div>
          <div className="chat-compose">
            <ErrorNote text={error} />
            {error && !photoDraft && prompt.trim().length >= 2 && <button className="chat-retry" type="button" disabled={busy || photoPreparing} onClick={sendDraft}>{t('guide.retry')}</button>}
            {photoOpen && <ChatPhotoPicker ar={lang === 'ar'} photo={photoDraft} consent={photoConsent} onConsent={setPhotoConsent}
              onChoose={choosePhoto} onClose={closePhoto} onRemove={removePhoto} busy={busy || photoPreparing} />}
            <form onSubmit={send}>
              <button className="guide-photo-button" type="button" disabled={busy || photoPreparing} aria-expanded={photoOpen}
                aria-controls={photoOpen ? 'guide-photo-picker' : undefined} aria-label={lang === 'ar' ? 'أرفق صورة' : 'Attach a photo'}
                title={lang === 'ar' ? 'أرفق صورة' : 'Attach a photo'} onClick={() => photoOpen ? closePhoto() : setPhotoOpen(true)}><Camera size={19} aria-hidden="true" /></button>
              <input ref={promptInputRef} aria-label={t('guide.askAria')} placeholder={photoDraft ? (lang === 'ar' ? 'اسأل عن الصورة (اختياري)' : 'Ask about the photo (optional)') : t('guide.placeholder')} maxLength={1200} value={prompt} onChange={e => setPrompt(e.target.value)} dir="auto" />
              <button className="send-button" type="submit" disabled={busy || photoPreparing || (photoDraft ? !photoConsent : prompt.trim().length < 2)} aria-label={t('guide.send')}><SendHorizontal size={19} /></button>
            </form>
            <small>{t('guide.privacy')}</small>
            <PhotoHelper ar={lang === 'ar'} disabled={busy} />
            <button type="button" className="guide-manual-planner" onClick={() => onNavigate?.('planner')}>{t('guide.manualPlanner')}</button>
          </div>
          {itinerary && <section className="consult-trip" aria-label={answerArabic ? 'الرحلة المقترحة' : 'Suggested itinerary'}>
            <div className="consult-heading">
              <strong>{answerArabic ? 'برنامج رحلتك القابل للتعديل' : 'Your editable Egypt itinerary'}</strong>
              <span>{itinerary.days.length} {answerArabic ? 'يوم' : (itinerary.days.length === 1 ? 'day' : 'days')}</span>
            </div>
            <p className="consult-help">{answerArabic ? `جرّب: خلي اليوم الأول نشاط واحد، أو زود إجمالي الرحلة يوم في ${answerCity(itinerary.days.at(-1).city)}.` : `Try: Make Day 1 a single activity, or extend the total trip by one day in ${itinerary.days.at(-1).city}.`}</p>
            {tripState?.traveler_profile && <p className="consult-help">{answerArabic ? 'تفاصيل المسافرين: ' : 'Traveler details: '}{tripState.traveler_profile.adults ? `${tripState.traveler_profile.adults} ${answerArabic ? 'بالغين' : 'adults'} · ` : ''}{tripState.traveler_profile.children_ages?.length ? `${answerArabic ? 'أعمار الأطفال' : 'Children ages'}: ${tripState.traveler_profile.children_ages.join(', ')} · ` : ''}{tripState.traveler_profile.food_preferences?.map(value => answerArabic ? ({ vegetarian: 'نباتي', vegan: 'نباتي صرف', halal: 'حلال' }[value]) : value).join(', ') || (answerArabic ? 'أخبرني بالأعمار وأي احتياجات خاصة.' : 'Tell me ages and any specific needs.')}</p>}
            <div className="consult-days">
              {itinerary.days.map(day => <details key={day.day} className="consult-day">
                <summary>{answerArabic ? 'اليوم' : 'Day'} {day.day} — {answerCity(day.city)} · {day.stops.length ? `${day.stops.length} ${answerArabic ? (day.stops.length === 1 ? 'زيارة' : 'زيارات') : (day.stops.length === 1 ? 'stop' : 'stops')}` : itineraryDayPurpose(day, tripState?.day_overrides?.[day.day]?.max_stops === 0, answerArabic)}</summary>
                {day.travel && <p>{answerArabic ? 'انتقال تقريبي' : 'Approximate transfer'}: {answerCity(day.travel.from_city)} → {answerCity(day.city)} ({day.travel.minutes} {answerArabic ? 'دقيقة' : 'min'})</p>}
                {day.rest_minutes > 0 && <p>{answerArabic ? `وقت راحة مقترح: ${day.rest_minutes} دقيقة` : `Suggested rest: ${day.rest_minutes} minutes`}</p>}
                {day.stops.length ? <ul>{day.stops.map(stop => {
                  const title = (answerArabic && stop.place.name_ar) || stop.place.name
                  const map = attractionMapUrl(stop.place)
                  return <li key={stop.place.id}>
                    <bdi>{title}</bdi>
                    {stop.suggested_visit_minutes > 0 && <span> · {stop.suggested_visit_minutes} {answerArabic ? 'دقيقة' : 'min'}</span>}
                    {map && <a className="consult-map" href={map} target="_blank" rel="noopener noreferrer"
                      aria-label={answerArabic ? `خريطة ${title}` : `Map of ${title}`}>{answerArabic ? 'الخريطة' : 'Map'} <ExternalLink size={12} aria-hidden="true" /></a>}
                  </li>
                })}</ul>
                  : <div><p>{day.note || (answerArabic ? 'يوم حر / لا توجد زيارات موثقة أخرى في الكتالوج' : 'Free day / no additional curated visits')}</p>{(day.activity_ideas||[]).map((idea,i)=><p key={i} className="planner-idea">{answerArabic?'فكرة اختيارية غير محجوزة: ':'Optional unbooked idea: '}{idea}</p>)}</div>}
                {offersByDay.get(day.day)?.map(offer => <ItineraryOffer key={offer.id} offer={offer} arabic={answerArabic} />)}
              </details>)}
            </div>
            {tripState?.accessibility_needs && (
              <p className="consult-help" role="status">
                {answerArabic
                  ? 'تنبيه وصول: لم يتم التحقق من ملاءمة المعالم أو الانتقالات للكراسي المتحركة. أكد التفاصيل مع الجهات الرسمية قبل الحجز.'
                  : 'Accessibility notice: no attraction or transfer in this plan is verified wheelchair-accessible. Confirm details with operators before booking.'}
              </p>
            )}
            {!!itinerary.warnings?.length && (
              <details className="consult-day">
                <summary>{answerArabic ? 'تنبيهات مهمة قبل السفر' : 'Important travel notes'} ({itinerary.warnings.length})</summary>
                <ul>{itinerary.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
              </details>
            )}
            <div className="consult-actions"><button type="button" onClick={saveTrip}>{lang === 'ar' ? 'افتح الرحلة في المخطط' : 'Open in Trip Planner'}</button>
              <button type="button" onClick={saveTripToAccount} disabled={busy}>{lang === 'ar' ? 'حفظ الرحلة في حسابي' : 'Save itinerary to my account'}</button>
              <button type="button" onClick={exportTrip}>{lang === 'ar' ? 'نزّل الرحلة' : 'Download itinerary'}</button></div>
            <small>{itinerary.disclaimer}</small>
          </section>}
          <details className="chat-cloud-tools"><summary>{t('guide.conversationOptions')}</summary><div className="chat-cloud-controls">
            <button type="button" onClick={saveConversation} disabled={busy || !messages.length}>{lang === 'ar' ? 'حفظ المحادثة في حسابي' : 'Save conversation to account'}</button>
            <button type="button" onClick={refreshConversations} disabled={busy}>{lang === 'ar' ? 'عرض المحادثات المحفوظة' : 'Show saved chats'}</button>
            {savedConversations.length > 0 && <div className="chat-cloud-restore">
              <select aria-label={lang === 'ar' ? 'اختيار محادثة محفوظة' : 'Choose saved chat'} value={selectedConversation} onChange={e => setSelectedConversation(e.target.value)}>
                <option value="">{lang === 'ar' ? 'اختر محادثة' : 'Choose a conversation'}</option>
                {savedConversations.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
              </select>
              <button type="button" disabled={busy || !selectedConversation} onClick={restoreConversation}>{lang === 'ar' ? 'استرجاع' : 'Restore'}</button>
              <button type="button" disabled={busy || !selectedConversation} onClick={deleteConversation}>{lang === 'ar' ? 'حذف المحفوظة' : 'Delete saved'}</button>
            </div>}
          </div></details>
          {cloudStatus && <div role="status" className="consult-help">
            <p>{cloudStatus}</p>
            {!getSession()?.token && <button type="button" className="btn secondary" onClick={() => onNavigate?.('account')}>{lang === 'ar' ? 'تسجيل الدخول / إنشاء حساب' : 'Sign in / create account'}</button>}
          </div>}
        </section>
        <aside className="guide-side">
          <div className="side-card suggested">
            <span className="eyebrow">{t('guide.side.eyebrow')}</span>
            <h3>{t('guide.side.h3')}</h3>
            {[1, 2, 3].map(n => (
              <button key={n} onClick={() => setPrompt(t(`guide.prompt${n}`))}>
                <span><MessageCircle size={16} /></span>{t(`guide.prompt${n}`)}<ArrowUpRight size={15} />
              </button>))}
          </div>
          <div className="side-card suggested">
            <span className="eyebrow">{lang === 'ar' ? 'مستشار رحلتك' : 'TRAVEL CONSULTANT'}</span>
            <h3>{lang === 'ar' ? 'كوّن رحلة كاملة بالكلام' : 'Plan a full journey in chat'}</h3>
            <button type="button" onClick={() => setPrompt(lang === 'ar'
              ? 'أنا جاي مصر أسبوعين، عايز أول أسبوع آثار والقاهرة والأقصر، والأسبوع التاني بحر في الغردقة.'
              : 'I am visiting Egypt for two weeks: the first week for history in Cairo and Luxor, the second week for beaches in Hurghada.')}>{lang === 'ar' ? 'جرّب رحلة أسبوعين: آثار وبحر' : 'Try 14 days: history + Red Sea'}</button>
          </div>
          <div className="side-card grounded">
            <div className="grounded-icon"><ShieldCheck size={26} /></div>
            <h3>{t('guide.grounded.h')}</h3>
            <p>{t('guide.grounded.p')}</p>
            <small>{t('guide.grounded.s')}</small>
          </div>
        </aside>
      </div>
    </main>
  )
}
