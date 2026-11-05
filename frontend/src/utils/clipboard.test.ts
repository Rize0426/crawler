// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { copyText } from './clipboard'

const originalCommand = Object.getOwnPropertyDescriptor(document, 'execCommand')

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  document.body.replaceChildren()
  window.getSelection()?.removeAllRanges()
  if (originalCommand) Object.defineProperty(document, 'execCommand', originalCommand)
  else Reflect.deleteProperty(document, 'execCommand')
})

function mockClipboard(writeText?: ReturnType<typeof vi.fn>) {
  vi.stubGlobal('navigator', { clipboard: writeText ? { writeText } : undefined })
}

function mockCommand() {
  const command = vi.fn(() => true)
  Object.defineProperty(document, 'execCommand', { configurable: true, value: command })
  return command
}

describe('copyText', () => {
  it('uses the native clipboard when available', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const command = mockCommand()
    await copyText('https://images.example/test.png?v=abc&name=product')
    expect(writeText).toHaveBeenCalledWith('https://images.example/test.png?v=abc&name=product')
    expect(command).not.toHaveBeenCalled()
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('copies the entire selected text without the native API', async () => {
    mockClipboard()
    const command = mockCommand().mockImplementation(() => {
      const textarea = document.activeElement as HTMLTextAreaElement
      expect(textarea.value).toBe('http://192.168.1.10/api/preview?v=abc&name=product')
      expect(textarea.value.slice(textarea.selectionStart, textarea.selectionEnd)).toBe(textarea.value)
      expect(textarea.readOnly).toBe(true)
      return true
    })
    await copyText('http://192.168.1.10/api/preview?v=abc&name=product')
    expect(command).toHaveBeenCalledWith('copy')
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('falls back when native clipboard permission is rejected', async () => {
    mockClipboard(vi.fn().mockRejectedValue(new DOMException('Denied', 'NotAllowedError')))
    const command = mockCommand()
    await copyText('https://images.example/test.png')
    expect(command).toHaveBeenCalledWith('copy')
  })

  it('restores the focused input and its selection without modifying it', async () => {
    mockClipboard()
    mockCommand()
    const input = document.createElement('input')
    input.value = 'Unsaved product title'
    document.body.appendChild(input)
    input.focus()
    input.setSelectionRange(2, 8, 'backward')
    await copyText('https://images.example/test.png')
    expect(document.activeElement).toBe(input)
    expect(input.value).toBe('Unsaved product title')
    expect([input.selectionStart, input.selectionEnd, input.selectionDirection]).toEqual([2, 8, 'backward'])
  })

  it('restores the selected page text', async () => {
    mockClipboard()
    mockCommand()
    const paragraph = document.createElement('p')
    paragraph.textContent = 'Product details'
    document.body.appendChild(paragraph)
    const range = document.createRange()
    range.selectNodeContents(paragraph)
    window.getSelection()!.addRange(range)
    await copyText('https://images.example/test.png')
    expect(window.getSelection()!.toString()).toBe('Product details')
  })

  it('keeps the temporary input within an active dialog focus trap', async () => {
    mockClipboard()
    const dialog = document.createElement('div')
    dialog.setAttribute('role', 'dialog')
    const button = document.createElement('button')
    dialog.appendChild(button)
    document.body.appendChild(dialog)
    button.focus()
    mockCommand().mockImplementation(() => {
      expect(dialog.contains(document.activeElement)).toBe(true)
      return true
    })
    await copyText('https://images.example/test.png')
    expect(document.activeElement).toBe(button)
  })

  it.each(['false', 'throw', 'missing'])('rejects and cleans up if fallback fails: %s', async failure => {
    mockClipboard()
    const command = mockCommand()
    if (failure === 'false') command.mockReturnValue(false)
    if (failure === 'throw') command.mockImplementation(() => { throw new Error('Blocked') })
    if (failure === 'missing') Object.defineProperty(document, 'execCommand', { configurable: true, value: undefined })
    await expect(copyText('https://images.example/test.png')).rejects.toThrow()
    expect(document.querySelector('textarea')).toBeNull()
  })
})
