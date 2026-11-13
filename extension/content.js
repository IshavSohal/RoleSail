(() => {
  if (window.__roleSailContentLoaded) return
  window.__roleSailContentLoaded = true

  const attr = 'data-rolesail-field-id'
  const cssEscape = (value) => globalThis.CSS?.escape ? CSS.escape(value) : value.replace(/[^a-zA-Z0-9_-]/g, '\\$&')

  function visible(element) {
    const style = getComputedStyle(element)
    const rect = element.getBoundingClientRect()
    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0 && !element.disabled
  }

  function labelFor(element) {
    const parts = []
    if (element.labels) parts.push(...[...element.labels].map((label) => label.innerText))
    const aria = element.getAttribute('aria-label')
    if (aria) parts.push(aria)
    const labelled = element.getAttribute('aria-labelledby')
    if (labelled) parts.push(...labelled.split(/\s+/).map((id) => document.getElementById(id)?.innerText || ''))
    const fieldset = element.closest('fieldset')
    const legend = fieldset?.querySelector(':scope > legend')
    if (legend) parts.push(legend.innerText)
    return [...new Set(parts.map((value) => value?.trim()).filter(Boolean))].join(' · ').slice(0, 1000)
  }

  function scan() {
    const elements = [...document.querySelectorAll('input, select, textarea')].filter((element) => element.type === 'file' || visible(element))
    const seenRadios = new Set()
    const fields = []
    elements.forEach((element, index) => {
      const type = element instanceof HTMLSelectElement ? 'select' : element instanceof HTMLTextAreaElement ? 'textarea' : (element.type || 'text').toLowerCase()
      if (type === 'radio') {
        const group = element.name || element.id
        if (seenRadios.has(group)) return
        seenRadios.add(group)
      }
      const fieldId = `rs-${index}-${Math.random().toString(36).slice(2, 7)}`
      if (type === 'radio' && element.name) {
        document.querySelectorAll(`input[type="radio"][name="${cssEscape(element.name)}"]`).forEach((radio) => radio.setAttribute(attr, fieldId))
      } else {
        element.setAttribute(attr, fieldId)
      }
      let options = []
      if (element instanceof HTMLSelectElement) {
        options = [...element.options].filter((option) => !option.disabled).map((option) => ({ value: option.value, label: option.textContent?.trim() || option.value }))
      } else if (type === 'radio') {
        options = [...document.querySelectorAll(`input[type="radio"][name="${cssEscape(element.name)}"]`)].map((radio) => ({ value: radio.value, label: labelFor(radio) || radio.value }))
      } else if (type === 'checkbox') {
        options = [{ value: 'true', label: labelFor(element) || 'Yes' }]
      }
      fields.push({ field_id: fieldId, type, label: labelFor(element), name: element.name || '', id: element.id || '', placeholder: element.placeholder || '', autocomplete: element.autocomplete || '', required: element.required, options })
    })
    return { page_url: location.href, title: document.title, fields }
  }

  function setNativeValue(element, value) {
    const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
    const setter = Object.getOwnPropertyDescriptor(prototype, 'value')?.set
    if (setter) setter.call(element, value); else element.value = value
    element.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: String(value) }))
    element.dispatchEvent(new Event('change', { bubbles: true }))
  }

  function mark(element, status) {
    element.style.setProperty('outline', `3px solid ${status === 'review' ? '#f0a000' : status === 'failed' ? '#d92d20' : '#18a66b'}`, 'important')
    element.style.setProperty('outline-offset', '2px', 'important')
    element.dataset.rolesailStatus = status
  }

  async function execute(operations) {
    let filled = 0, generated = 0, failed = 0
    const errors = []
    for (const operation of operations) {
      const matches = [...document.querySelectorAll(`[${attr}="${cssEscape(operation.field_id)}"]`)]
      if (!matches.length) { failed++; continue }
      try {
        const element = matches[0]
        if (operation.action === 'set_text') {
          setNativeValue(element, operation.value)
        } else if (operation.action === 'select') {
          if (element instanceof HTMLSelectElement) {
            element.value = operation.value
            element.dispatchEvent(new Event('input', { bubbles: true }))
            element.dispatchEvent(new Event('change', { bubbles: true }))
          } else {
            const radio = matches.find((candidate) => candidate.value === operation.value)
            if (!radio) throw new Error('Matching option disappeared')
            radio.click()
          }
        } else if (operation.action === 'check') {
          const shouldCheck = operation.value !== 'false'
          if (element.checked !== shouldCheck) element.click()
        } else if (operation.action === 'upload') {
          const bytes = new Uint8Array(operation.file.bytes)
          const file = new File([bytes], operation.file.filename, { type: operation.file.content_type || 'application/pdf' })
          const transfer = new DataTransfer()
          transfer.items.add(file)
          element.files = transfer.files
          element.dispatchEvent(new Event('input', { bubbles: true }))
          element.dispatchEvent(new Event('change', { bubbles: true }))
        }
        mark(element, operation.review ? 'review' : 'filled')
        element.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
        filled++
        if (operation.review) generated++
      } catch (error) {
        failed++
        mark(matches[0], 'failed')
        errors.push(`${operation.field_id}: ${error instanceof Error ? error.message : 'Could not fill'}`)
      }
    }
    return { filled_count: filled, generated_count: generated, failed_count: failed, errors }
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type === 'ROLESAIL_SCAN') sendResponse(scan())
    else if (message?.type === 'ROLESAIL_EXECUTE') execute(message.operations || []).then(sendResponse)
    else return false
    return true
  })
})()
