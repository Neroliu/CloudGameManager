import type { ApiEnvelope } from '../types'

const TOKEN_STORAGE_KEY = 'cgm_token'

export function getStoredToken(): string {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

export function setStoredToken(token: string): void {
  try {
    if (token.trim()) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token.trim())
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY)
    }
  } catch {
    // ignore storage failures
  }
}

export function withTokenQuery(url: string): string {
  const token = getStoredToken()
  if (!token) return url
  const sep = url.includes('?') ? '&' : '?'
  return `${url}${sep}token=${encodeURIComponent(token)}`
}

export class UnauthorizedError extends Error {
  constructor(message = '需要访问令牌或令牌无效') {
    super(message)
    this.name = 'UnauthorizedError'
  }
}

export async function apiRequest<T = unknown>(
  path: string,
  options: { method?: string; body?: unknown } = {},
): Promise<ApiEnvelope<T>> {
  const headers: Record<string, string> = {}
  const token = getStoredToken()
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  const init: RequestInit = {
    method: options.method || 'GET',
    headers,
  }
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(options.body)
  }

  const res = await fetch(path, init)
  if (res.status === 401) {
    throw new UnauthorizedError()
  }
  const data = (await res.json()) as ApiEnvelope<T>
  if (!res.ok || data.success === false) {
    throw new Error(data.message || `请求失败 (HTTP ${res.status})`)
  }
  return data
}
