const TOKEN_KEY = 'snip_token'
export const setToken = t => localStorage.setItem(TOKEN_KEY, t)
export const clearToken = () => localStorage.removeItem(TOKEN_KEY)

function formatError(detail, status) {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) return detail.map(d => d.msg || JSON.stringify(d)).join(', ')
  if (detail?.password_problems) return detail.password_problems.join(', ')
  if (detail?.message) return detail.action ? `${detail.message} ${detail.action}` : detail.message
  return `Request failed (${status})`
}

export async function api(path, method = 'GET', body, opts = {}) {
  const headers = {}
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) headers['Authorization'] = `Bearer ${token}`
  let payload
  if (body && opts.form) {
    headers['Content-Type'] = 'application/x-www-form-urlencoded'
    payload = new URLSearchParams(body).toString()
  } else if (body) {
    headers['Content-Type'] = 'application/json'
    payload = JSON.stringify(body)
  }
  const r = await fetch('/api' + path, { method, headers, body: payload })
  if (r.status === 401) clearToken()
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(formatError(e.detail, r.status)) }
  const data = r.status === 204 ? null : await r.json().catch(() => null)
  if (path === '/auth/signout') clearToken()
  else if (data?.access_token) setToken(data.access_token)
  return data
}

export async function apiBlob(path){
  const token=localStorage.getItem(TOKEN_KEY)
  const r=await fetch('/api'+path,{headers:token?{Authorization:`Bearer ${token}`}:{}})
  if(!r.ok)throw new Error(`Request failed (${r.status})`)
  return URL.createObjectURL(await r.blob())
}

export async function apiDownload(path, filename){
  const url=await apiBlob(path)
  const a=document.createElement('a')
  a.href=url
  a.download=filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(()=>URL.revokeObjectURL(url), 1000)
}
