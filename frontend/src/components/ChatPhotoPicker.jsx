import React, { useRef } from 'react'
import { Camera, ImagePlus, X } from 'lucide-react'

const IMAGE_TYPES = 'image/jpeg,image/png,image/webp'

export default function ChatPhotoPicker({ ar, photo, consent, onConsent, onChoose, onClose, onRemove, busy }) {
  const camera = useRef(null)
  const gallery = useRef(null)
  const pick = event => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (file) onChoose(file)
  }

  return <section id="guide-photo-picker" className="guide-photo-picker" aria-label={ar ? 'إرفاق صورة للشات' : 'Attach a photo to chat'}>
    <div className="guide-photo-actions">
      <button type="button" disabled={busy} onClick={() => camera.current.click()}><Camera size={16} aria-hidden="true" />{ar ? 'التقط صورة' : 'Take a photo'}</button>
      <button type="button" disabled={busy} onClick={() => gallery.current.click()}><ImagePlus size={16} aria-hidden="true" />{ar ? 'اختر صورة' : 'Choose a photo'}</button>
      <button type="button" className="guide-photo-close" disabled={busy} onClick={onClose}
        aria-label={ar ? 'إغلاق مرفقات الصور' : 'Close photo attachments'}><X size={17} aria-hidden="true" /></button>
    </div>
    <input ref={camera} hidden type="file" accept={IMAGE_TYPES} capture="environment" onChange={pick} aria-label={ar ? 'صورة من الكاميرا' : 'Camera photo'} />
    <input ref={gallery} hidden type="file" accept={IMAGE_TYPES} onChange={pick} aria-label={ar ? 'صورة من الجهاز' : 'Photo from device'} />
    {photo && <>
      <div className="guide-photo-preview">
        <img src={`data:image/jpeg;base64,${photo}`} alt={ar ? 'معاينة الصورة المرفقة' : 'Attached photo preview'} />
        <button type="button" disabled={busy} onClick={onRemove}>{ar ? 'إزالة الصورة' : 'Remove attachment'}</button>
      </div>
      <label className="guide-photo-consent">
        <input type="checkbox" checked={consent} disabled={busy} onChange={event => onConsent(event.target.checked)} />
        <span>{ar
          ? 'أوافق على إرسال الصورة وسؤالي إلى Google Gemini. تجنّب الأشخاص والوثائق والبطاقات. الصورة لا تُحفظ في المحادثة، وقد تستخدم Google المحتوى لتحسين خدماتها في الخطة المجانية.'
          : 'I agree to send the photo and my question to Google Gemini. Avoid people, documents and cards. The photo is not saved in chat. Google may use content to improve its services on the free tier.'}</span>
      </label>
    </>}
  </section>
}
