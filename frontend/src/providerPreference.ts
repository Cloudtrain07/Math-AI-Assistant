export function browserStorage(): Storage | null {
  try { return window.localStorage } catch { return null }
}

function preferenceKey(username: string): string {
  return `maa.provider.${encodeURIComponent(username)}`
}

export function clearImportedProvider(storage: Storage | null, username: string, imported: string): void {
  try {
    const key = preferenceKey(username)
    if (storage?.getItem(key) === imported) storage.removeItem(key)
  } catch { /* storage may be unavailable */ }
}

/** Browser-local preference; a removed provider always falls back to the server default. */
export function selectedProvider(storage: Storage | null, username: string, providers: { id: string }[], fallback: string | null): string | null {
  try {
    const saved = storage?.getItem(preferenceKey(username))
    return saved && providers.some(p => p.id === saved) ? saved : fallback
  } catch { return fallback }
}

export function saveProvider(storage: Storage | null, username: string, provider: string): void {
  try { storage?.setItem(preferenceKey(username), provider) } catch { /* storage may be unavailable */ }
}
