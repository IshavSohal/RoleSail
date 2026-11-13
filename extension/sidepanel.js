const elements = Object.fromEntries([...document.querySelectorAll('[id]')].map((element) => [element.id, element]))
let state = { backend: 'http://127.0.0.1:8765', token: '', matchedJob: null }

function normalizedBackend(value) {
  const url = new URL(value.trim())
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(url.hostname)) throw new Error('Dashboard address must use localhost over HTTP.')
  return url.origin
}

async function api(path, { method = 'GET', body, authenticated = true } = {}) {
  const headers = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (authenticated && state.token) headers.Authorization = `Bearer ${state.token}`
  const response = await fetch(`${state.backend}${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  const type = response.headers.get('content-type') || ''
  const payload = type.includes('application/json') ? await response.json() : await response.text()
  if (!response.ok) throw new Error(payload?.error || `RoleSail returned ${response.status}`)
  return payload
}

function message(text, error = false) {
  elements.message.textContent = text
  elements.message.classList.toggle('error', error)
}

function connected(value) {
  elements.connection.hidden = value
  elements.controls.hidden = !value
}

async function restore() {
  const saved = await chrome.storage.local.get(['backend', 'token'])
  state.backend = saved.backend || state.backend
  state.token = saved.token || ''
  elements.backend.value = state.backend
  if (!state.token) return connected(false)
  try {
    const health = await api('/api/extension/health')
    if (!health.paired) throw new Error('This extension token is no longer valid.')
    connected(true)
  } catch (error) {
    connected(false)
    message(error.message, true)
  }
}

async function pair() {
  elements.pair.disabled = true
  try {
    state.backend = normalizedBackend(elements.backend.value)
    const result = await api('/api/extension/pair', { method: 'POST', body: { code: elements['pairing-code'].value }, authenticated: false })
    state.token = result.token
    await chrome.storage.local.set({ backend: state.backend, token: state.token })
    connected(true)
    message('Extension paired.')
  } catch (error) { message(error.message, true) }
  finally { elements.pair.disabled = false }
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true })
  if (!tab?.id) throw new Error('RoleSail could not find the active browser tab.')
  return tab
}

async function send(tabId, messageBody) {
  try { return await chrome.tabs.sendMessage(tabId, messageBody) }
  catch {
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ['content.js'] })
      return await chrome.tabs.sendMessage(tabId, messageBody)
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error)
      if (/cannot access|chrome:\/\/|edge:\/\/|extensions gallery|missing host permission/i.test(detail)) {
        throw new Error('Open a normal HTTP(S) application page. Chrome internal pages and the extension store cannot be filled.')
      }
      throw error
    }
  }
}

async function artifact(operation) {
  if (operation.action !== 'upload') return operation
  const params = new URLSearchParams({ job_url: operation.artifact.job_url, kind: operation.artifact.kind })
  const response = await fetch(`${state.backend}/api/extension/artifact?${params}`, { headers: { Authorization: `Bearer ${state.token}` } })
  if (!response.ok) { const payload = await response.json(); throw new Error(payload.error || 'Could not load tailored resume') }
  return { ...operation, file: { bytes: [...new Uint8Array(await response.arrayBuffer())], filename: response.headers.get('content-disposition')?.match(/filename="([^"]+)"/)?.[1] || 'tailored-resume.pdf', content_type: response.headers.get('content-type') || 'application/pdf' } }
}

function showResult(plan, result) {
  state.matchedJob = plan.matched_job
  elements.result.hidden = false
  elements['job-title'].textContent = plan.matched_job ? `${plan.matched_job.title || 'Application'} · ${plan.matched_job.company || 'RoleSail'}` : 'Profile-only fill'
  elements.counts.innerHTML = [
    ['Filled', result.filled_count], ['Review', result.generated_count],
    ['Unresolved', plan.unresolved_field_ids.length], ['Failed', result.failed_count],
  ].map(([label, value]) => `<div class="count"><strong>${value}</strong>${label}</div>`).join('')
  elements.warnings.innerHTML = (plan.warnings || []).map((warning) => `<p class="warning"></p>`).join('')
  ;[...elements.warnings.children].forEach((child, index) => { child.textContent = plan.warnings[index] })
  elements.generated.hidden = result.generated_count === 0
  elements['mark-applied'].hidden = !plan.matched_job
  elements['mark-applied'].disabled = false
  elements['mark-applied'].textContent = 'Mark applied in RoleSail'
}

async function fill() {
  elements.fill.disabled = true
  message('Scanning this page…')
  try {
    const tab = await activeTab()
    const scan = await send(tab.id, { type: 'ROLESAIL_SCAN' })
    const plan = await api('/api/extension/fill-plan', { method: 'POST', body: scan })
    const operations = await Promise.all(plan.operations.map(artifact))
    const result = await send(tab.id, { type: 'ROLESAIL_EXECUTE', operations })
    await api('/api/extension/fill-result', { method: 'POST', body: { run_id: plan.run_id, filled_count: result.filled_count, generated_count: result.generated_count, unresolved_count: plan.unresolved_field_ids.length, failed_count: result.failed_count, error: result.errors.join('; ') } })
    showResult(plan, result)
    message('Fill complete. Review the page before continuing.')
  } catch (error) { message(error.message, true) }
  finally { elements.fill.disabled = false }
}

elements.pair.addEventListener('click', pair)
elements.fill.addEventListener('click', fill)
elements.disconnect.addEventListener('click', async () => { state.token = ''; await chrome.storage.local.remove('token'); connected(false); elements.result.hidden = true; message('Disconnected.') })
elements['mark-applied'].addEventListener('click', async () => {
  try {
    await api('/api/extension/mark-applied', { method: 'POST', body: { url: state.matchedJob.url } })
    elements['mark-applied'].disabled = true
    elements['mark-applied'].textContent = 'Marked applied'
    message('Job marked applied in RoleSail.')
  } catch (error) { message(error.message, true) }
})

restore()
