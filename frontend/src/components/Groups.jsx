import React, { useEffect, useState } from 'react'
import { api } from '../api'
import './groups.css'

export default function Groups({ session, onSignIn, ar }) {
  const t = (a,b) => ar ? b : a
  const token = session?.token
  const [rows,setRows] = useState([])
  const [id,select] = useState('')
  const [thread,setThread] = useState(null)
  const [error,fail] = useState(false)
  const [busy,wait] = useState(false)
  const [filter,search] = useState('')
  const [mode,setMode] = useState('')
  const [revision,refresh] = useState(0)
  const base = '/community/groups'
  const group = rows.find(r => r.id === id)
  const kinds = {public:t('Public','عامة'),private:t('Approval required','خاصة'),invite:t('Invite only','بدعوة فقط')}
  useEffect(() => {
    if (!token) return
    let live = true
    setThread(null)
    fail(false)
    api(base,{token}).then(async list => {
      if (!live) return
      setRows(list)
      const current = list.find(r => r.id === id)
      if (current && (current.visibility === 'public' || ['member','owner'].includes(current.status))) {
        const data = await api(base+'/'+id,{token})
        if (live) setThread(data)
      }
    }).catch(() => { if (live) fail(true) })
    return () => { live = false }
  },[token,id,revision])
  async function send(path,body={},close=false,form=null) {
    if (busy) return
    wait(true)
    fail(false)
    try {
      const result = await api(base+path,{token,method:'POST',body})
      form?.reset()
      setMode('')
      setThread(null)
      select(close ? '' : result.id)
      refresh(x => x+1)
    } catch { fail(true) } finally { wait(false) }
  }
  const manage = (action,target,close=false) => send('/'+id+'/'+action+'/'+target,{},close)
  function submit(path) {
    return event => {
      event.preventDefault()
      const form = event.currentTarget
      send(path,Object.fromEntries(new FormData(form)),false,form)
    }
  }
  const owner = group?.status === 'owner'
  const pending = group?.status === 'pending'
  return <main className="travel-groups" dir={ar?'rtl':'ltr'}>
    <h1>{group?.name || t('Travel groups','مجموعات السفر')}</h1>
    {error && <p role="alert">{t('Could not complete this action. Check access and try again.','تعذر تنفيذ الطلب. راجع صلاحياتك وحاول تاني.')}</p>}
    {!token ? <button onClick={onSignIn}>{t('Sign in to explore groups','سجّل الدخول لاستكشاف المجموعات')}</button> :
    <fieldset disabled={busy}>
      {!group ? <>
        <div className="tg-row">{[['create',t('Create group','إنشاء مجموعة')],['invite',t('Use invite','استخدم دعوة')]].map(([key,label])=>
          <button key={key} aria-expanded={mode===key} onClick={()=>setMode(mode===key?'':key)}>{label}</button>)}</div>
        {mode==='create' && <form onSubmit={submit('')}>
          <label>{t('Group name','اسم المجموعة')}<input name="name" minLength={3} maxLength={60} required /></label>
          <label>{t('About and rules','الوصف والقواعد')}<textarea name="about" required minLength={5} maxLength={300}/></label>
          <label>{t('Access','الخصوصية')}<select name="visibility" defaultValue="private">{Object.entries(kinds).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
          <small>{t('Signed-in travelers see public and private group names and rules. Deleting your account deletes groups you own and all their posts.','الاسم والقواعد للمجموعات العامة والخاصة ظاهرين للمسافرين المسجلين. حذف حسابك يحذف المجموعات اللي أنشأتها وكل منشوراتها.')}</small>
          <button>{t('Create now','إنشاء الآن')}</button>
        </form>}
        {mode==='invite' && <form onSubmit={submit('/redeem')}><label>{t('Invite code','رمز الدعوة')}<input name="code" required maxLength={32}/></label><button>{t('Join by code','انضم بالرمز')}</button></form>}
        <input type="search" aria-label={t('Search groups','بحث في المجموعات')} placeholder={t('Search by interest or city','ابحث بالاهتمام أو المدينة')} value={filter} onChange={e=>search(e.target.value)}/>
        {rows.filter(r=>(r.name+' '+r.about).toLowerCase().includes(filter.toLowerCase())).map(r=>
          <button className="tg-card" key={r.id} onClick={()=>{setMode('');select(r.id)}}><small>{kinds[r.visibility]} {r.status && (r.status==='pending'?t('· Pending','· قيد المراجعة'):t('· My groups','· مجموعاتي'))}</small><strong>{r.name}</strong>{r.about}</button>)}
        {!rows.length && <p>{t('Start a group for your city or interests.','ابدأ مجموعة لمدينتك أو اهتماماتك.')}</p>}
      </> : <>
        <div className="tg-row"><button onClick={()=>{setThread(null);select('')}}>{t('All groups','كل المجموعات')}</button><button onClick={()=>refresh(x=>x+1)}>{t('Refresh','تحديث')}</button></div>
        <p>{kinds[group.visibility]} · {group.about}</p>
        {!group.status && <button onClick={()=>send('/'+id+'/join')}>{group.visibility==='private'?t('Request to join','طلب انضمام'):t('Join group','انضم للمجموعة')}</button>}
        {pending && <p>{t('Waiting for approval','طلبك قيد المراجعة')}</p>}
        {thread?.code && <details><summary>{t('Single-use invitation','دعوة لمرة واحدة')}</summary><code>{thread.code}</code></details>}
        {owner && thread && <details><summary>{t('Manage members','إدارة الأعضاء')} ({thread.members.length})</summary>
          {thread.members.map(m=><div className="tg-row" key={m.badge}>#{m.badge.slice(0,6)}
          {m.status==='pending'?<><button onClick={()=>manage('approve',m.badge)}>{t('Approve','قبول')}</button><button onClick={()=>manage('reject',m.badge)}>{t('Decline','رفض')}</button></>:<button onClick={()=>manage('block',m.badge)}>{t('Block','حظر')}</button>}</div>)}</details>}
        {thread && group.status && !pending && <form onSubmit={submit('/'+id+'/messages')}>
          <label>{t('Group post','منشور المجموعة')}<textarea name="body" required minLength={5} maxLength={2000}/></label>
          <small>{t('Avoid sharing private addresses or contact details.','تجنب مشاركة عنوانك أو بيانات التواصل.')}</small>
          <button>{t('Share with group','شارك مع المجموعة')}</button></form>}
        {thread?.messages.map(m=><article key={m.id}><small>{m.mine?t('You','أنت'):'#'+m.author}</small><p dir="auto">{m.body}</p>
          {(owner||m.mine) && <button onClick={()=>window.confirm(t('Delete post?','حذف المنشور؟')) && manage('remove',m.id)}>{t('Delete','حذف')}</button>}</article>)}
        {group.status && <button onClick={()=>window.confirm(owner?t('Delete this group and all posts?','حذف المجموعة وكل منشوراتها؟'):t('Leave and delete your posts?','المغادرة وحذف منشوراتك؟')) && manage(owner?'delete':'leave',id,true)}>{owner?t('Delete group','حذف المجموعة'):pending?t('Cancel request','إلغاء الطلب'):t('Leave group','مغادرة المجموعة')}</button>}
      </>}
    </fieldset>}
  </main>
}
